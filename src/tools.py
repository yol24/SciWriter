"""
工具层：为 agent loop 提供三类工具的发现与执行。

1. builtin —— 内置 Python 函数工具（如 get_time）。最简单，适合需要真实运行时数据的动作。
2. skill   —— skills/ 目录下的 markdown 指令文件。执行 = 把正文注入上下文，让 GLM 按指令行动。
3. mcp     —— 作为 MCP 客户端连接外部 MCP server，把其暴露的工具当自己的工具调。

对外暴露：
  tool_registry         已连接/加载的所有工具的元信息（name/spec/handler）
  build_tool_specs()    组装发给 GLM 的 tools 数组
  execute_tool_call(name, args)  路由执行单个 tool_call，返回字符串结果

工具命名：builtin/skill 工具名直接用（如 get_time、use_skill）；
MCP 工具名加 server 前缀 `mcp__<server>__<tool>` 防冲突。
"""

from __future__ import annotations

import os
import re
import sys
import copy
import json
import uuid
import asyncio
import datetime
import traceback
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import attachments as A
from . import docgen as DG  # 二进制文档渲染（pdf/docx/pptx/xlsx）
from . import readiness as RD  # 写作信息齐备度判定（确定性规则）
from . import websearch as WS  # 联网搜索（Tavily）
from . import aminer_search as AS  # AMiner 论文检索（datacenter REST，非 MCP）

# mcp 客户端（按需 import，避免未装时整个模块炸）
try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.sse import sse_client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client
    _MCP_AVAILABLE = True
except Exception:  # pragma: no cover
    _MCP_AVAILABLE = False


# --------------------------------------------------------------------------- #
# 路径
# --------------------------------------------------------------------------- #
BASE_DIR = Path(__file__).resolve().parent.parent   # 项目根 MyAgent/
MCP_CONFIG = BASE_DIR / "mcp_servers.json"
FILES_DIR = BASE_DIR / "files"
FILES_DIR.mkdir(exist_ok=True)

# agent 可读取的本地文档根目录。环境变量 READ_DIR 覆盖，默认项目下 docs/。
# read_file 工具只能读此目录内的文件（resolve 校验防穿越）。
_read_dir_env = os.environ.get("READ_DIR")
READ_DIR = Path(_read_dir_env) if _read_dir_env else (BASE_DIR / "docs")
READ_DIR.mkdir(parents=True, exist_ok=True)

# 单次读取的文本上限（字符）。提取出的文本超此则截断，避免撑爆 LLM 上下文。
READ_MAX_CHARS = int(os.environ.get("READ_MAX_CHARS", "50000"))

# agent 本轮产出的文件（write_file / generate_file 写入，agent_loop 结束后取出挂
# attachments）。
#
# ⚠️ 必须按请求隔离，不能用模块级 list。服务是**单进程 uvicorn**（见
# deploy/sci-writer.service，无 --workers），整条链路又全是 async——agent_loop
# 里 await 上游调用、await 工具执行都是切换点，事件循环会在此切到另一个请求。
# 用模块级 list 时两个并发请求共用一份，后返回的那个 pop() 会把先来者的文件
# 一起端走：
#
#   A: generate_file  → [a.docx]
#   A: await 上游 ─────────────┐ 切走
#   B: generate_file  → [a.docx, b.docx]
#   B: 先返回，pop() 拿走两个   ← B 拿到了 A 的文件（/files 不鉴权 = 跨用户泄露）
#   A: 返回，pop() 拿到 []      ← A 的 attachments 为空，正文却说「请查收附件」
#
# 后者是静默失效，前者是信息泄露。disk_name 的 uuid 后缀防的是磁盘覆盖，
# 不防这个——URL 是直接递到 B 手上的。
#
# ContextVar 天然按 asyncio 任务隔离，且不用改任何调用方签名。
_PRODUCED_FILES: ContextVar[list[dict] | None] = ContextVar(
    "produced_files", default=None)


# 模型本轮已经写在**回复正文**里的内容（agent_loop 每轮把 assistant content
# 累加进来）。generate_file 的 markdown 为空时拿它兜底。
#
# 为什么需要这条：把 6000 词正文塞进 tool_call 的 arguments，一旦触到模型单次
# 输出上限就被截断，而 arguments 必须是**完整合法 JSON** 才能用——截断一个字符
# 整个参数字典全丢（实测 2026-08-20：三轮 finish_reason=length，
# 每轮 2~3 分钟，545s 预算烧光，用户只拿到 184 个字符）。
#
# 正文走 content 流则没有这个问题：逐字发给用户、不需要 JSON 转义（省约 12%
# token）、被截断也能拿到已写的部分。所以更稳的写法是「正文写在回复里，
# 调 generate_file 时 markdown 留空」，由这里兜底取回。
#
# 与 _PRODUCED_FILES 同样用 ContextVar 按请求隔离，理由见上方那段注释。
_NARRATIVE: ContextVar[list[str] | None] = ContextVar("narrative", default=None)


def begin_request() -> None:
    """为当前请求开一个干净的产物列表 + 正文累加器。agent_loop 入口调一次。

    ⚠️ 必须在这里 set，不能等到工具里「取不到就新建」。因为工具是被
    `asyncio.wait_for` 包着跑的（app.py），wait_for 内部创建子任务，而子任务
    **继承的是父任务 context 的副本**——子任务里 set 的新值父任务读不到，
    pop 时就会拿到 None。所以约定：入口 set 好列表，工具只 append
    （append 改的是同一个 list 对象，穿透 context 副本没问题）。
    """
    _PRODUCED_FILES.set([])
    _NARRATIVE.set([])
    _DOCS.set({})


def add_narrative(text: str) -> None:
    """记下模型写在回复正文里的一段内容。agent_loop 每轮调用。

    只 append 不 set —— 同 begin_request 里的约定。
    """
    if not text or not text.strip():
        return
    bucket = _NARRATIVE.get()
    if bucket is None:  # 入口没调 begin_request（如单测直接调工具），静默跳过
        return
    bucket.append(text)


def get_narrative() -> str:
    """取本请求已累积的正文。generate_file 在 markdown 为空时用它兜底。"""
    return "\n\n".join(_NARRATIVE.get() or []).strip()


# 本请求内已生成的文档：{用户给的 filename: {"disk_name":…, "md":"累积的markdown"}}
#
# ⚠️ 这是「分章追加」的关键。单轮生成有输出上限（撞上就硬截断，无续接机制），
# 但**文件在磁盘上，可以多轮累加**——每轮工具调用是一次独立生成、各有各的
# 预算，写的却是同一个文件。所以 3 万字文档拆成十几轮垒起来，最终体积与任何
# 单轮上限无关。这是与「把正文塞进一次调用」的量变到质变的区别。
#
# 保存 markdown 源而非直接拼二进制：docx/pdf 是压缩包/结构化格式，二进制层面
# 拼不起来。每次 append 往源上追加，再从**完整源**重新渲染，才能得到一份结构
# 正确、且标题层级/引号排版全局一致的文档。
#
# 用 filename（用户视角的名字）作键而非 disk_name：disk_name 带 uuid 后缀，
# 模型不知道也不该知道；它只认自己起的那个文件名。
_DOCS: ContextVar[dict[str, dict] | None] = ContextVar("docs", default=None)


def pop_produced_files() -> list[dict]:
    """取出本请求产出的文件元信息并清空。"""
    out = _PRODUCED_FILES.get()
    _PRODUCED_FILES.set(None)
    return out or []


def has_produced_file(extension: str | None = None) -> bool:
    """当前请求是否已登记产物；传扩展名时只检查该类文件。

    这是只读检查，不能用 ``pop_produced_files`` 代替——后者会把结束响应需要的
    附件元信息提前取走，造成“磁盘有文件但 stop 帧没有附件”。
    """
    items = _PRODUCED_FILES.get() or []
    if extension is None:
        return bool(items)
    suffix = extension.lower()
    if not suffix.startswith("."):
        suffix = "." + suffix
    return any(str(item.get("fileName") or "").lower().endswith(suffix) for item in items)


def _truthy(v, default: bool = False) -> bool:
    """宽松解析布尔参数。

    模型填 JSON 布尔时常写成字符串（"false" / "否"），直接 bool() 会把
    非空字符串一律判 True，于是 use_template=false 反而生效。这里显式认字面量。
    """
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("false", "0", "no", "off", "否", "不"):
            return False
        if s in ("true", "1", "yes", "on", "是"):
            return True
        return default
    return bool(v)


def _safe_disk_name(filename: str) -> tuple[str, str] | None:
    """把传入文件名规整成 (safe_name, disk_name)。

    只取 basename 防穿越；重名加 8 位 uuid 前缀避免覆盖。非法返回 None。
    """
    safe = os.path.basename(filename)
    if safe in ("", ".", "..") or "/" in safe or "\\" in safe:
        return None
    stem, _, ext = safe.rpartition(".")
    if stem:
        disk_name = f"{stem}_{uuid.uuid4().hex[:8]}.{ext}"
    else:
        disk_name = f"{safe}_{uuid.uuid4().hex[:8]}"
    return safe, disk_name


def _new_disk_name(safe: str) -> str:
    """由已校验的 safe 文件名生成带 uuid 后缀的磁盘名（防同名覆盖）。"""
    stem, _, ext = safe.rpartition(".")
    if stem:
        return f"{stem}_{uuid.uuid4().hex[:8]}.{ext}"
    return f"{safe}_{uuid.uuid4().hex[:8]}"


