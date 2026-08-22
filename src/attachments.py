"""
多模态附件处理（输入侧）。

广场入参 messages[].content 可能是字符串或数组（含 text/file/input_audio/image_url part）。
当前 agent loop 按文本输入工作，所以这里把 content 数组归一化成纯文本字符串：
  - text part      → 直接拼接
  - file part      → 按 url 拉文件、提取文本，作为「【文件 filename】<文本>」块拼入
  - input_audio    → 暂不支持音频，提示忽略
  - image_url      → 暂不支持视觉，提示忽略

另提供 fileType 推导（输出 attachments 用，对端接口文档 §1.4）。
"""
from __future__ import annotations

import ipaddress
import os
import io
import json
import socket
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit

import httpx

# 拉取文件的大小上限（字节），防超大文件
MAX_FILE_BYTES = int(os.environ.get("ATTACH_MAX_BYTES", str(50 * 1024 * 1024)))
FETCH_TIMEOUT = float(os.environ.get("ATTACH_FETCH_TIMEOUT", "30"))

# 允许的 URL scheme（只拉 http/https）
_ALLOWED_SCHEMES = {"http", "https"}

# SSRF 防护开关。默认开启；本地开发要拉内网/本机文件时设 ATTACH_ALLOW_PRIVATE=1 关掉。
ALLOW_PRIVATE = os.environ.get("ATTACH_ALLOW_PRIVATE", "").strip().lower() in (
    "1", "true", "yes", "on")


