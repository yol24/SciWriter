"""请求/响应抓包日志 —— 用来看清广场探测到底发了什么、我们的帧什么时候发出去的。

动机：接入向导第 2 步的探测由平台自动发起，我们既看不到它的请求体，也不知道
5s 超时卡在哪一段。没有这层日志，「探测快速路径」的识别特征只能靠猜。

产出：`logs/requests/YYYY-MM-DD.jsonl`，一行一条 JSON（JSONL 便于 grep/jq）。
每次请求产生两类记录：

  {"kind":"request",  "rid":..., "ts":..., "method":..., "path":..., "query":...,
   "headers":{...}, "body":..., "client":...}
  {"kind":"response", "rid":..., "status":..., "elapsed_ms":..., "marks":[...],
   "frames":[{"t_ms":..., "preview":...}], "frame_count":..., "body":...}

`marks` 是请求内部的阶段打点（附件拉取完成 / 首个上游调用返回 / …），
`frames[].t_ms` 是每个 SSE 帧**实际发出**的相对毫秒数。两者合起来就能定位
5s 到底耗在附件拉取、上游 prefill 还是首帧。

开关（默认关闭，避免生产环境无意义写盘）：

  REQLOG=1                 总开关
  REQLOG_DIR=logs/requests 落盘目录
  REQLOG_BODY_MAX=20000    请求/响应体截断字符数
  REQLOG_FRAME_PREVIEW=200 单帧预览截断字符数
  REQLOG_HEADERS=1         是否记 headers（脱敏后）

⚠️ 日志里有用户对话内容。目录已加进 .gitignore，服务器上注意文件权限。
"""

import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


def _now() -> datetime:
    """带时区的本地时间。

    带 offset 是为了和清小搭后台的时间戳对得上——排查探测失败时要拿两边的
    时间做对照，裸的 naive 时间在跨时区沟通时会引起误判。
    """
    return datetime.now().astimezone()


# --------------------------------------------------------------------------- #
# 探测识别
#
# 放这里而不是 app.py，是为了让 dev/reqlog_view.py 也能用同一份判据——
# 日志里标的「疑似探测」必须和线上实际拦下的是同一批，否则排查会被带偏。
# 本模块无重依赖（只有标准库），日志查看脚本 import 它不会拉起 FastAPI/加载 .env。
#
# 判据以 max_tokens == 1 为核心：接入向导的 minimalChat 探测发的就是
# {"stream":true,"max_tokens":1,"messages":[{"role":"user","content":"你好"}]}
# （指南 §7.1 / §11）。真实用户不会要一个 1 token 的回答；退一步说即便真有，
# 诚实的响应本来也只能是一个 token。
#
# 其余三条用于收窄，宁可漏判（退回正常路径，最坏就是慢）也不能误判
# （正常对话被回一句敷衍）。
# --------------------------------------------------------------------------- #
PROBE_MAX_TOKENS = 1        # 探测发的就是 1；>1 一律走正常路径
PROBE_MAX_CONTENT = 32      # "你好"/"hi"/"ping" 这个量级


def looks_like_probe(body: Any) -> bool:
    """判断是否为广场接入探测的 minimalChat 请求（四重与，全部满足才算）。"""
    if not isinstance(body, dict):
        return False
    # 1) max_tokens 必须显式为 1（None/缺失/更大值都不是探测）。
    #    先排 bool——Python 里 True == 1，不挡的话 {"max_tokens": true} 会被误判。
    mt = body.get("max_tokens")
    if isinstance(mt, bool) or mt != PROBE_MAX_TOKENS:
        return False
    # 2) 恰好一条 user 消息
    msgs = body.get("messages") or []
    if len(msgs) != 1 or not isinstance(msgs[0], dict):
        return False
    if msgs[0].get("role") != "user":
        return False
    # 3) 内容是短字符串。content 为数组（多模态附件）时一律不算探测
    content = msgs[0].get("content")
    if not isinstance(content, str) or len(content.strip()) > PROBE_MAX_CONTENT:
        return False
    # 4) 不带工具相关字段——探测不会发这些
    return not (body.get("tools") or body.get("tool_choice") or body.get("functions"))

# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
ENABLED = os.environ.get("REQLOG", "").strip().lower() in ("1", "true", "yes", "on")

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = Path(os.environ.get("REQLOG_DIR") or (_PROJECT_ROOT / "logs" / "requests"))

BODY_MAX = int(os.environ.get("REQLOG_BODY_MAX", "20000"))
FRAME_PREVIEW = int(os.environ.get("REQLOG_FRAME_PREVIEW", "200"))
LOG_HEADERS = os.environ.get("REQLOG_HEADERS", "1").strip().lower() not in ("0", "false", "no", "off")

# 只抓这些路径（探测和对话都在这里，静态文件下载没必要记）
WATCH_PREFIXES = ("/v1/",)