def _update_produced_file(disk_name: str, size: int) -> None:
    """文件被重写（mode=append）后更新已登记条目的大小。

    不新增条目——同一个文件分章追加时若每轮都 append 一条，用户会收到十几个
    同名附件，而它们其实是同一个文件的各个中间态。
    """
    for item in (_PRODUCED_FILES.get() or []):
        if item.get("disk_name") == disk_name:
            item["fileSize"] = size
            return


def _record_produced_file(disk_name: str, safe_name: str, ext: str, size: int) -> str:
    """把一个已写盘的产物记入本轮列表，返回给 agent 的下载提示串。

    fileUrl 留空，由 app.py 拼 PUBLIC_BASE_URL（见 _build_attachments）。
    write_file / generate_file 两个工具共用此逻辑。
    """
    mime = A.mime_for_ext(ext)
    # 只 append 不 set：见 begin_request 的说明（工具跑在 wait_for 的子任务里，
    # set 的新值传不回父任务）。取不到列表说明入口没调 begin_request——
    # 兜底建一个，文件至少不丢，但此时隔离性无保证，打日志提醒。
    bucket = _PRODUCED_FILES.get()
    if bucket is None:
        print("[tools] 警告：_record_produced_file 时产物列表未初始化，"
              "agent_loop 入口是否漏调 begin_request()？")
        bucket = []
        _PRODUCED_FILES.set(bucket)
    bucket.append({
        "disk_name": disk_name,
        "fileName": safe_name,
        "fileType": A.guess_file_type(mime),
        "mimeType": mime,
        "fileSize": size,
    })
    return f"已生成文件「{safe_name}」，下载路径：/files/{disk_name}"

# skill 来源路径（多路径）：
# 1) MyAgent 自带的 skills/
# 2) 外部共享 skill 库（环境变量 SKILLSHUB_DIR 指向，如 soda-skillhub/skills）
SKILL_DIRS: list[Path] = [BASE_DIR / "skills"]
_hub = os.environ.get("SKILLSHUB_DIR")
if _hub:
    SKILL_DIRS.append(Path(_hub))

# 跑 skill 脚本的超时（秒）
SCRIPT_TIMEOUT = float(os.environ.get("SKILL_SCRIPT_TIMEOUT", "60"))


# --------------------------------------------------------------------------- #
# 工具注册表：每项 = {name, spec(dict), handler: async(args)->str}
# --------------------------------------------------------------------------- #
tool_registry: list[dict] = []


# 发给模型的工具采用渐进暴露：首轮只给与当前意图相关的小集合，以及一个很短的
# load_toolset 目录工具。真实 handler 仍全部注册在 tool_registry 中，因而这里的
# 优化不会删除能力；模型发现需要额外能力时，下一轮再拿到对应的完整 JSON schema。
TOOL_LOADER_NAME = "load_toolset"
TOOL_GROUP_DESCRIPTIONS: dict[str, str] = {
    "skills": "按需加载学术写作、需求澄清、学科或 LaTeX skill",
    "readiness": "确定性检查论文写作/改写/润色所需信息是否齐全",
    "files": "查看上传附件或服务器可读文件并提取正文",
    "documents": "写入 Markdown/文本或生成 DOCX、PDF、PPTX、XLSX 文件",
    "literature_search": "按研究主题检索真实论文，返回候选论文",
    "literature_details": "AMiner 论文详情、作者、引用网络等精细学术工具",
    "web_search": "通用联网搜索最新网页信息",
    "web_pages": "抓取网页、站点地图、批量爬取或结构化抽取",
    "utility": "当前日期与时间",
    "all": "加载全部工具；仅在无法判断所需能力时使用",
}


def _tool_group(name: str) -> str | None:
    """按稳定名称/前缀给工具分组；未知 MCP 仍可通过 all 兜底。"""
    if name in {"use_skill", "run_skill_script"}:
        return "skills"
    if name == "check_readiness":
        return "readiness"
    if name in {"list_files", "list_attachments", "read_file"}:
        return "files"
    if name in {"write_file", "generate_file"}:
        return "documents"
    if name == "search_paper_smart":
        return "literature_search"
    if name.startswith("mcp__aminer__"):
        return "literature_details"
    if name == "web_search":
        return "web_search"
    if name.startswith("mcp__firecrawl__"):
        return "web_pages"
    if name == "get_time":
        return "utility"
    return None


def tool_names_for_groups(groups: list[str] | set[str] | tuple[str, ...]) -> set[str]:
    """把工具组展开成真实注册名；all 始终覆盖未来新增的未知工具。"""
    requested = {str(g).strip() for g in groups if str(g).strip()}
    if "all" in requested:
        return {t["name"] for t in tool_registry}
    return {
        t["name"]
        for t in tool_registry
        if _tool_group(t["name"]) in requested
    }


def _messages_text(messages: list[dict]) -> str:
    parts: list[str] = []
    for message in messages[-6:]:
        if message.get("role") != "user":
            continue
        content = message.get("content") or ""
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for item in content:
                if isinstance(item, dict):
                    text = item.get("text") or item.get("content")
                    if isinstance(text, str):
                        parts.append(text)
    return "\n".join(parts).lower()


def request_wants_tex_output(messages: list[dict]) -> bool:
    """用户是否明确要求产出可下载的 TeX/LaTeX 源文件。

    单独提到 ``.tex`` 也可能是在让 agent 阅读上传文件，所以必须同时出现产出动作。
    该判定既用于首轮工具路由，也用于 agent_loop 的附件后置校验。
    """
    tex = r"(?:\.tex\b|tex\s*文件|latex\s*(?:源)?文件|tex source|latex source)"
    action = r"(?:生成|导出|下载|保存|写成|转成|转换成|创建|generate|export|download|save|create|convert)"
    request_cue = r"(?:请|帮我|给我|替我|麻烦|把|将|重新|please|can you|could you)"

    def explicit_request(text: str) -> bool:
        # “请生成 main.tex”与“把论文转成 LaTeX 文件”两种语序都覆盖；另外允许
        # 省略礼貌词、直接以动作开头的命令。故障描述“为什么说已生成但没附件”
        # 没有 request_cue，也不是动作开头，因此不会误判成新的生成请求。
        return bool(
            re.search(rf"{request_cue}.{{0,40}}{action}.{{0,40}}{tex}", text)
            or re.search(rf"{request_cue}.{{0,40}}{tex}.{{0,40}}{action}", text)
            or re.search(rf"^\s*{action}.{{0,50}}{tex}", text)
            or re.search(rf"(?:想要|需要).{{0,24}}{tex}", text)
        )

    user_turns = [
        _messages_text([message]) for message in messages
        if message.get("role") == "user"
    ]
    if not user_turns:
        return False
    latest = user_turns[-1]
    if explicit_request(latest):
        return True

    # 学术写作常先确认 output_plan，下一轮用户只回“按此执行/继续”。这时 TeX
    # 产出意图应从此前的明确请求延续；普通讨论问题则不能继承，避免每轮强制附件。
    compact = re.sub(r"[。！!，,\s]", "", latest)
    continuation = compact in {
        "好", "好的", "可以", "确认", "同意", "没问题", "按此执行", "照此执行",
        "确认按此执行", "确认照此执行", "开始", "继续", "继续生成", "接着写",
        "好的继续", "可以开始", "没问题开始",
    }
    return continuation and any(explicit_request(text) for text in user_turns[:-1])


def infer_initial_tool_groups(messages: list[dict]) -> set[str]:
    """保守的首轮意图路由。

    路由只决定首轮 schema，不决定能力边界。漏判时模型仍能调用 load_toolset；
    因此关键词宁可少而准，避免普通闲聊再次背上完整工具 prefill。
    """
    text = _messages_text(messages)
    groups: set[str] = set()

    writing_terms = (
        "论文", "学术", "摘要", "引言", "方法", "结果", "讨论", "结论",
        "综述", "写作", "撰写", "润色", "改写", "扩写", "修改这段", "审稿", "投稿",
        "latex", "tex", "manuscript", "paper", "abstract", "introduction",
        "proofread", "rewrite", "academic writing",
    )
    if any(term in text for term in writing_terms):
        groups.update({"skills", "readiness"})

    file_terms = (
        "附件", "上传", "读取文件", "这篇文章", "这份文档", ".pdf", ".docx",
        ".xlsx", ".pptx", ".txt", ".md", ".tex", "attached", "attachment",
    )
    if any(term in text for term in file_terms):
        groups.add("files")

    document_terms = (
        "生成文件", "导出", "下载", "word", "docx", "pdf", "pptx", "xlsx",
        "保存为", "写入文件", "生成文档",
    )
    if any(term in text for term in document_terms) or request_wants_tex_output(messages):
        groups.add("documents")

    literature_terms = (
        "检索论文", "检索文献", "查找论文", "查找文献", "参考文献", "真实文献",
        "代表性论文", "doi", "citation", "literature search", "papers on",
    )
    if any(term in text for term in literature_terms):
        groups.add("literature_search")

    web_terms = (
        "联网搜索", "网页搜索", "最新信息", "最新进展", "新闻", "官网", "网站",
        "web search", "online search",
    )
    if any(term in text for term in web_terms):
        groups.add("web_search")
    if "http://" in text or "https://" in text or any(
        term in text for term in ("抓取网页", "读取网页", "爬取", "网站内容")
    ):
        groups.add("web_pages")

    if any(term in text for term in ("几点", "日期", "星期几", "当前时间", "今天几号")):
        groups.add("utility")
    return groups