def _is_blocked_ip(ip: str) -> bool:
    """判断 IP 是否落在「不该由本服务代为访问」的网段。

    要挡的两个真正要命的目标：
      - 169.254.169.254  云元数据服务。腾讯云该端点默认免认证，实例若绑了 CAM
                         角色还能取到临时密钥，等于云账号被接管。属 link-local。
      - 127.0.0.1        本机回环。个人沙箱特意绑 127.0.0.1 + SSH 隧道来隔离，
                         SSRF 正好从服务器内部把这层隔离绕开。
    顺带挡掉 10/8、172.16/12、192.168/16 等内网段，以及 IPv6 的对应网段。
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True  # 解析不出来的一律不放行
    return (
        addr.is_private        # 10/8、172.16/12、192.168/16、fc00::/7、127/8
        or addr.is_loopback    # 127/8、::1
        or addr.is_link_local  # 169.254/16（含元数据端点）、fe80::/10
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified  # 0.0.0.0
    )


def check_url_safe(url: str) -> str | None:
    """校验 URL 是否可以由本服务发起请求。放行返回 None，否则返回拒绝原因。

    ⚠️ 关键：校验的是**解析后的 IP**，不是域名字符串。只比对域名挡不住
    `evil.com` 这种 A 记录直接指向 169.254.169.254 的写法。

    残留风险（已知，最小版不处理）：DNS rebinding —— 校验时解析到公网 IP、
    httpx 真正连接时再解析到内网。要彻底堵需要把校验过的 IP 固定下来连接
    （自定义 transport）。配合下面关闭重定向，常规利用已经堵住。
    """
    parts = urlsplit(url)
    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        return f"URL scheme 不允许：{parts.scheme[:20]}"
    host = parts.hostname
    if not host:
        return "URL 缺少 host"
    if ALLOW_PRIVATE:
        return None
    try:
        # 一个域名可能有多条 A/AAAA 记录，任意一条落在内网就拒绝
        infos = socket.getaddrinfo(host, parts.port or None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        return f"域名解析失败：{e}"
    for info in infos:
        ip = info[4][0]
        if _is_blocked_ip(ip):
            return f"目标地址不允许（内网/回环/元数据）：{host} → {ip}"
    return None


# --------------------------------------------------------------------------- #
# 文件文本提取
# --------------------------------------------------------------------------- #
def _ext(filename: str) -> str:
    return Path(filename).suffix.lower().lstrip(".")


def _extract_text(filename: str, data: bytes) -> str:
    """按扩展名从文件字节提取文本。失败返回提示字符串，不抛异常。"""
    ext = _ext(filename)
    try:
        if ext in ("txt", "md", "csv", "log", "json", "xml", "yaml", "yml", "ini", "tsv"):
            return data.decode("utf-8", errors="replace")
        if ext == "pdf":
            import pdfplumber
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                return "\n\n".join((p.extract_text() or "") for p in pdf.pages).strip()
        if ext == "docx":
            import docx
            doc = docx.Document(io.BytesIO(data))
            return "\n".join(p.text for p in doc.paragraphs)
        if ext == "xlsx":
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
            out = []
            for ws in wb.worksheets:
                for row in ws.iter_rows(values_only=True):
                    cells = ["" if c is None else str(c) for c in row]
                    if any(c.strip() for c in cells):
                        out.append("\t".join(cells))
            return "\n".join(out)
        if ext == "pptx":
            from pptx import Presentation
            prs = Presentation(io.BytesIO(data))
            out = []
            for i, slide in enumerate(prs.slides, 1):
                out.append(f"--- Slide {i} ---")
                for shape in slide.shapes:
                    if shape.has_text_frame:
                        out.append(shape.text_frame.text)
            return "\n".join(out)
        return f"(不支持的文件格式 .{ext}，请转为 txt/md/csv/docx/xlsx/pptx/pdf)"
    except Exception as e:
        return f"(文件解析失败 .{ext}: {e})"


async def fetch_file_text(url: str, filename: str) -> str:
    """按 URL 下载文件并提取文本。

    这是本服务唯一「按调用方给的 URL 发起请求」的入口，也是 SSRF 的入口，
    所以校验放在这里。注意 normalize_messages 在 agent loop **之前**执行
    （app.py），即请求一进来就会走到这里，不需要模型配合。
    """
    if not url:
        return "(文件 URL 为空)"
    reason = check_url_safe(url)
    if reason:
        return f"(拒绝拉取该 URL：{reason})"
    try:
        # follow_redirects=False —— 否则白名单形同虚设：合法域名 302 跳到
        # 169.254.169.254 就绕过了上面的校验。宁可让正常的跳转链接失败。
        async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=False) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    return f"(该 URL 发生重定向，出于安全未跟随：HTTP {resp.status_code})"
                if resp.status_code != 200:
                    return f"(下载失败 HTTP {resp.status_code})"
                # 边下边计字节：原来是先 resp.content 全拉回来再判大小，
                # 超限的文件其实已经进内存了，限制形同虚设。
                chunks = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_FILE_BYTES:
                        return f"(文件过大，超过上限 {MAX_FILE_BYTES} 字节，已中断下载)"
                    chunks.append(chunk)
                data = b"".join(chunks)
        # docx/dotx 另存一份原始字节：_extract_text 只留纯文本，
        # 而套模板要的正是被它丢掉的样式/主题/页面设置。
        _remember_template(filename or "file", data)
        text = _extract_text(filename or "file", data)
        # 登记进附件清单——**要在空文本判断之前**：抽不出文本的附件同样「收到了」，
        # 漏登记会让 list_attachments 报「没收到」，而那正是这个清单要消灭的误判。
        _remember_attachment(
            filename or "file", text,
            is_template=bool(get_template(filename or "file")))
        if not text.strip():
            return "(文件内容为空或未能提取出文本)"
        return text
    except Exception as e:
        return f"(拉取文件失败: {e})"


# --------------------------------------------------------------------------- #
# docx 模板暂存（供 generate_file 套用格式）
# --------------------------------------------------------------------------- #
# 用户上传的 docx/dotx 原始字节：{filename: bytes}。
#
# ⚠️ 为什么必须单独存一份：normalize_messages 只把附件**抽成文本**塞进
# messages（`"\n".join(p.text for p in doc.paragraphs)`），样式、主题、页面设置
# 全部丢弃。而套模板要的恰恰是被丢掉的那部分——正文反而不要。
#
# ⚠️ 与 tools.py 的 _PRODUCED_FILES 同样用 ContextVar 按请求隔离，理由完全相同：
# 单进程 uvicorn + 全链路 async，模块级 dict 会让 A 的模板套到 B 的文档上。
# 模板里可能含单位抬头、作者信息，串号就是信息泄露。
#
# 同样遵守「入口 set、后续只改同一个 dict 对象」的约定——normalize_messages
# 在 agent loop 之前跑（app.py），那时还没进 wait_for 子任务，set 是安全的；
# 工具侧只读不写。
_TEMPLATES: ContextVar[dict[str, bytes] | None] = ContextVar(
    "docx_templates", default=None)

# 模板体积上限：只取样式，正文再大也没意义，顺手挡住拿超大文件当模板的情况。
MAX_TEMPLATE_BYTES = int(os.environ.get("TEMPLATE_MAX_BYTES", str(10 * 1024 * 1024)))

# 模板功能总开关，**默认关**（2026-08-21 暂时停用）。
#
# 停用原因不是实现有 bug，而是**功能的生命周期只有一轮**，跨轮必然失效：
#   ① _TEMPLATES 是 ContextVar，begin_request() 每个请求清空一次（这是对的，
#      跨请求共享可变全局会让 A 的模板套到 B 的文档上，模板含单位抬头/作者信息）
#   ② 清小搭回传历史时把带附件的消息压成纯文本，file part 只在用户点上传那一轮
#      出现（实测同 session 相邻两轮：76.4ms → 0.0ms，后者根本没发网络请求）
# 两者叠加 ⇒ 第 N+1 轮 get_template() 恒为 None，而 render_docx(template=None)
# 是合法入参，于是**静默退回默认排版**——用户以为套了模板，成稿却没有，不报错。
# 与其留一个「有时生效、有时静默失效」的功能，不如先关掉。
#
# 打开：DOCX_TEMPLATE_ENABLED=1。代码全部保留，恢复只需改这一个变量。
TEMPLATE_ENABLED = os.environ.get("DOCX_TEMPLATE_ENABLED", "0").strip().lower() in (
    "1", "true", "yes", "on")


# 本请求收到的**全部**附件清单：[{"filename","ext","chars","is_template"}, ...]
#
# ⚠️ 为什么不复用 _TEMPLATES：那张表只收 docx/dotx，PDF 一律不进。
# 而模型要判断的是「用户说的那个文件我到底收没收到」——PDF 是本项目的核心输入
# 通道，只报模板等于对最常见的附件类型装哑巴。
#
# 存的是**元信息不是内容**（正文已经在 messages 里了，再存一份纯属浪费上下文），
# 所以这张表很小，与体积无关。
_ATTACHMENTS: ContextVar[list[dict] | None] = ContextVar(
    "attachments_seen", default=None)


def begin_request() -> None:
    """为当前请求开干净的模板表与附件清单。normalize_messages 之前调一次。"""
    _TEMPLATES.set({})
    _ATTACHMENTS.set([])


def _remember_attachment(filename: str, text: str, is_template: bool) -> None:
    """登记一个已拉取的附件。纯增益路径，任何情况下都不能让附件处理失败。"""
    seen = _ATTACHMENTS.get()
    if seen is None:
        return
    seen.append({
        "filename": os.path.basename(filename or "file"),
        "ext": _ext(filename or ""),
        "chars": len(text or ""),
        "is_template": bool(is_template),
    })


def list_attachments() -> list[dict]:
    """本请求收到的全部附件元信息。供 list_attachments 工具与报错提示使用。"""
    return list(_ATTACHMENTS.get() or [])


def _remember_template(filename: str, data: bytes) -> None:
    """记下一个 docx/dotx 附件的原始字节，供后续套模板用。

    非 docx/dotx、超限、或入口没调 begin_request 时静默跳过——
    这是纯增益路径，绝不能因为它让附件处理失败。
    """
    if not TEMPLATE_ENABLED:
        return
    if _ext(filename) not in ("docx", "dotx", "dotm", "docm"):
        return
    if not data or len(data) > MAX_TEMPLATE_BYTES:
        return
    store = _TEMPLATES.get()
    if store is None:
        return
    store[os.path.basename(filename)] = data


def get_template(filename: str | None = None) -> bytes | None:
    """取一份已上传的 docx 模板字节。

    filename 为空时返回**最近上传的那个**——用户通常只传一个模板，
    让模型不必精确复述文件名。给了名字则按 basename 匹配，匹配不上返回 None
    （由调用方决定是报错还是退回默认模板）。
    """
    store = _TEMPLATES.get()
    if not store:
        return None
    if filename:
        return store.get(os.path.basename(filename))
    return next(reversed(store.values()), None)


def list_templates() -> list[str]:
    """本请求可用的模板文件名，供工具描述/报错时提示用户。"""
    return list(_TEMPLATES.get() or {})


# --------------------------------------------------------------------------- #
# messages 归一化
# --------------------------------------------------------------------------- #
async def normalize_messages(messages: list[dict]) -> list[dict]:
    """把 content 数组归一化成字符串。返回新 list，不改入参。"""
    out = []
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if isinstance(content, str):
            out.append(m)
            continue
        if not isinstance(content, list):
            out.append(m)
            continue
        # 工具调用消息保留原样（assistant 的 tool_calls 不动）
        if role == "assistant" and m.get("tool_calls"):
            out.append(m)
            continue
        if role == "tool":
            out.append(m)
            continue

        parts_text = []
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype == "text":
                parts_text.append(part.get("text", ""))
            elif ptype == "file":
                f = part.get("file") or {}
                url = f.get("url") or ""
                fname = f.get("filename") or "file"
                if not url and f.get("file_id"):
                    parts_text.append(f"(收到文件 file_id={f.get('file_id')}，但平台 file_id 未转 URL，暂无法读取)")
                    continue
                parts_text.append(f"【文件 {fname}】")
                parts_text.append(await fetch_file_text(url, fname))
            elif ptype == "input_audio":
                a = part.get("input_audio") or {}
                parts_text.append(f"(收到音频 {a.get('filename') or a.get('format', '')}，暂不支持音频处理，已忽略)")
            elif ptype == "image_url":
                parts_text.append("(收到图片，暂不支持视觉，已忽略)")
        new_m = dict(m)
        new_m["content"] = "\n".join(p for p in parts_text if p)
        out.append(new_m)
    return out


# --------------------------------------------------------------------------- #
# fileType 推导（输出 attachments 用）
# --------------------------------------------------------------------------- #
_MIME_TO_FILETYPE = [
    ("image/", "image"),
    ("audio/", "audio"),
    ("video/", "video"),
    ("application/pdf", "pdf"),
    ("msword", "word"),
    ("wordprocessingml", "word"),
    ("ms-excel", "excel"),
    ("spreadsheetml", "excel"),
    ("ms-powerpoint", "ppt"),
    ("presentationml", "ppt"),
    ("text/", "text"),
    ("markdown", "text"),
    ("application/zip", "archive"),
    ("x-rar", "archive"),
    ("x-7z", "archive"),
    ("application/json", "text"),
]


def guess_file_type(mime: str) -> str:
    if not mime:
        return "file"
    low = mime.lower()
    for prefix, ft in _MIME_TO_FILETYPE:
        if prefix in low:
            return ft
    return "file"


# 扩展名 → mimeType（write_file / generate_file 工具产文件时用）
_EXT_TO_MIME = {
    "txt": "text/plain", "md": "text/markdown", "csv": "text/csv",
    "json": "application/json", "log": "text/plain", "tsv": "text/tab-separated-values",
    "html": "text/html", "xml": "application/xml", "yaml": "application/x-yaml",
    # LaTeX（write_file 产 .tex/.bib 时用；缺了会落到 octet-stream，
    # 清小搭按 mimeType 推断类型/fileType——用 text/* 前缀，前端才归入 text 组）
    "tex": "text/x-tex", "bib": "text/x-bibtex", "sty": "text/x-tex", "cls": "text/x-tex",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    # 图片（本服务不产图；仅用于推导用户上传图片附件的 fileType）
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp", "svg": "image/svg+xml",
}


def mime_for_ext(ext: str) -> str:
    return _EXT_TO_MIME.get(ext.lower().lstrip("."), "application/octet-stream")