# 这些头的值要脱敏——Authorization 里是本服务的 credential，泄露等于泄露密钥
_SENSITIVE_HEADERS = {"authorization", "x-api-key", "api-key", "cookie", "proxy-authorization"}


def _mask(value: str) -> str:
    """脱敏：保留前后各 4 字符，中间抹掉。便于确认「是哪把 key」而不泄露 key。"""
    if not value:
        return ""
    if len(value) <= 12:
        return "***"
    return f"{value[:4]}…{value[-4:]}(len={len(value)})"


def _truncate(s: str, limit: int) -> str:
    if limit > 0 and len(s) > limit:
        return s[:limit] + f"…[truncated {len(s) - limit} chars]"
    return s


def _sanitize_headers(headers) -> dict:
    out = {}
    for k, v in headers.items():
        out[k] = _mask(v) if k.lower() in _SENSITIVE_HEADERS else v
    return out


def _logfile() -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    return LOG_DIR / f"{_now().strftime('%Y-%m-%d')}.jsonl"


def _write(record: dict) -> None:
    """追加一行 JSONL。日志失败绝不能影响主流程，所以整个吞掉异常。"""
    try:
        line = json.dumps(record, ensure_ascii=False, default=str)
        with open(_logfile(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as e:  # noqa: BLE001 —— 日志故障不该拖垮请求
        print(f"[reqlog] 写日志失败（已忽略）：{type(e).__name__}: {e}")


# --------------------------------------------------------------------------- #
# 单次请求的记录器
# --------------------------------------------------------------------------- #
class RequestRecorder:
    """挂在 request.state 上，贯穿一次请求的生命周期。

    计时用 perf_counter：它同样是单调钟（不受系统时间调整影响），但分辨率是
    100ns，而 Windows 上 time.monotonic() 的分辨率是 15.6ms —— 后者会把
    「附件拉取 → tools 构建 → 首帧」这些毫秒级的阶段差全部抹成 0.0ms，
    正好是我们要测的那段。Deadline 那边测的是几十秒量级，用 monotonic 无妨。
    """

    def __init__(self, rid: str):
        self.rid = rid
        self.t0 = time.perf_counter()
        self.marks: list[dict] = []
        self.frames: list[dict] = []
        self._frame_count = 0
        # 响应记录只写一次。流式正常收尾时由 sse() 写，中间件的 finally 据此跳过；
        # 客户端中途断开导致 sse() 没走完时，则由中间件补写。
        self.logged = False

    def ms(self) -> float:
        return round((time.perf_counter() - self.t0) * 1000, 1)

    def mark(self, name: str, **extra: Any) -> None:
        """阶段打点：附件拉取完成、上游首字节、agent loop 结束……"""
        rec = {"t_ms": self.ms(), "name": name}
        if extra:
            rec.update(extra)
        self.marks.append(rec)

    def frame(self, raw: str) -> None:
        """记一个 SSE 帧发出的时刻。raw 是完整的 `data: {...}\\n\\n` 文本。"""
        self._frame_count += 1
        # 全量存帧会让日志爆掉（长回答上千帧），只留前 40 帧 + 最后一帧的时刻。
        # 探测场景帧数极少，够用；长对话主要关心开头的延迟分布。
        if self._frame_count <= 40:
            self.frames.append({
                "t_ms": self.ms(),
                "preview": _truncate(raw.strip(), FRAME_PREVIEW),
            })
        elif self._frame_count % 50 == 0:
            self.frames.append({"t_ms": self.ms(), "preview": f"…第 {self._frame_count} 帧"})

    @property
    def frame_count(self) -> int:
        return self._frame_count


# --------------------------------------------------------------------------- #
# 对外 API：给 app.py 调用
# --------------------------------------------------------------------------- #
def get(request) -> RequestRecorder | None:
    """从 request 取出本次的 recorder；未开启日志时返回 None。"""
    if not ENABLED:
        return None
    return getattr(request.state, "reqlog", None)


def mark(request, name: str, **extra: Any) -> None:
    """便捷打点：recorder 不存在时静默跳过，调用处不用写 if。"""
    rec = get(request)
    if rec is not None:
        rec.mark(name, **extra)


def frame(request, raw: str) -> None:
    """便捷记帧：同上。"""
    rec = get(request)
    if rec is not None:
        rec.frame(raw)


def log_request(rid: str, request, body_bytes: bytes) -> None:
    """落盘请求侧记录。body 按原始字节解码，看得到平台实际发的编码。"""
    try:
        body_text = body_bytes.decode("utf-8")
        body_repr: Any = json.loads(body_text)
    except UnicodeDecodeError:
        body_repr = {"_raw_bytes_hex": body_bytes[:2000].hex(), "_note": "非 UTF-8"}
    except json.JSONDecodeError:
        body_repr = _truncate(body_bytes.decode("utf-8", errors="replace"), BODY_MAX)
    else:
        # 能解析成 JSON 就存结构化的，但仍要防超长（附件 base64 之类）
        dumped = json.dumps(body_repr, ensure_ascii=False)
        if len(dumped) > BODY_MAX:
            body_repr = _truncate(dumped, BODY_MAX)

    record = {
        "kind": "request",
        "rid": rid,
        "ts": _now().isoformat(timespec="milliseconds"),
        "method": request.method,
        "path": request.url.path,
        "query": str(request.url.query or ""),
        "client": f"{request.client.host}:{request.client.port}" if request.client else None,
        "body_bytes": len(body_bytes),
        "body": body_repr,
    }
    if LOG_HEADERS:
        record["headers"] = _sanitize_headers(request.headers)
    _write(record)


def log_response(rec: RequestRecorder, status: int, *, body: str | None = None,
                 streaming: bool = False, error: str | None = None) -> None:
    """落盘响应侧记录。流式请求在 [DONE] 之后调用，marks/frames 才是全的。"""
    if rec.logged:
        return
    rec.logged = True
    record = {
        "kind": "response",
        "rid": rec.rid,
        "ts": _now().isoformat(timespec="milliseconds"),
        "status": status,
        "streaming": streaming,
        "elapsed_ms": rec.ms(),
        "marks": rec.marks,
    }
    if streaming:
        record["frame_count"] = rec.frame_count
        record["frames"] = rec.frames
        # 首帧延迟单列——探测 5s 超时最关心的就是这个数
        if rec.frames:
            record["first_frame_ms"] = rec.frames[0]["t_ms"]
    if body is not None:
        record["body"] = _truncate(body, BODY_MAX)
    if error:
        record["error"] = error
    _write(record)


# --------------------------------------------------------------------------- #
# 中间件
# --------------------------------------------------------------------------- #
async def middleware(request, call_next):
    """抓请求体 + 建 recorder + 在响应体真正发完之后收尾。

    ⚠️ 坑：BaseHTTPMiddleware 会把**任何**响应（包括 JSONResponse）重新包成
    内部的 _StreamingResponse，此刻 body 还没产出——所以不能在 call_next 返回
    后直接读 `response.body`（读不到，判断 `hasattr(response,"body")` 恒为 False，
    结果就是一条响应记录都写不出来）。正确做法是包住 body_iterator，等它被
    真正消费完再落盘，这样耗时也才是「到最后一个字节」的真实耗时。

    SSE 的每帧时刻仍由 sse() 内部通过 reqlog.frame() 记录——只有生成器内部
    知道每帧何时产出。流式的 log_response 也由 sse() 在 [DONE] 后自己调，
    这里通过 rec.logged 去重，避免重复写一条。
    """
    if not ENABLED or not request.url.path.startswith(WATCH_PREFIXES):
        return await call_next(request)

    rid = uuid.uuid4().hex[:12]
    rec = RequestRecorder(rid)
    request.state.reqlog = rec

    # 读 body 会消耗请求流，但 BaseHTTPMiddleware 传进来的是 _CachedRequest：
    # 它在 body() 时把字节存进 self._body，之后端点再读会自动重放。
    #
    # ⚠️ 千万别自己覆盖 request._receive 去「把 body 塞回去」——多余且有害：
    # SSE 期间 Starlette 用同一个 receive 监听客户端断开，等的是 http.disconnect；
    # 自制的 receive 若再返回 http.request，会抛
    # `RuntimeError: Unexpected message received: http.request`，
    # 流在第一帧之后直接断掉（现象：SSE 只发出 role 帧就没了）。
    body_bytes = await request.body()

    log_request(rid, request, body_bytes)

    try:
        response = await call_next(request)
    except Exception as e:
        # 记一笔再抛，别把异常吃掉——探测失败时这条就是唯一线索
        log_response(rec, 500, error=f"{type(e).__name__}: {e}")
        raise

    rec.mark("response_start", status=response.status_code)
    response.headers["x-request-id"] = rid

    is_sse = "text/event-stream" in response.headers.get("content-type", "")
    inner = getattr(response, "body_iterator", None)
    if inner is None:
        # 理论上走不到（BaseHTTPMiddleware 总会包一层），留个兜底别漏记
        log_response(rec, response.status_code, streaming=is_sse)
        return response

    async def _tap():
        """透传响应体，同时攒下非流式的 body，末尾收尾落盘。"""
        collected = bytearray()
        try:
            async for chunk in inner:
                # SSE 的内容已由 reqlog.frame() 逐帧记过，这里不再重复攒（省内存）
                if not is_sse and len(collected) < BODY_MAX * 4:
                    collected.extend(chunk)
                yield chunk
        finally:
            # 流式若已由 sse() 自己收尾（正常走到 [DONE]），这里就不重复写；
            # 但客户端中途断开时 sse() 收不了尾，仍需由这里补一条。
            if not rec.logged:
                body_text = collected.decode("utf-8", errors="replace") if collected else None
                log_response(rec, response.status_code, body=body_text, streaming=is_sse)

    response.body_iterator = _tap()
    return response