def build_tool_loader_spec() -> dict:
    group_lines = "；".join(
        f"{name}={description}" for name, description in TOOL_GROUP_DESCRIPTIONS.items()
    )
    return {
        "type": "function",
        "function": {
            "name": TOOL_LOADER_NAME,
            "description": (
                "按需加载额外工具组。只有任务确实需要当前未提供的外部能力时调用；"
                "普通问答直接回答，不要调用。调用后下一轮会出现该组的完整工具。"
                f"工具组：{group_lines}"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "groups": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(TOOL_GROUP_DESCRIPTIONS)},
                        "description": "要加载的一个或多个工具组",
                    }
                },
                "required": ["groups"],
            },
        },
    }


def _register_builtin():
    """内置 Python 函数工具。需要真实运行时数据的动作放这里。"""

    async def get_time(args: dict) -> str:
        now = datetime.datetime.now()
        return now.strftime("当前时间：%Y-%m-%d %H:%M:%S（%A）")

    tool_registry.append({
        "name": "get_time",
        "spec": {
            "type": "function",
            "function": {
                "name": "get_time",
                "description": "获取当前日期与时间。当用户问'现在几点''今天星期几''今天日期'时使用。无参数。",
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        "handler": get_time,
    })

    async def run_skill_script(args: dict) -> str:
        """运行某 skill 的 scripts/*.py，返回 stdout（+ stderr 提示）。

        在 skill 目录下以 `python <scripts/脚本> [args...]` 执行。
        script 限定为文件名（不含路径分隔），且必须存在于 <skill>/scripts/ 下，防穿越。
        """
        skill_name = args.get("skill", "").strip()
        script = args.get("script", "").strip()
        script_args = args.get("args", []) or []
        if not isinstance(script_args, list):
            return "args 必须是字符串数组"
        # 安全：script 不能含路径分隔符
        if not script or any(c in script for c in "/\\") or script in (".", ".."):
            return f"非法 script 名：{script!r}（只能是 scripts 下的文件名）"

        skills = _SKILLS_CACHE
        if skill_name not in skills:
            return f"未找到 skill「{skill_name}」。可用：{', '.join(skills.keys())}"
        skill_dir = skills[skill_name].get("dir")
        if not skill_dir:
            return f"skill「{skill_name}」无目录，不支持跑脚本"
        script_path = Path(skill_dir) / "scripts" / script
        # 规范化后校验仍在 scripts/ 下（防 ../ 穿越）
        try:
            script_path.resolve().relative_to((Path(skill_dir) / "scripts").resolve())
        except ValueError:
            return f"脚本不在 skill 的 scripts/ 下：{script}"

        if not script_path.exists():
            avail = ", ".join(skills[skill_name].get("scripts") or [])
            return f"脚本不存在：{script}。该 skill 可用脚本：{avail}"

        cmd = [sys.executable, str(script_path)] + [str(a) for a in script_args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(skill_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=SCRIPT_TIMEOUT)
        except asyncio.TimeoutError:
            return f"脚本执行超时（>{SCRIPT_TIMEOUT}s）"
        except Exception as e:
            return f"脚本执行失败：{e}"
        out = stdout_b.decode("utf-8", errors="replace")
        err = stderr_b.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            return f"[exit={proc.returncode}]\n{out}\n[stderr]\n{err}"
        return (out + (f"\n[stderr]\n{err}" if err.strip() else "")).strip() or "(无输出)"

    tool_registry.append({
        "name": "run_skill_script",
        "spec": {
            "type": "function",
            "function": {
                "name": "run_skill_script",
                "description": (
                    "运行某 skill 的 scripts 下的 Python 脚本并返回输出。"
                    "应先用 use_skill 加载该 skill 的指令，了解有哪些脚本及用法后再调用。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "skill": {"type": "string", "description": "skill 名"},
                        "script": {"type": "string", "description": "scripts 下的脚本文件名，如 get_weather.py"},
                        "args": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "传给脚本的命令行参数，如 [\"深圳\"] 或 [\"add\",\"implement\"]",
                        },
                    },
                    "required": ["skill", "script"],
                },
            },
        },
        "handler": run_skill_script,
    })

    async def write_file(args: dict) -> str:
        """把文本内容写成文件存到 files/，记入本轮产物列表，返回可下载文件名。

        agent 产文件给用户时调用。文件以文本写入，支持 md/txt/csv/json 等。
        下载 URL = {PUBLIC_BASE_URL}/files/{filename}，由 agent_loop 拼成完整 URL 挂 attachments。
        """
        filename = (args.get("filename") or "").strip()
        content = args.get("content") or ""
        if not filename:
            return "缺少 filename"
        nd = _safe_disk_name(filename)
        if not nd:
            return f"非法文件名：{filename!r}"
        safe, disk_name = nd
        disk_path = FILES_DIR / disk_name
        disk_path.write_text(content, encoding="utf-8")
        ext = safe.rpartition(".")[2]
        return _record_produced_file(disk_name, safe, ext, disk_path.stat().st_size)

    tool_registry.append({
        "name": "write_file",
        "spec": {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": (
                    "把一段文本内容写成文件返回给用户下载。当用户要求生成报告/文档/数据文件时调用。"
                    "支持 md/txt/csv/json/log/html/yaml/tex/bib 等文本格式。"
                    "LaTeX 源文件（.tex/.bib）必须用本工具实际写盘，"
                    "不能只在回复里粘贴源码后声称已生成。"
                    "文件内容用 content 参数传入（字符串）。"
                    "调用后文件会被自动挂到回复附件里，用户可下载。"
                    "注意：本工具只能写纯文本。要生成 PDF/PPTX/DOCX/XLSX 二进制文档请用 generate_file。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string", "description": "文件名，如 调研报告.md 或 data.csv"},
                        "content": {"type": "string", "description": "文件的完整文本内容"},
                    },
                    "required": ["filename", "content"],
                },
            },
        },
        "handler": write_file,
    })

    async def generate_file(args: dict) -> str:
        """把结构化内容渲染成二进制文档（PDF/PPTX/DOCX/XLSX）写盘并记入产物。

        与 write_file 并列，但产出的是排版好的二进制文件而非纯文本。
        按文件名后缀选渲染器、读对应内容字段：
          .pdf/.docx → markdown（支持 #/##/### 标题、- 列表、**加粗**）
          .pptx      → slides（每页 {title, bullets:[...], notes?}）
          .xlsx      → sheets（每表 {name?, rows:[[单元格,...]]}）
        产出文件同样自动挂到回复附件里，用户可下载。
        """
        filename = (args.get("filename") or "").strip()
        if not filename:
            return "缺少 filename"
        safe = os.path.basename(filename)
        if safe in ("", ".", "..") or "/" in safe or "\\" in safe:
            return f"非法文件名：{filename!r}"
        ext = safe.rpartition(".")[2].lower()
        if ext not in ("pdf", "docx", "pptx", "xlsx"):
            return f"generate_file 仅支持 pdf/docx/pptx/xlsx，得到 .{ext or '无后缀'}（纯文本请用 write_file）"

        mode = (args.get("mode") or "create").strip().lower()
        if mode not in ("create", "append"):
            mode = "create"
        # append 只对 markdown 类（pdf/docx）有意义：pptx/xlsx 的内容是结构化
        # 数组，追加语义不清晰，且它们本就很少长到需要分批。
        if mode == "append" and ext not in ("pdf", "docx"):
            return f"mode=append 仅支持 .pdf/.docx，.{ext} 请一次性生成"

        docs = _DOCS.get()
        if docs is None:  # 入口漏调 begin_request，兜一个，隔离性无保证
            docs = {}
            _DOCS.set(docs)
        prev = docs.get(safe)

        # 同一请求里，同名 PDF/DOCX 一旦创建过，后续 create（包括省略 mode
        # 后落到的默认 create）绝不能静默覆盖。此前这里虽然复用了同一个
        # disk_name，却会用本次 markdown 重渲染并写回，结果是附件 URL 不变、
        # 用户也看不到多出一个文件，但先前已经追加好的全文会只剩最后一块。
        #
        # 必须在读取 narrative 和渲染之前拒绝：这样失败调用完全不改变源 markdown、
        # 磁盘文件和附件元数据，模型只需把同一调用改成 append 重试。
        if prev is not None and mode == "create":
            return (
                f"拒绝覆盖已存在的文件「{safe}」：同一请求中第二次及后续写入"
                "必须使用 mode=append。文件未修改；请保持 filename 不变，"
                "将本次调用改为 mode=append 后重试。"
            )

        # markdown 留空时，取模型本轮写在**回复正文**里的内容兜底。
        # 正文走 content 流不受 tool_call 的 JSON 完整性约束，也不必做 JSON
        # 转义（省约 12% token）。详见 _NARRATIVE 处的说明。
        md = args.get("markdown")
        used_narrative = False
        if ext in ("pdf", "docx") and not (md or "").strip():
            md = get_narrative()
            used_narrative = True
            if not md:
                return ("markdown 为空，且本轮回复正文里也没有可用内容。"
                        "请先把正文写出来（直接写在回复里即可），再调用本工具。")

        # 追加：接到已有源之后，再从**完整源**重新渲染。
        # 不能拼二进制——docx 是 zip 包、pdf 有交叉引用表，字节级拼接必然损坏；
        # 从完整 markdown 重渲染还能保证标题层级与引号排版全局一致。
        chunk_chars = len(md or "")
        if mode == "append":
            if prev is None:
                # 没有前序文件就当新建，不报错——模型可能第一章就写了 append。
                mode = "create"
            else:
                md = prev["md"].rstrip() + "\n\n" + (md or "").lstrip()

        # 同名复用同一个磁盘文件：通过上方防覆盖闸门后，prev 存在只可能是
        # append；它必须写回同一个 disk_name，否则用户会收到一堆半成品附件。
        disk_name = prev["disk_name"] if prev else _new_disk_name(safe)

        try:
            if ext == "pdf":
                data = DG.render_pdf(md or "")
            elif ext == "docx":
                lang = (args.get("lang") or "auto").strip().lower()
                if lang not in ("auto", "zh", "en"):
                    lang = "auto"
                # 套用用户上传的 docx/dotx 模板（继承其样式/主题/页面设置）。
                # template 省略时取本请求最近上传的那份模板；用户没传过则为
                # None，render_docx 退回默认模板——所以这里不需要判断有无。
                #
                # ⚠️ 模板功能默认停用（A.TEMPLATE_ENABLED，见该常量处的说明：
                # 跨轮必然失效且静默）。关闭时 tpl 恒为 None，schema 里也不会
                # 出现 template/use_template 两个参数，模型无从填起。
                tpl = None
                if A.TEMPLATE_ENABLED and _truthy(args.get("use_template"), default=True):
                    tpl = A.get_template(args.get("template"))
                data = DG.render_docx(md or "", lang=lang, template=tpl)
            elif ext == "pptx":
                data = DG.render_pptx(args.get("slides") or [])
            else:  # xlsx
                data = DG.render_xlsx(args.get("sheets") or [])
        except Exception as e:
            tb = traceback.format_exc()
            return f"生成 {ext} 失败：{e}\n{tb}"

        disk_path = FILES_DIR / disk_name
        disk_path.write_bytes(data)
        size = disk_path.stat().st_size

        if ext in ("pdf", "docx"):
            docs[safe] = {"disk_name": disk_name, "md": md or ""}

        # 同一文件重复生成时不重复登记附件，否则用户会看到 N 个同名附件
        if prev is None:
            out = _record_produced_file(disk_name, safe, ext, size)
        else:
            _update_produced_file(disk_name, size)
            out = f"已更新文件「{safe}」，下载路径：/files/{disk_name}"

        notes = []
        if used_narrative:
            # 明说走了兜底：否则模型不知道文件内容从哪来，可能重复再写一遍。
            notes.append(f"markdown 为空，已采用你本轮回复正文的内容（{chunk_chars} 字符）")
        if mode == "append":
            notes.append(f"本次追加 {chunk_chars} 字符，全文现共 {len(md or '')} 字符")
        elif ext in ("pdf", "docx"):
            notes.append(f"共 {len(md or '')} 字符，"
                         "后续章节请用 mode=append 追加到同一个 filename")
        return out + ("（" + "；".join(notes) + "）" if notes else "")

    tool_registry.append({
        "name": "generate_file",
        "spec": {
            "type": "function",
            "function": {
                "name": "generate_file",
                "description": (
                    "把内容渲染成排版好的二进制文档（PDF/PPTX/DOCX/XLSX）返回给用户下载。"
                    "当用户要生成正式文档、幻灯片、表格时用本工具而非 write_file。"
                    "按文件名后缀填对应内容字段：.pdf/.docx 填 markdown；.pptx 填 slides；.xlsx 填 sheets。"
                    "调用后文件自动挂到回复附件里。"
                    "\n⚠️ **长文档必须分章多次调用，不要试图一次写完**。"
                    "单次生成有输出长度上限，撞上就被硬截断、整个调用失败，一个字都存不下来；"
                    "而文件在磁盘上可以**跨轮累加**——每次调用是一次独立生成、各有各的预算，"
                    "写的却是同一个文件，所以分十几轮垒出三万字完全没问题。"
                    "\n用法：第一章用 mode=create，之后每一章用 mode=append 并保持 filename 不变，"
                    "每次的量控制在**中文一到两千汉字 / 英文六百到一千二百词**"
                    "（两者都约合 1500~3000 输出 token，这才是真正的上限；"
                    "英文别按「两千个字符」理解，那只有三百词左右，会白白多分很多轮）。"
                    "全部写完后告诉用户文件已生成。"
                    "mode 是必填参数，必须在每次调用时显式传入。"
                    "同名文件已经创建后，再次使用 mode=create 会被拒绝，"
                    "不会覆盖已有内容；收到拒绝提示时必须改用 mode=append 重试。"
                    "\n另外 markdown 留空时，系统会自动采用你写在回复正文里的内容"
                    "（这样用户能实时看到写作过程，也省去参数转义）。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {
                            "type": "string",
                            "description": "文件名，后缀须为 .pdf/.docx/.pptx/.xlsx 之一",
                        },
                        "markdown": {
                            "type": "string",
                            "description": (
                                ".pdf/.docx 的正文，用 Markdown：# 标题、- 无序列表、**加粗**、普通段落。"
                                "仅 DOCX 支持 Word 原生公式：行内用 $...$，独立公式用单独两行 $$ 包围；"
                                "符号说明或变量表中的每个数学变量也必须直接用 $...$（外面不要套反引号），"
                                "才能生成公式对象；"
                                "普通化学式和单位（CO₂、cm⁻²）仍用 Unicode 上下标，不要包进公式。"
                                "⚠️ 一次最多放**中文两千汉字 / 英文一千二百词**（约 3000 输出 token）："
                                "本字段过长会被截断，导致整个调用失败。"
                                "长文档请分章多次调用（见 mode），或留空本字段改把正文写在回复里。"
                            ),
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["create", "append"],
                            "description": (
                                "必填。create=新建；append=把本次内容追加到**同名文件**末尾，"
                                "再从完整内容重新渲染。写长文档时第一章用 create、"
                                "后续各章用 append 且 filename 保持一致。"
                                "同名文件已存在时 create 会被拒绝且不会覆盖。"
                                "仅 .pdf/.docx 支持 append。"
                            ),
                        },
                        "lang": {
                            "type": "string",
                            "enum": ["auto", "zh", "en"],
                            "description": (
                                "仅 .docx 生效：正文语言，决定引号排版风格（中文用全角弯引号，"
                                "英文用半角弯引号并把所有格 ' 转成 ’）。"
                                "你刚写完正文，最清楚它是中文还是英文，**请显式填 zh 或 en**；"
                                "不填则按字符占比自动判断，中英混排时可能判错。"
                                "⚠️ 若 check_readiness 已确认过稿件语言（B5/G7），"
                                "**这里必须填同一个值**——不要另行判断，否则等于绕过用户的确认。"
                            ),
                        },
                        # template / use_template 两个参数在模板功能启用时才注入，
                        # 见本 spec 之后的 _TEMPLATE_PARAMS 注入代码。
                        "slides": {
                            "type": "array",
                            "description": ".pptx 的页数组，每页 {title, bullets:[字符串...], notes?}",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "title": {"type": "string"},
                                    "bullets": {"type": "array", "items": {"type": "string"}},
                                    "notes": {"type": "string"},
                                },
                                "required": ["title"],
                            },
                        },
                        "sheets": {
                            "type": "array",
                            "description": ".xlsx 的工作表数组，每表 {name?, rows:[[单元格,...]]}",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "rows": {"type": "array", "items": {"type": "array"}},
                                },
                            },
                        },
                    },
                    "required": ["filename", "mode"],
                },
            },
        },
        "handler": generate_file,
    })

    # 模板功能启用时才把这两个参数注入 schema。
    #
    # ⚠️ **必须从 schema 里摘掉，不能只在 handler 里忽略**：工具参数描述就是提示词，
    # 留着「留空即自动套用你上传的模板」这句话，模型就会据此向用户承诺模板能用
    # （线上实测它确实这么答过一整段「模板功能说明」），而实际跨轮必然失效——
    # 承诺了又做不到比没有这个功能更糟。顺带每轮省下约 300 字符 prefill。
    if A.TEMPLATE_ENABLED:
        _gen_props = (tool_registry[-1]["spec"]["function"]["parameters"]["properties"])
        _gen_props["template"] = {
            "type": "string",
            "description": (
                "仅 .docx 生效：套用哪份用户上传的 Word 模板（填其文件名，"
                "如 期刊模板.docx / 学位论文.dotx）。"
                "**留空即自动套用用户本轮上传的模板**——只传了一份时不必填。"
                "套模板后成稿继承该模板的字体、字号、行距、页边距、页眉页脚。"
                "⚠️ 用户没上传过 Word 文件时留空即可，系统会用默认排版；"
                "不要编一个文件名。"
                "⚠️ **不确定用户有没有传模板？先调 `list_attachments` 查**——"
                "别去 list_files（那是服务器本地目录，查不到上传的附件），"
                "更别直接回复用户「没收到、请重新上传」。"
                "⚠️ 模板只在**用户上传的那一轮**有效（平台回传历史时会丢掉附件），"
                "下一轮要套模板需请用户重新上传。"
            ),
        }
        _gen_props["use_template"] = {
            "type": "boolean",
            "description": (
                "仅 .docx 生效：是否套用已上传的模板，默认 true。"
                "只有用户明确说「不要用那个模板/用默认排版」时才填 false。"
            ),
        }

    # ---- 本地文档读取 ----
    def _resolve_in_read_dir(filename: str) -> Path | None:
        """把传入的相对路径解析到 READ_DIR 内，越界/不存在返回 None。

        支持子目录（如 sub/a.pdf），但 resolve 后必须在 READ_DIR 之下，防 ../ 穿越。
        """
        if not filename or not isinstance(filename, str):
            return None
        # 拒绝对绝对路径和盘符（Windows C:\...）
        if filename.startswith(("/", "\\")) or (len(filename) >= 2 and filename[1] == ":"):
            return None
        target = (READ_DIR / filename).resolve()
        try:
            target.relative_to(READ_DIR.resolve())
        except ValueError:
            return None
        return target

    async def list_files(args: dict) -> str:
        """列出 READ_DIR 下可读取的文件（相对路径），供 GLM 选目标。"""
        root = READ_DIR.resolve()
        out = []
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            out.append(rel)
        if not out:
            # ⚠️ 这句**不能**写成「把文档放进该目录即可」。线上实测（2026-08-21）：
            # 用户在广场上传了附件，模型却调 list_files 来找，拿到那句提示后
            # 回了「当前可读目录下没有找到文件，请重新上传」——用户明明传了，
            # 附件也确实在 _ATTACHMENTS 里躺着。广场用户根本碰不到服务器磁盘，
            # 那句话对他们毫无意义，只会诱导模型劝用户重传。
            # 所以这里必须把模型引向 list_attachments。
            n = len(A.list_attachments())
            hint = (f"⚠️ 但本轮**收到了 {n} 个上传附件**，请改调 `list_attachments` 查看"
                    "——用户上传的文件不在这个目录里，两者是不同的通道。"
                    if n else
                    "（该目录是服务器本地目录，与用户上传的附件是两条不同通道；"
                    "要查用户上传了什么，用 `list_attachments`。）")
            return f"可读目录「{READ_DIR}」下暂无文件。{hint}"
        return f"可读目录「{READ_DIR}」下共 {len(out)} 个文件：\n" + "\n".join(out)

    tool_registry.append({
        "name": "list_files",
        "spec": {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": (
                    "列出**服务器本地目录**里可读取的文档清单（文件名/相对路径）。"
                    "⚠️ 它**不包含用户上传的附件**——用户在对话里传的文件走另一条通道，"
                    "要查那些请用 `list_attachments`。无参数。"
                ),
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        "handler": list_files,
    })

    # ---- 本轮上传附件清单 ----
    async def list_attachments(args: dict) -> str:
        """报告本请求收到的上传附件，以及其中哪些可直接当 Word 模板用。

        ⚠️ 这个工具存在的理由是一次线上失败：模板功能把 docx 存进了
        ContextVar，却**没有任何出口让模型知道它在那儿**。模型想确认模板
        在不在，工具列表里只有 list_files 长得像「列出文件」，于是查了服务器
        磁盘并拿到确凿的「暂无文件」——最坏的一种失败：不是没信息，
        是拿到了确凿的错误信息，于是回头劝用户重新上传。
        """
        items = A.list_attachments()
        if not items:
            return ("本轮没有收到任何上传附件。若用户说传过，请让他重新发一次"
                    "（不要去 list_files 找——那是服务器本地目录，不是上传通道）。")
        lines = [f"本轮收到 {len(items)} 个上传附件："]
        for it in items:
            mark = ("（可作 Word 模板）"
                    if (A.TEMPLATE_ENABLED and it.get("is_template")) else "")
            chars = it.get("chars") or 0
            body = f"已提取正文 {chars} 字符" if chars else "未能提取出文本"
            lines.append(f"- {it['filename']}　[{it.get('ext') or '?'}]　{body}{mark}")
        if not A.TEMPLATE_ENABLED:
            # 模板功能停用中：说清楚「读得到内容、但套不了排版」，别让模型
            # 拿附件里的 docx 去向用户承诺模板效果。
            lines.append(
                "\n⚠️ Word 模板套用功能当前**未启用**，生成 .docx 一律使用默认排版。"
                "即使用户上传了 .docx/.dotx 也**不能**用作排版模板——"
                "不要向用户承诺套用模板。（附件正文照常可读，见下。）")
        else:
            tpls = A.list_templates()
            if tpls:
                lines.append(
                    f"\n可用 Word 模板 {len(tpls)} 份：{'、'.join(tpls)}。"
                    "生成 .docx 时**默认就会自动套用**最近上传的那份，"
                    "`generate_file` 的 template 参数留空即可，不必再确认。")
            else:
                lines.append(
                    "\n没有可用的 Word 模板（只有 .docx/.dotx/.dotm/.docm 能当模板）。"
                    "生成 .docx 将使用默认排版。")
        lines.append("附件正文已经在对话历史里，不需要再调工具读取。")
        return "\n".join(lines)

    tool_registry.append({
        "name": "list_attachments",
        "spec": {
            "type": "function",
            "function": {
                "name": "list_attachments",
                "description": (
                    "查看**用户本轮上传的附件**（文件名、类型、是否成功提取出正文）。无参数。"
                    + ("以及其中哪些可以直接当 Word 模板套用。"
                       if A.TEMPLATE_ENABLED else "")
                    + "什么时候调：用户提到「我上传的文件/我传的那个文件」"
                    "而你不确定收到没有时。"
                    "⚠️ 别用 `list_files` 干这件事——那查的是服务器本地目录，"
                    "**查不到用户上传的附件**，会让你误判成「没收到」。"
                ),
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        "handler": list_attachments,
    })

    async def read_file(args: dict) -> str:
        """读取 READ_DIR 下的一个本地文档，提取文本返回。

        复用附件侧的 _extract_text，支持 txt/md/csv/json/pdf/docx/xlsx/pptx 等。
        仅读安全目录内文件（防穿越）；文本超长截断。
        """
        filename = (args.get("filename") or "").strip()
        path = _resolve_in_read_dir(filename)
        if path is None:
            return (f"非法或越界的文件名：{filename!r}。"
                    f"只能读可读目录内的文件：{READ_DIR}（可用 list_files 查看）")
        if not path.exists() or not path.is_file():
            return f"文件不存在：{filename}（可用 list_files 查看可读文件）"
        size = path.stat().st_size
        if size > A.MAX_FILE_BYTES:
            return f"文件过大（{size} 字节，上限 {A.MAX_FILE_BYTES}），请拆分或缩小后重试"
        data = path.read_bytes()
        text = A._extract_text(path.name, data)
        if not text or not text.strip():
            return f"未能从「{filename}」提取出文本（可能为空或格式不支持：txt/md/csv/json/pdf/docx/xlsx/pptx）"
        if len(text) > READ_MAX_CHARS:
            text = text[:READ_MAX_CHARS] + f"\n\n…（已截断，原文共 {len(text)} 字符，仅返回前 {READ_MAX_CHARS}）"
        return f"【文件 {filename}（{size} 字节，提取 {len(text)} 字符）】\n{text}"

    tool_registry.append({
        "name": "read_file",
        "spec": {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": (
                    "读取本地文档并提取文本内容。支持 txt/md/csv/json/log/pdf/docx/xlsx/pptx。"
                    "当用户让你读取、总结、分析某个本地文件时调用。"
                    "filename 用相对可读目录的路径（如 报告.pdf 或 sub/笔记.docx）。"
                    "不确定文件名时先用 list_files 查看可读文件清单。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {
                            "type": "string",
                            "description": "要读取的文件名或相对路径，如 调研.pdf 或 子目录/会议纪要.docx",
                        },
                    },
                    "required": ["filename"],
                },
            },
        },
        "handler": read_file,
    })

    # ---- 写作信息齐备度判定 ----
    async def check_readiness(args: dict) -> str:
        """把 LLM 抽取到的槽位交给确定性规则判定，返回 JSON 结果。

        抽取（自由文本 → 槽位）是 LLM 的活，判定（槽位 → 齐不齐）是规则的活。
        分开的理由见 readiness.py 模块文档：纯提示词判「齐不齐」每次会飘，
        没法审计也没法迭代阈值。
        """
        # 缺省走通用兜底表，不再默认 co2rr——默认成某个专用学科会让别的方向
        # 被问一堆 CO2RR 专用项（催化剂体系、FE…），模型多半就顺着编了。
        discipline = (args.get("discipline") or "general").strip()
        task_type = (args.get("task_type") or "full").strip()
        slots = args.get("slots")
        if not isinstance(slots, dict):
            slots = {}
        result = RD.check(discipline, task_type, slots)
        return json.dumps(result, ensure_ascii=False, indent=2)

    _disc = "、".join(RD.list_disciplines())
    tool_registry.append({
        "name": "check_readiness",
        "spec": {
            "type": "function",
            "function": {
                "name": "check_readiness",
                "description": (
                    "判断用户提供的信息是否足以动笔。**任何要你产出/修改学术文本的请求都必须先调用它**"
                    "——写全文、写某一节、扩写、续写、改写、**润色**都算，"
                    "不要自己凭感觉判断齐不齐。"
                    "唯一不用调的是纯知识问答（如「讨论部分一般怎么组织」——这是问方法，不是让你代笔）。"
                    "用法：先从用户的自由描述里把你理解到的内容填进 slots（能推断的就推断，"
                    "如电流密度 <50 mA/cm² 可推出 H-cell），没提到的不填或填 null，"
                    "然后本工具按判据表返回判定结果。"
                    "**严格按返回的 instruction 和 ask_exactly_n 行事**："
                    "ready=false 时信息卡只列 missing 里的项，一项都不要多加；"
                    "ready=true 时按 assumptions_do_not_ask 在文中标注假设后开写，不要拿它们去问用户。"
                    "返回的 `output_plan`（语言/排版格式/模板/风格仿写）**不进信息卡**，"
                    "它在闸门二连同大纲一起呈现给用户确认。"
                    f"当前已登记学科：{_disc}（未登记学科自动退到 general 兜底表，同样会拦）。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "discipline": {
                            "type": "string",
                            "description": (
                                f"学科 key，当前支持：{_disc}。"
                                "电催化 CO2 还原填 co2rr；其余学科填 general（通用兜底判据表）。"
                                "**不要为了套用 co2rr 而硬填**——它会问催化剂体系、FE 等"
                                "CO2RR 专用项，与本学科无关。"
                            ),
                        },
                        "task_type": {
                            "type": "string",
                            "description": "任务类型：full 全文 / abstract 摘要 / intro 引言 / "
                                           "results 结果 / discussion 讨论 / methods 方法 / polish 润色",
                            "enum": ["full", "abstract", "intro", "results",
                                     "discussion", "methods", "polish"],
                        },
                        "slots": {
                            "type": "object",
                            "description": (
                                "从用户描述里抽取到的槽位。键用槽位编号。\n"
                                "co2rr：A1 催化剂体系 / A2 目标产物 / A3a FE与对应电位 / A3b 电流密度 / "
                                "A4 测试构型与电解液 / A5 本文增量(数组) / A6 机理证据(数组) / "
                                "B1 对照样品 / B2 稳定性 / B3 体裁与目标期刊 / B4 结构-性能主线 / "
                                "B5 稿件语言。\n"
                                "general（兜底表）：G1 研究对象 / G2 研究问题与增量(数组) / G3 核心结果 / "
                                "G4 证据与方法清单(数组) / G5 对照或基线 / G6 体裁与目标期刊 / "
                                "G8 结构主线。\n"
                                "**产出形态槽（所有学科通用，与上面的内容槽并列）**："
                                "O1 稿件语言(zh/en) / O2 排版格式(docx/latex/md/txt)。\n"
                                "⚠️ A6、G4 传空数组 [] 表示用户明确说「都没做」；不传表示「还不知道」，"
                                "两者语义不同。润色任务传 {\"原文\": \"...\"}。\n"
                                "⚠️ **O1/O2 一律只在用户明说时才填，其余留空。**"
                                "留空不会拦住你——它们是 soft 槽，会取默认值（en / docx）"
                                "并进 output_plan 让用户过目。\n"
                                "  · O1 稿件语言：别拿你自己打算用哪种语言写去填——那等于自问自答，"
                                "用户永远没机会纠正。\n"
                                "  · O2 只在用户提到 LaTeX/.tex/投稿要求时填 latex，没提就别填。\n"
                                "⚠️ Word 模板套用与风格仿写**当前未启用**，没有对应槽位，"
                                "也不要向用户承诺这两项能力。"
                            ),
                        },
                    },
                    "required": ["task_type", "slots"],
                },
            },
        },
        "handler": check_readiness,
    })

    # ---- 联网搜索（Tavily）----
    async def web_search(args: dict) -> str:
        """调 Tavily 联网搜索，返回标题/链接/摘要 + AI 汇总答案的文本。"""
        query = (args.get("query") or "").strip()
        if not query:
            return "缺少 query（搜索关键词）"
        max_results = args.get("max_results")
        try:
            max_results = int(max_results) if max_results is not None else 5
        except (TypeError, ValueError):
            max_results = 5
        try:
            text = await asyncio.to_thread(
                WS.tavily_search,
                query,
                max_results,
                args.get("search_depth") or "advanced",
                bool(args.get("include_answer", True)),
                bool(args.get("include_raw_content", False)),
                args.get("topic") or "general",
            )
        except Exception as e:
            return f"联网搜索失败：{e}"
        return text

    tool_registry.append({
        "name": "web_search",
        "spec": {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": (
                    "联网搜索最新信息（新闻、攻略、实时数据、时效性内容等），"
                    "返回相关网页的标题/链接/内容摘要，并附 AI 生成的汇总答案。"
                    "当用户问的内容可能超出模型训练截止、或明确要'最新''现在''今天'的信息时调用。"
                    "适合：时事新闻、产品/价格/政策最新动态、攻略、实时数据。不适合：纯知识、定义、推理类问题。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "搜索关键词，用自然语言描述想查什么，如 '成都1日游攻略 2026'",
                        },
                        "max_results": {
                            "type": "integer",
                            "description": "返回结果数量，建议 5-8",
                            "default": 5,
                            "minimum": 1,
                            "maximum": 20,
                        },
                        "search_depth": {
                            "type": "string",
                            "description": "basic=快但浅，advanced=慢但全",
                            "enum": ["basic", "advanced"],
                            "default": "advanced",
                        },
                        "include_answer": {
                            "type": "boolean",
                            "description": "是否返回 AI 生成的汇总答案",
                            "default": True,
                        },
                        "include_raw_content": {
                            "type": "boolean",
                            "description": "是否返回网页原始内容（耗额度，默认 false）",
                            "default": False,
                        },
                        "topic": {
                            "type": "string",
                            "description": "搜索类别：general 通用 / news 新闻",
                            "enum": ["general", "news"],
                            "default": "general",
                        },
                    },
                    "required": ["query"],
                },
            },
        },
        "handler": web_search,
    })

    # ----------------------------------------------------------------- #
    # AMiner 论文检索（REST，非 MCP）
    #
    # MCP 那个 mcp__aminer__search_paper 的 title 是标题**字面子串**匹配，
    # 堆 4 个以上关键词必然 0 条（详见 src/aminer_search.py 模块文档）。
    # 这个工具走 datacenter 的 QA 接口，支持布尔检索与自然语言。
    # ----------------------------------------------------------------- #
    async def search_paper_smart(args: dict) -> str:
        query = (args.get("query") or "").strip()
        terms = args.get("terms")
        # terms 可能被模型传成 JSON 字符串，救回来
        if isinstance(terms, str):
            try:
                terms = json.loads(terms)
            except json.JSONDecodeError:
                terms = None
        # 形状必须是 list[list[str]]；单层 list 提升一层
        if isinstance(terms, list) and terms and all(isinstance(x, str) for x in terms):
            terms = [[x] for x in terms]
        if not isinstance(terms, list) or not terms:
            terms = None

        def _int(key):
            v = args.get(key)
            if v in (None, "", "null"):
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        venues = args.get("venues")
        if isinstance(venues, str):
            venues = [venues] if venues.strip() else None

        try:
            return await asyncio.to_thread(
                AS.search_papers,
                query,
                terms,
                _int("size") or 8,
                _int("year_from"),
                _int("year_to"),
                _int("min_citations"),
                venues or None,
                args.get("sort") or None,
            )
        except Exception as e:
            return f"AMiner 检索失败：{e}"

    tool_registry.append({
        "name": "search_paper_smart",
        "spec": {
            "type": "function",
            "function": {
                "name": "search_paper_smart",
                "description": (
                    "【写论文查文献首选】AMiner 学术论文检索，支持语义与布尔检索。"
                    "适合『该领域近期有哪些代表性工作』这类探索式检索——"
                    "写引言/综述、找对照工作、核实某个方向的研究现状都用它。"
                    "注意与 mcp__aminer__search_paper 的分工：那个是标题字面子串匹配，"
                    "只适合已知大致标题时定位单篇；探索式检索用本工具。"
                    "拿到 AMiner ID 后可用 mcp__aminer__get_paper_detail 取摘要等详情。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": (
                                "自然语言描述要找什么，如 '铜基催化剂电催化CO2还原制乙烯'。"
                                "带年份/引用/期刊过滤时以本字段为准检索。"
                            ),
                        },
                        "terms": {
                            "type": "array",
                            "items": {"type": "array", "items": {"type": "string"}},
                            "description": (
                                "布尔检索词，二维数组：内层 OR、外层 AND。"
                                "务必为每个概念列出同义变体，学术术语变体多，"
                                "这一步直接决定召回率。"
                                "例：[[\"CO2 reduction\",\"CO2RR\",\"carbon dioxide reduction\"],"
                                "[\"ethylene\",\"C2H4\"],[\"copper\",\"Cu\"]] "
                                "表示三个概念都要命中，每个概念任一变体即可。"
                                "不传则由 query 切词兜底，但召回率明显更差。"
                            ),
                        },
                        "size": {
                            "type": "integer",
                            "description": "返回条数，建议 5-10（上限 20）",
                            "default": 8,
                            "minimum": 1,
                            "maximum": 20,
                        },
                        "year_from": {
                            "type": "integer",
                            "description": "起始年份（含）。写引言要『近期工作』时填，如 2022",
                        },
                        "year_to": {"type": "integer", "description": "截止年份（含）"},
                        "min_citations": {
                            "type": "integer",
                            "description": "引用次数下限，用于筛代表作而非全部文献",
                        },
                        "venues": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "期刊/会议名过滤，如 [\"ACS Catalysis\"]。"
                                "查目标期刊的同类工作时很有用"
                            ),
                        },
                        "sort": {
                            "type": "string",
                            "description": (
                                "排序：relevance 相关度 / recent 最新 / "
                                "citation 高引 / balanced 平衡"
                            ),
                            "enum": ["relevance", "balanced", "recent", "citation"],
                        },
                    },
                    "required": ["query"],
                },
            },
        },
        "handler": search_paper_smart,
    })


# --------------------------------------------------------------------------- #
# skill 加载
# --------------------------------------------------------------------------- #
def _load_skills() -> dict[str, dict]:
    """扫描 SKILL_DIRS，返回 {name: skill 记录}。

    支持两种格式：
    - 目录式：`<skill>/SKILL.md`（可含 `<skill>/scripts/*.py`）。name 取 frontmatter.name 或目录名。
    - 单文件式：`<name>.md`（如 MyAgent 自带的 skills/学术写作.md）。
    同名时靠前的 SKILL_DIRS 优先（自带 skills/ 先于外部 hub）。
    """
    skills: dict[str, dict] = {}
    for base in SKILL_DIRS:
        if not base.exists():
            continue
        for entry in sorted(base.iterdir()):
            skill_md: Path | None = None
            skill_dir: Path | None = None
            if entry.is_dir():
                candidate = entry / "SKILL.md"
                if candidate.exists():
                    skill_md = candidate
                    skill_dir = entry
            elif entry.is_file() and entry.suffix == ".md" and entry.name != "SKILL.md":
                skill_md = entry
                skill_dir = entry.parent
            if skill_md is None:
                continue
            try:
                text = skill_md.read_text(encoding="utf-8")
            except Exception:
                continue
            meta, body = _parse_frontmatter(text)
            name = meta.get("name") or (entry.name if entry.is_dir() else entry.stem)
            if name in skills:
                # frontmatter.name 冲突：回退用目录名（单文件用文件名）避免被覆盖
                name = entry.name if entry.is_dir() else entry.stem
                if name in skills:
                    continue  # 目录名也撞了，跳过
            scripts_dir = skill_dir / "scripts" if skill_dir else None
            script_files = sorted(p.name for p in scripts_dir.glob("*.py")) if scripts_dir and scripts_dir.exists() else []
            skills[name] = {
                "description": meta.get("description", ""),
                "body": body.strip(),
                "path": str(skill_md),
                "dir": str(skill_dir) if skill_dir else "",
                "scripts": script_files,
            }
    return skills


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """解析 --- name: x \n description: y --- 正文。无 frontmatter 则返回空 meta。"""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    block = text[3:end]
    # 闭合栅栏占 text[end:end+4]（"\n---"）。正文从 end+4 起——之前这里判的是
    # text[end+3] 是否为换行，但那个位置永远是栅栏自己的第三个 '-'，
    # 于是每次都走 else 分支，把一个 '-' 漏进正文开头。
    body = text[end + 4:]
    meta: dict[str, str] = {}
    for line in block.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip()
    return meta, body


def _register_skills():
    """注册 use_skill 工具；具体 skill 内容在调用时按 name 动态读取。"""
    skills = _load_skills()
    global _SKILLS_CACHE
    _SKILLS_CACHE = skills

    # 只给模型短元数据，完整正文仍由 use_skill 调用后加载。限制目录总长度，避免
    # 外部 SKILLSHUB 安装很多 skill 后又把首轮 prompt 撑大。
    catalog_budget = int(os.environ.get("SKILL_CATALOG_BUDGET", "2000"))
    catalog_items: list[str] = []
    used = 0
    for skill_name, skill in skills.items():
        description = " ".join((skill.get("description") or "").split())
        item = f"{skill_name}: {description[:120]}" if description else skill_name
        if used + len(item) > catalog_budget:
            catalog_items.append("…（其余 skill 可按确切名称调用）")
            break
        catalog_items.append(item)
        used += len(item)
    skill_catalog = "；".join(catalog_items) or "（暂无）"

    async def use_skill(args: dict) -> str:
        name = args.get("name", "").strip()
        if name not in skills:
            available = "、".join(skills.keys()) or "无可用 skill"
            return f"未找到 skill「{name}」。可用 skill：{available}"
        s = skills[name]
        header = ""
        if s["scripts"]:
            header = (
                f"（本 skill 提供脚本：{', '.join(s['scripts'])}；"
                f"用 run_skill_script 工具执行：python scripts/<脚本> [参数]）\n\n"
            )
        return header + s["body"]

    tool_registry.append({
        "name": "use_skill",
        "spec": {
            "type": "function",
            "function": {
                "name": "use_skill",
                "description": (
                    "加载一个 skill 的完整指令到上下文。当任务需要某类规范/流程、或需要了解某 skill 怎么用/有哪些脚本时先调用它。"
                    f"以下仅为短目录，正文不会随本工具 schema 一起发送：{skill_catalog}"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "要加载的 skill 名（从上方短目录中选择）",
                        }
                    },
                    "required": ["name"],
                },
            },
        },
        "handler": use_skill,
    })


_SKILLS_CACHE: dict[str, dict] = {}


# --------------------------------------------------------------------------- #
# MCP 客户端管理
# --------------------------------------------------------------------------- #
class MCPManager:
    """连接多个 MCP server，汇总其工具。"""

    def __init__(self):
        # tool_name -> (session, server_name)
        self._sessions: dict[str, tuple[Any, str]] = {}
        self._contexts: list[Any] = []  # 持有 stdio/sse 上下文管理器，避免被 GC
        self._enabled = _MCP_AVAILABLE

    async def connect_all(self, config_path: Path = MCP_CONFIG):
        if not self._enabled:
            print("[tools] mcp SDK 不可用，跳过 MCP server")
            return
        if not config_path.exists():
            print(f"[tools] 无 MCP 配置 {config_path}")
            return
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[tools] MCP 配置解析失败：{e}")
            return

        # 支持两种顶层格式：
        # 1) {"mcpServers": {"<name>": {...}}}  —— 推荐，与 Claude Code/Desktop 一致
        # 2) [{"name": "<name>", ...}, ...]   —— 旧数组格式（向后兼容）
        if isinstance(raw, dict) and "mcpServers" in raw:
            servers = []
            for name, cfg in raw["mcpServers"].items():
                cfg = dict(cfg)
                cfg["name"] = name
                servers.append(cfg)
        elif isinstance(raw, list):
            servers = raw
        else:
            print("[tools] MCP 配置顶层应为 {\"mcpServers\": {...}} 或 [...]")
            return

        for srv in servers:
            if srv.get("_enabled") is False:
                continue
            try:
                await self._connect_one(srv)
            except BaseException as e:
                # BaseException 而非 Exception：MCP SDK 在 task group 里抛的
                # CancelledError（继承 BaseException）会穿透 except Exception，
                # 把整个 connect_all 连同后续 server 一起拖垮。这里兜住单个 server
                # 的任何失败（含鉴权失败、网络、Cancel），不影响其他 server 加载。
                print(f"[tools] MCP server「{srv.get('name')}」连接失败：{type(e).__name__}: {e}")

    @staticmethod
    def _expand(value):
        """把字符串里的 ${ENV_VAR} 占位符替换成环境变量值，避免 key 明文写配置。

        如 "https://mcp.aminer.cn/sse" 的 headers 里 "Bearer ${AMINER_TOKEN}" → 用环境变量替换。
        未设的环境变量替换为空串并告警。
        """
        if not isinstance(value, str):
            return value
        import re
        def _sub(m):
            var = m.group(1)
            v = os.environ.get(var)
            if v is None:
                print(f"[tools] 警告：环境变量 {var} 未设置，MCP 配置里的 ${{{var}}} 替换为空")
                return ""
            return v
        return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", _sub, value)

    async def _connect_one(self, srv: dict):
        name = srv["name"]
        # transport 缺省时按字段推断：有 url → sse，有 command → stdio
        transport = srv.get("transport")
        if not transport:
            transport = "sse" if srv.get("url") else "stdio"

        # 解析 headers（可选）：展开 ${ENV_VAR}，用于 Bearer token 等鉴权
        # 注意：未设环境变量时 _expand 返回空串，会让 "Bearer ${KEY}" 变成
        # "Bearer "（尾部空 token），这是非法 HTTP 头值（httpx LocalProtocolError）。
        # 所以展开后若值仅剩 0~1 个 token（空串或纯 "Bearer"），跳过该 header，
        # 让服务降级（如 Firecrawl 走 keyless）。
        raw_headers = srv.get("headers") or {}
        headers = {}
        for k, v in raw_headers.items():
            expanded = self._expand(v).strip()
            if len(expanded.split()) <= 1:
                print(f"[tools] MCP server「{name}」header {k} 展开后 token 为空"
                      f"（环境变量未设？），跳过该 header（服务将走无鉴权/keyless 模式）")
                continue
            headers[k] = expanded
        headers = headers or None

        if transport == "stdio":
            params = StdioServerParameters(
                command=self._expand(srv["command"]),
                args=[self._expand(a) for a in srv.get("args", [])],
                env=srv.get("env"),
            )
            ctx = stdio_client(params)
            read, write = await ctx.__aenter__()
            self._contexts.append(ctx)
        elif transport == "sse":
            url = self._expand(srv["url"])
            ctx = sse_client(url, headers=headers)
            read, write = await ctx.__aenter__()
            self._contexts.append(ctx)
        elif transport == "streamable-http":
            url = self._expand(srv["url"])
            # streamable_http_client 不直接收 headers，而是收预配好的 httpx AsyncClient
            http_client = create_mcp_http_client(headers=headers) if headers else None
            ctx = streamable_http_client(url, http_client=http_client)
            read, write = await ctx.__aenter__()
            self._contexts.append(ctx)
        else:
            raise ValueError(f"未知 transport: {transport}")

        session = ClientSession(read, write)
        await session.__aenter__()
        self._contexts.append(session)
        await session.initialize()

        tools_resp = await session.list_tools()
        overrides = srv.get("tool_overrides") or {}
        for t in tools_resp.tools:
            tool_name = f"mcp__{name}__{t.name}"
            # 用闭包捕获 server 名与原始工具名
            self._register_mcp_tool(tool_name, name, t, session,
                                    overrides.get(t.name))

        print(f"[tools] MCP server「{name}」已连接，提供 {len(tools_resp.tools)} 个工具")

    @staticmethod
    def _apply_override(params: dict, override: dict, tool_name: str) -> dict:
        """按 mcp_servers.json 的 tool_overrides 修正上游给的参数 schema。

        为什么需要这层：MCP server 的 schema 是别人写的，而它**原样透传给 LLM**，
        字段名/描述/default 全都是模型眼里的提示词。上游一个不起眼的 default 就能
        让工具静默失效——AMiner `search_paper` 的 `title` 带 `default: "LLM"`，
        模型做主题检索时只传 `keyword`（描述写着「关键词」，选它天经地义），
        服务端便把 title 补成 "LLM"，实际查询成了
        「标题含 LLM AND 关键词含 铜基CO2还原」，必然为空。
        返回 `code:200 success:true` + 空 data，**看起来一切正常**。

        实测后果：6 次 search_paper 全部返回 115 字符空壳，模型被迫改用
        firecrawl 抓全文，14 万字符灌进上下文，prompt_tokens 冲到 63330，
        单轮 prefill 48.7s，最终 110s 预算耗尽、收尾调用 ReadTimeout。

        支持三种操作，都作用在 properties 上：
          drop_defaults: [字段名]   删掉该字段的 default（本例的解法）
          描述覆写 field_descriptions: {字段名: 新描述}
          required: [字段名]        提升为必填，逼模型显式给值

        改判据不改代码——新的脏 schema 直接往 mcp_servers.json 里加。
        """
        params = copy.deepcopy(params)
        props = params.get("properties")
        if not isinstance(props, dict):
            return params

        for field in override.get("drop_defaults") or []:
            if isinstance(props.get(field), dict) and "default" in props[field]:
                removed = props[field].pop("default")
                print(f"[tools] {tool_name}: 已移除 {field}.default={removed!r}")

        for field, desc in (override.get("field_descriptions") or {}).items():
            if isinstance(props.get(field), dict):
                props[field]["description"] = desc

        req = override.get("required")
        if req:
            merged = list(dict.fromkeys(list(params.get("required") or []) + list(req)))
            params["required"] = merged
        return params

    def _register_mcp_tool(self, tool_name: str, server: str, mcp_tool, session,
                           override: dict | None = None):
        # 把 MCP tool 的参数 schema 转成 OpenAI function parameters
        # mcp SDK 1.x 用 inputSchema，2.x 用 input_schema，两者都兼容
        params = getattr(mcp_tool, "input_schema", None) or getattr(mcp_tool, "inputSchema", None) \
            or {"type": "object", "properties": {}}
        description = f"[{server}] {mcp_tool.description or mcp_tool.name}"
        if override:
            try:
                params = self._apply_override(params, override, tool_name)
                if override.get("description_suffix"):
                    description += " " + override["description_suffix"]
            except Exception as e:
                # 覆写只是矫正，绝不能因为配置写错就让工具注册失败
                print(f"[tools] {tool_name} schema 覆写失败，按原样注册：{type(e).__name__}: {e}")

        async def handler(args: dict) -> str:
            result = await session.call_tool(mcp_tool.name, args)
            # MCP 结果可能是 text/image 等，取 text 拼接
            parts = []
            for c in (result.content or []):
                if hasattr(c, "text"):
                    parts.append(c.text)
                elif isinstance(c, dict) and "text" in c:
                    parts.append(c["text"])
            return "\n".join(parts) if parts else "(工具返回空)"

        tool_registry.append({
            "name": tool_name,
            "spec": {
                "type": "function",
                "function": {
                    "name": tool_name,
                    "description": description,
                    "parameters": params,
                },
            },
            "handler": handler,
        })
        self._sessions[tool_name] = (session, server)

    async def close(self):
        for ctx in reversed(self._contexts):
            try:
                await ctx.__aexit__(None, None, None)
            except Exception:
                pass


mcp_manager = MCPManager()


# --------------------------------------------------------------------------- #
# 对外接口
# --------------------------------------------------------------------------- #
def build_tool_specs(tool_names: set[str] | None = None, *, include_loader: bool = False) -> list[dict]:
    """组装发给模型的 tools 数组。

    tool_names=None 保留旧调用语义（全部工具），便于诊断脚本和向后兼容；agent loop
    会显式传入本轮 active names，只暴露相关 schema。
    """
    specs = [
        t["spec"]
        for t in tool_registry
        if tool_names is None or t["name"] in tool_names
    ]
    if include_loader:
        specs.append(build_tool_loader_spec())
    return specs


def describe_loaded_tool_groups(groups: list[str], active_names: set[str]) -> str:
    """处理 load_toolset 后返回给模型的简短、确定性结果。"""
    valid = [g for g in groups if g in TOOL_GROUP_DESCRIPTIONS]
    invalid = [g for g in groups if g not in TOOL_GROUP_DESCRIPTIONS]
    loaded = sorted(tool_names_for_groups(valid))
    active_names.update(loaded)
    parts = []
    if loaded:
        parts.append(f"已加载 {len(loaded)} 个工具：{', '.join(loaded)}。请在下一轮调用所需工具。")
    else:
        parts.append("没有加载到新工具；对应 MCP 可能未连接，或所选工具组为空。")
    if invalid:
        parts.append(f"未知工具组：{', '.join(invalid)}。")
    return " ".join(parts)


def get_tool_names() -> list[str]:
    return [t["name"] for t in tool_registry]


# 单个工具结果塞回 history 的字符上限。
#
# ⚠️ 这道闸门此前**完全不存在**——工具返回多长就原样进 history，而 history
# 每轮都要重新 prefill。2026-08-11 那次 116s ReadTimeout 就是这么来的：
# 4 次 firecrawl 共 14.3 万字符灌进上下文，prompt_tokens 7844 → 63330，
# 单轮 prefill 48.7s，预算耗尽后收尾调用只剩 clamp 兜底的 1s，必死。
#
# get_paper_detail 是同一个病：一次调用把整段 abstract（常 1500+ 字符）
# 连同 data 数组里的全部字段吐回来，检索几篇就能顶掉几千 token。
#
# 8000 字符 ≈ 2000~2500 token（中文按 1 字 1 token 更少）。取这个量级是因为：
# 单篇论文的标题 + 摘要 + 作者 + 年份约 2000 字符，8000 够放三四篇的核心信息；
# 再多的部分对写作几乎无增量，却按轮次累计地吃 prefill。
MAX_TOOL_RESULT_CHARS = int(os.environ.get("MAX_TOOL_RESULT_CHARS", "8000"))


def _cap_result(name: str, result: str) -> str:
    """把过长的工具结果截断后再塞回 history。

    ⚠️ **必须留下明确的截断说明**，不能默默切掉：模型看到半截 JSON 会以为
    数据就这些，可能据此得出错误结论（比如认为某字段不存在）。说清楚被截了
    多少、以及「需要更多就换更精确的查询」，它才知道该怎么办。
    """
    if len(result) <= MAX_TOOL_RESULT_CHARS:
        return result
    dropped = len(result) - MAX_TOOL_RESULT_CHARS
    return (
        result[:MAX_TOOL_RESULT_CHARS]
        + f"\n\n…（本次 {name} 返回共 {len(result)} 字符，为控制上下文长度已截断 "
          f"{dropped} 字符。若需要被截掉的内容，请用更精确的参数重新调用，"
          f"不要假设未显示的字段不存在。）"
    )


async def execute_tool_call(name: str, args: dict) -> str:
    """路由执行单个 tool_call，返回字符串结果。失败也返回字符串，不抛异常。

    结果超长时按 MAX_TOOL_RESULT_CHARS 截断——见该常量处的说明。
    """
    for t in tool_registry:
        if t["name"] == name:
            try:
                result = await t["handler"](args)
                if not isinstance(result, str):
                    result = json.dumps(result, ensure_ascii=False)
                return _cap_result(name, result)
            except Exception as e:
                tb = traceback.format_exc()
                return f"工具「{name}」执行出错：{e}\n{tb}"
    return f"未找到工具「{name}」。可用：{', '.join(get_tool_names())}"


async def init_tools():
    """服务启动时调用：注册 builtin + skill + 连接 MCP。"""
    _register_builtin()
    _register_skills()
    print(f"[tools] builtin + skill 工具已注册：{get_tool_names()}")
    await mcp_manager.connect_all()
    if get_tool_names():
        print(f"[tools] 全部工具就绪：{get_tool_names()}")
    else:
        print("[tools] 无可用工具（连 builtin 都没有，异常）")
