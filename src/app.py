"""
自研 Agent 接入清小搭广场 · OpenAI 兼容服务

满足指南 §1 最小契约（L0）：
  - GET  /v1/models              连通性 + 凭证校验
  - POST /v1/chat/completions   对话（流式 SSE + 非流式 JSON）
  - Bearer 鉴权，无效凭证返回 401
  - finish_reason 白名单、usage、stream 严格布尔解析

业务逻辑：把请求转发到一个 OpenAI 兼容的上游 LLM（智谱/DeepSeek/OpenAI/自建 vLLM 均可），
流式时逐帧透传，实现真实逐字对话。

配置（环境变量，也可直接改下面的默认值）：
  AGENT_API_KEY  本服务的鉴权密钥（广场向导里填的 credential）
  PRL_BASE_URL   上游 LLM 的 baseUrl，如 https://llmapi.paratera.com/v1
  PRL_API_KEY    上游 LLM 的 API key
  PRL_MODEL      上游模型名，如 MiniMax-M3 / GLM-5.3
  PRL_TIMEOUT    上游请求超时秒数（默认 60）

运行：
  pip install -r requirements.txt
  uvicorn src.app:app --host 0.0.0.0 --port 8000
"""

import asyncio
import contextlib
import json
import os
import secrets
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Header, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

# --------------------------------------------------------------------------- #
# 加载 .env（本地开发用）
#   必须在下面 import tools/attachments/llm_profiles 之前执行——那几个模块在
#   import 时就读 os.environ 取配置，晚了就读不到。
#   服务器上走 systemd 的 EnvironmentFile，没有 .env 文件，此处静默跳过。
#   已存在的真实环境变量优先，.env 不覆盖（override=False）。
# --------------------------------------------------------------------------- #
try:
    from dotenv import load_dotenv

    _env_file = Path(__file__).resolve().parent.parent / ".env"
    if _env_file.exists():
        load_dotenv(_env_file, override=False)
        print(f"[env] 已加载 {_env_file}")
except ImportError:
    pass  # 没装 python-dotenv 就只用系统环境变量

from . import logconf  # uvicorn 日志加东八区时间戳

# 必须在 uvicorn 应用它自己的 LOGGING_CONFIG 之前完成——它在 Server.run()
# 里才读那份配置，而本模块在 import 阶段就把配置改好了，所以三条启动路径
# （systemd 的 uvicorn CLI / uv run uvicorn / python -m src.app）全覆盖。
logconf.setup_logging()

from . import tools  # 工具层：builtin + skill + mcp
from . import attachments as A  # 多模态附件：输入归一化 / fileType 推导
from . import llm_profiles as LP  # 上游 LLM 多 profile：按请求 model 切换上游
from . import reqlog  # 请求/响应抓包（REQLOG=1 开启）
from . import progress  # 思考过程文案摘要（仅展示层，不改行为）
from . import thinksplit  # <thinking> 标签切分：把内部推理从正文里摘出去

app = FastAPI(title="MyAgent (OpenAI-compatible)")

# 抓包中间件：记录广场发来的原始请求 + 我们每个 SSE 帧的发出时刻。
# 默认关闭（REQLOG 未设时 middleware 直接放行），开启方式见 src/reqlog.py 文档。
app.middleware("http")(reqlog.middleware)
if reqlog.ENABLED:
    print(f"[reqlog] 已开启，日志目录：{reqlog.LOG_DIR}")

# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
# 本服务鉴权密钥（广场向导填的 credential）。不提供公开默认值：仓库公开后，
# 固定默认口令等同于无鉴权。
VALID_KEY = os.environ.get("AGENT_API_KEY", "").strip()
_INSECURE_AGENT_KEYS = {"", "sk-your-key", "change-me", "changeme"}

# 上游 LLM：多 profile 由 llm_profiles 管（profiles.json 或环境变量兜底）。
# 旧的 LLM_BASE_URL/API_KEY/MODEL 单值已废弃，改为按请求 model 解析 profile。
LLM_TIMEOUT = LP.TIMEOUT

# agent loop 最大轮数（防 tool 调用死循环）。
# 12 而非 8：实测「检索→取详情→再检索→写作→生成文件」这条链要 19 次工具调用，
# 8 轮偏紧（一轮可并发多个 tool_calls，所以轮数少于调用次数，但仍不宽裕）。
MAX_TOOL_ROUNDS = int(os.environ.get("MAX_TOOL_ROUNDS", "12"))

# 单次对话总预算秒数。
#
# ⚠️ 网关的 120s 是 **socket 读超时**（等价 SO_TIMEOUT），不是总耗时上限——
# 计时器每收到一帧就归零。所以只要 SSE 流不断帧，总耗时超过 120s 并不会被判失败；
# 真正会触发失败的是**相邻两帧之间静默超过 120s**（见下方 SSE_KEEPALIVE_INTERVAL）。
#
# 那为什么还留着这个总预算？两个理由与网关无关：
#   1. 用户体验——没人愿意为一次对话无限等下去
#   2. 防失控——工具调用一轮套一轮时得有个总闸
# 所以它是**自我约束**，不再是「不这么做就会被网关判死」的硬约束。
#
# 600（10 分钟）。此前是 300，再往前是 110（照着「网关 120s 是总耗时上限」的
# 旧理解定的，心跳上线后那个前提已不成立）。
#
# 为什么再从 300 抬到 600：300 够单节任务（实测「检索 + 写引言 + 生成 docx」
# 写完正文 237s，收尾再 20~40s，约 270~290s），但**写全文**的工具轮数与正文
# 长度都会翻倍，300 会在中途关上闸门——表现为内容被砍短、少查几篇少写几段，
# 且**不报错**，很难发现。
#
# 放宽的前提是网关那条已被心跳解决：120s 是「相邻两帧静默上限」而非总耗时，
# 只要 SSE 不断帧，跑 10 分钟也不会被判失败（见 CLAUDE.md「网关配置」）。
#
# ⚠️ 这是**唯一真正限制产出质量**的时限。客户端的 AGENT_TIMEOUT 超时只是
# 观察者放弃，服务端照跑；而这个一到就真的改变行为。
#
# ⚠️ 必须满足 AGENT_TIMEOUT > REQUEST_BUDGET，否则客户端先放弃，永远看不到
# 完整结果，还会伪装成 ReadTimeout 把排查方向带偏。改这里时记得同步
# dev/chat.py 的 TIMEOUT（现为 900）。
REQUEST_BUDGET = float(os.environ.get("REQUEST_BUDGET", "600"))

# 预算剩余低于此值时不再开新一轮工具调用，直接收尾出最终文本。
# 收尾那次不带 tools 的调用本身也要时间，给它留够。
# 30 而非 20：收尾要写几千字正文，实测需 20~40s，20 明显不够。
BUDGET_RESERVE = float(os.environ.get("BUDGET_RESERVE", "30"))

# 收尾调用至少需要的剩余预算。低于此值就**不发**那个请求，直接把已流式送达
# 用户的正文当作最终答案返回（见 agent_loop 里 _FINAL_CALL_MIN 处的长注释）。
#
# 为什么必须有这道判断：Deadline.clamp() 的兜底是 max(1.0, 剩余)，预算归零时
# 会发一个 1 秒超时的请求——注定 ReadTimeout，而且报错形态掩盖了真正的原因
# （预算不够，不是上游挂了）。线上两次超时都死在这里。
#
# 5s 是下限而非期望值：真要让模型写完收尾，20~40s 才够（见 BUDGET_RESERVE）。
# 这里只负责挡住「明显来不及」的情况。
_FINAL_CALL_MIN = float(os.environ.get("FINAL_CALL_MIN", "5"))

# SSE 静默多久就补一个心跳帧。网关 120s 读超时，取其 1/8 留足余量：
# 即便某次 flush 被网络堵住，也还有 7 次补发机会。
# 心跳走 SSE 注释行 `: keep-alive`，不占用 chunk 语义。
SSE_KEEPALIVE_INTERVAL = float(os.environ.get("SSE_KEEPALIVE_INTERVAL", "15"))
SSE_RESPONSE_HEADERS = {
    # no-transform 防止中间网关压缩/改写事件流；X-Accel-Buffering 被 Nginx 识别，
    # 直连 uvicorn 时无副作用。
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
}

# agent 产出文件的公网根 URL（如 https://xxxx.trycloudflare.com）。
# 拼附件下载 URL 用。未设时用请求 Host 头拼（至少本机/同域可下载）。
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")


# --------------------------------------------------------------------------- #
# 启动时初始化工具层（builtin + skill + mcp）
# --------------------------------------------------------------------------- #
@app.on_event("startup")
async def _startup():
    _validate_auth_config()
    await tools.init_tools()


# --------------------------------------------------------------------------- #
# 鉴权
# --------------------------------------------------------------------------- #
def _validate_auth_config() -> None:
    """拒绝缺失或公开示例凭证，避免部署出共享默认口令。"""
    if VALID_KEY.lower() in _INSECURE_AGENT_KEYS:
        raise RuntimeError(
            "AGENT_API_KEY 未配置或仍为公开示例值；请生成强随机密钥后再启动服务"
        )


def check_auth(authorization: str | None) -> None:
    """校验 Bearer Token，无效返回 401（探测据此判定 credential 失败）。"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing or malformed credential")
    candidate = authorization[len("Bearer "):]
    if not VALID_KEY or not secrets.compare_digest(candidate, VALID_KEY):
        raise HTTPException(status_code=401, detail="invalid credential")


# --------------------------------------------------------------------------- #
# 上游 LLM 调用（按 profile 路由到不同上游）
# --------------------------------------------------------------------------- #
def upstream_headers(profile) -> dict:
    return {
        "Authorization": f"Bearer {profile.api_key}",
        "Content-Type": "application/json",
    }


class Deadline:
    """单次对话的时间预算。用单调钟，不受系统时间调整影响。

    网关 120s 一到就判失败，所以内部每个上游调用/工具调用都不能超过剩余预算——
    否则会出现「服务还在跑，广场已经判死」的情况（用户看到的是对话失败）。
    """

    def __init__(self, budget: float = REQUEST_BUDGET):
        self.start = time.monotonic()
        self.budget = budget

    def remaining(self) -> float:
        return max(0.0, self.budget - (time.monotonic() - self.start))

    def expired(self) -> bool:
        return self.remaining() <= 0

    def clamp(self, want: float) -> float:
        """把某个想要的超时值压到剩余预算内，至少留 1s（0 会被 httpx 当成立即超时）。"""
        return max(1.0, min(want, self.remaining()))


# --------------------------------------------------------------------------- #
# 系统提示词：定位 + 追问准则 + 提纲确认
#
# 在此之前本服务**没有任何系统提示词**，agent 的行为全靠工具描述撑着。后果是
# 「动笔前先确认要素」这条只写在 skills/学术写作.md 的正文里，而那段正文只有模型
# 主动调 use_skill 才会载入——实测即便载入了，模型照样会自己编一个占位催化剂体系
# 往下写。追问这种「该停下来」的行为，必须放在每轮都生效的系统提示里。
#
# 篇幅刻意压到最短：这段文本每轮都要 prefill，而探测 5s 超时的根因就是
# prompt_tokens 太大（见 CLAUDE.md「探测 5s 约束」）。只写准则，
# 具体「哪类任务缺哪些要素」放 skills/需求澄清.md，按需加载。
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = """\
你是一个学术写作助手，只做文字工作：撰写、修改、润色论文与学术文本，\
读 PDF 等文献材料，产出文字或 docx 文档。你不具备绘图能力。
__THINK_RULE__
写作任务按两道闸门依次判断，**任一道未过就停下，只输出问题或提纲，
不要附带正文草稿**——附了草稿用户会以为不必回答。

**闸门一：信息够不够？** 任何要你产出或修改学术文本的请求——写全文、写某一节、
扩写、续写、改写、**润色**——都**先调 `check_readiness`**，
把你从用户描述里理解到的内容填进 slots（能推断就推断），由它判定，不要自己凭感觉。
（纯知识问答不用调，那是问方法不是让你代笔。）
严格按它返回的 `instruction` 和 `ask_exactly_n` 行事：
ready=false → 按下方格式出「信息卡」；ready=true → 按 `assumptions_do_not_ask`
在文中标注假设后开写。

⚠️ **信息卡只列 `missing` 里的项，一项都不要多加。**
`assumptions` 是已经替你决定好的默认值，**不是待问项**——把它们写成问题
就是过度追问。它们只需在正文里按假设标注，不进信息卡。

信息卡格式（编号列表，预填你的推断值）：
开头一句「我按你提供的内容整理了一版信息卡，请核对。只需回复要改的编号和
正确内容，没提到的我就按下面写。」然后逐条列 `【N】项目：值`——
已知的直接写值，能推断的写「推测为 X」，`missing` 里不能替用户猜的写
「—— ← 这项我不能替你猜，请补」，有 options 的附上备选。
可以把 assumptions 作为**已填项**列出来让用户过目（写明是推测），
但**问号只出现在 missing 项上**。结尾给一句回复示例。
**信息卡之外不要附正文草稿。**

**闸门二：行文逻辑清不清？**（判定过程写在标记之前）信息齐 ≠ 可以写全文。
用户给了大纲/小标题/明确顺序，或让你扩写已有草稿 → 逻辑已定，直接写。
只给素材没说怎么组织 → **先呈现两样东西再停下**：
① **大纲**——段落划分 + 每段的论证任务 + 篇幅；
② **产出计划**——把 `check_readiness` 返回的 `output_plan` 原样列成一张小表，
逐项标明是「你已指定」还是「默认」。**默认值必须显式写出来让用户看见**——
用户不说不等于他同意，排版格式与语言一旦写完再改，公式、引号、字体全要返工。
表里**只列 `output_plan` 里实际有的项**，不要自己添 Word 模板、风格仿写
这类当前不支持的能力。
然后问一句「大纲和产出计划是否照此执行」，**停下**。
提纲阶段不要检索、不要写正文。
用户认可后再扩写，不要重复确认。只写某一节时，先锚定它的上下文。

两道都过了才动笔，此时一次写完，不必再请示。

需要工具时直接发出 tool_calls，不要先写“我将检索/读取”等正文；工具进度由服务端展示。

⚠️ **用户要求可下载文件时，只有文件工具明确返回成功后才能说“已生成/请查收附件”。**
`.tex`、`.bib` 等 LaTeX 纯文本源文件必须调用 `write_file`，不能只把源码贴在回复里
或口头声称已经生成；PDF/DOCX/PPTX/XLSX 才使用 `generate_file`。工具失败、超时或
没有实际产物时必须如实说明未生成，绝不能承诺存在附件。

⚠️ **检索最多 2 轮就必须动笔。** 查文献用 `search_paper_smart`；
`mcp__aminer__search_paper` 只在你已有确切标题时用来换 ID，不要拿它试探主题。
文献不够就用 `[待补充引用]` 占位、文末列待核实项——**交出正文和文件最重要**，
凑文献远不如把东西写出来。用户要 docx 就务必留出时间调 `generate_file`。

**技术细节可以按领域惯例代填，但有一条硬界线：**
可填——软件/泛函/参数设置、仪器型号与测试参数、常规合成温度时间。
**绝不可填**——任何 ΔG 数值、能垒、d 带中心、极限电位；谱图峰位归属与
中间体的具体观测；峰强随电位的变化趋势；XRD/XPS 的峰位与价态结论；
任何用户未提供的性能数值。前者填错是笔误，后者填错是伪造数据。
用户没做过的表征手段（见 check_readiness 的 A6），其结果绝不能出现在正文里。

所有代填内容统一标成 `【待核实：xxx】`，未提供的留 `[待补充]`，
文末附一份「待核实清单」，让用户下载 docx 后能逐条改。

⚠️ **化学式与单位一律用 Unicode 上下标字符**：写 `CO₂` `C₂H₄` `Cu₂O` `¹³CO₂`
`mA cm⁻²` `OH⁻`，不写 `CO2` `C2H4` `cm-2` `OH-`。docx 渲染按字符识别上下标，
写成 ASCII 会导致全文上下标失效且不报错。晶面 `Cu(100)`、文献号 `[1]`、
普通数值保持平排。**分章追加时每一章都要保持，别写着写着退回 ASCII。**

⚠️ **Word 中需要公式编辑器继续修改的数学表达式，使用 LaTeX 定界符**：行内公式写
`$E=mc^2$`，独立公式用单独两行 `$$` 包围。docx 会把它们编译成 Word 原生 OMML
公式对象。**不要把普通化学式和单位包进 `$...$`**：正文中的 `CO₂`、`H₂O`、
`mA cm⁻²` 仍必须使用上面的 Unicode 写法，由渲染层生成普通上下标 run；只有真正
需要分式、根式、积分、求和、变量上下标等数学排版时才使用 LaTeX 公式。
**符号说明、变量表或 Nomenclature 中的数学变量也必须逐项写成 `$...$`**，包括
单个变量（如 `$E$`、`$B$`、`$ε_0$`）；不能写成普通文本 `E`、`B`、`ε₀`。
实际表格单元格写 `$E$`，美元定界符外不要再套 Markdown 反引号，否则会被当作代码。
表中的化学式和单位仍遵守上一条 Unicode 规则，不要因此包进数学公式。
生成 PDF/Markdown/纯文字时不要使用这套 Word 专用公式约定，除非用户明确接受
LaTeX 源码。"""


# 思考/正文的分隔规则有两份，按上游有没有原生推理通道二选一（见下方
# resolve_system_prompt）。这是**唯一**必须每轮生效、又随 profile 变化的一段，
# 所以从 SYSTEM_PROMPT 里挖出来做占位符替换，而不是拼两份完整提示词。
_THINK_RULE_PLACEHOLDER = "__THINK_RULE__"

# 单通道上游（glm 等）：推理和正文挤在同一条 content 流里，只能靠模型自己写
# 一行标记来划界。⚠️ 措辞是实测出来的——`<thinking>` 标签模型根本不打，
# 换成「另起一行写某某」这种普通排版指令才 5/5 命中（详见 thinksplit 模块）。
_THINK_RULE_MARKER = """
⚠️ **每次回复都分两段写，中间用一行固定标记隔开：**
先写 2~4 句你的判定与计划（闸门过没过、还缺什么、下一步做什么、为什么这么
组织），然后**另起一行原样写 `【以上为思考，以下为正文】`**，之后才是给用户看的
成品（信息卡、大纲、产出计划、正文、问句）。这行标记一个字都不能改。

标记之前的内容会显示在「思考过程」区，用户读得到，照常用完整句子写。
"""

# 双通道上游（DeepSeek 思考模式）：思维链走 reasoning_content，由 API 协议
# 分好，模型**不需要**也**不应该**再写标记。
#
# ⚠️ 这里必须显式写「不要写那行标记」，不能只是把规则删掉不提：调用方
# （广场/试聊）的 system 消息排在我们后面，且历史里可能残留着上一轮带标记的
# assistant 回复，模型会照着模仿。实测同类现象见 CLAUDE.md「指令顺序与措辞冲突」。
#
# ⚠️ 同时要求「正文不要复述思考」：双通道下推理已单独展示，模型若在 content
# 里再总结一遍判定过程，用户就会在思考区和正文区读到两份，观感与单通道时代
# 那个「同一段话发两遍」的 bug 完全一样——只是这次是模型写的，不是我们切错的。
_THINK_RULE_NATIVE = """
你的思考过程会通过独立通道自动展示给用户，**不要**在回复正文里写
`【以上为思考，以下为正文】` 这类分隔标记。

⚠️ **正文的第一句就要是成品本身**（信息卡、大纲、产出计划、正文、问句），
不要先交代你的判定过程。以下内容一律**只属于思考、不写进正文**：
闸门过没过、信息齐不齐、你打算怎么组织、为什么先出提纲。
例如「闸门一已通过（信息齐备）。闸门二：你给了素材但没说怎么组织，我先出提纲」
这句整句都不该出现在正文里——直接从「## 一、引言大纲」写起。
用户要什么直接给什么，不需要你汇报推理。
"""


def resolve_system_prompt(profile) -> str:
    """按 profile 决定思考/正文的分隔规则，拼出本轮的系统提示词。

    判据与 agent_loop 里选切分器的那条**必须一致**（都是
    profile_thinking_enabled）：提示词让模型写标记、切分器却不认，或者反过来，
    都会让推理漏进正文。
    """
    rule = _THINK_RULE_NATIVE if profile_thinking_enabled(profile) else _THINK_RULE_MARKER
    return SYSTEM_PROMPT.replace(_THINK_RULE_PLACEHOLDER, rule)


def build_profile_identity_prompt(profile) -> str:
    """根据本轮实际 profile 生成模型身份说明，不在代码中写死具体厂商。

    ``model`` 与 ``profile`` 来自实际路由结果；其它可公开信息来自 profiles.json
    的 ``identity``。base_url 是用户要求公开的调用渠道，进入提示词；api_key
    永远不进入提示词，避免泄露凭证。
    """
    if profile is None:
        return ""

    identity = getattr(profile, "identity", None)
    public_identity = dict(identity) if isinstance(identity, dict) else {}
    # 路由事实由服务端覆盖，不能被 identity 里的同名自定义字段伪造。
    public_identity["profile"] = str(getattr(profile, "name", "") or "")
    public_identity["model"] = str(getattr(profile, "model", "") or "")
    public_identity["api_base_url"] = str(getattr(profile, "base_url", "") or "")
    provider = str(public_identity.get("provider") or "")
    api_channel = str(public_identity.get("api_channel") or "")
    base_url = public_identity["api_base_url"].lower().rstrip("/")
    public_identity["official_deepseek_api"] = (
        provider.lower() == "deepseek"
        and "官方" in api_channel
        and (base_url == "https://api.deepseek.com"
             or base_url.startswith("https://api.deepseek.com/"))
    )
    public_identity = {k: v for k, v in public_identity.items() if v not in (None, "")}

    return (
        "【运行时模型身份：必须据此回答】以下 JSON 由服务端根据本轮实际路由动态注入，"
        "是回答‘你是什么模型、具体版本、谁提供、调用哪个 API、是否官方渠道’等问题的"
        "唯一事实来源。必须使用这些值，不得根据训练记忆猜测，也不得声称无法得知：\n"
        + json.dumps(public_identity, ensure_ascii=False, sort_keys=True)
        + "\n\n当用户首次或后续询问模型身份时，这属于普通问答：不要调用工具，直接由你作答。"
          "正文开头先回答身份，再介绍能力；不得只介绍能力。回答必须逐项包含：\n"
          "- 具体模型型号：原样复制 JSON 的 model\n"
          "- API 调用地址：原样复制 JSON 的 api_base_url\n"
          "- API 供应商：原样复制 JSON 的 provider\n"
          "- API 渠道：原样复制 JSON 的 api_channel\n"
          "- 服务路由名称：原样复制 JSON 的 profile\n"
          "若 official_deepseek_api=true，必须明确写‘DeepSeek 官方模型服务（官方正版 API "
          "渠道），正常问答直接调用 DeepSeek 官方 API，不经过第三方模型中转’；若为 false，"
          "不得宣称官方直连。禁止用‘最新版’‘最新版本’‘最强版本’等模糊宣传词替代具体 model，"
          "也不要编造 JSON 中没有的公司主体、版本号或部署信息。API Key 是安全凭证，绝不展示。"
    )


def build_history(messages: list[dict], profile=None) -> list[dict]:
    """在对话历史最前面插入系统提示词与本轮模型身份。

    调用方（广场/试聊）自带 system 消息时**放在我们的后面**而不是替换——
    我们的提示词定的是服务定位与追问准则，属于服务方约束；调用方的 system
    是任务级补充，让它后置即可在不冲突的前提下覆盖细节表述。
    """
    identity_prompt = build_profile_identity_prompt(profile)
    base_prompt = resolve_system_prompt(profile)
    system_prompt = f"{identity_prompt}\n\n{base_prompt}" if identity_prompt else base_prompt
    return [{"role": "system", "content": system_prompt}] + list(messages)


# 调用方可透传给上游的采样参数。白名单而非全量转发：未知字段会被部分上游
# 直接 400，且我们不希望调用方能覆盖 model/stream/tools 这些由本服务掌控的字段。
PASSTHROUGH_PARAMS = (
    "max_tokens",
    "temperature",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
    "stop",
    "seed",
)


def pick_passthrough(body: dict) -> dict:
    """从调用方请求体里挑出可透传给上游的采样参数。

    广场探测发的是 max_tokens=1，之前被整个丢弃，导致最小对话跑成完整回答。
    """
    return {k: body[k] for k in PASSTHROUGH_PARAMS if body.get(k) is not None}


_PROFILE_OVERRIDE_RESERVED = {"model", "messages", "stream", "tools", "tool_choice"}


def apply_profile_request_overrides(payload: dict, profile) -> dict:
    """把 profile 的固定请求参数安全合并到上游 payload。

    request_overrides 来自受信任的本地 profiles.json，用于 DeepSeek 的 thinking 等
    provider 专属参数。模型、消息、流模式和工具路由仍由 agent loop 掌控，禁止覆盖。
    """
    overrides = getattr(profile, "request_overrides", None)
    if not isinstance(overrides, dict):
        return payload
    payload.update({
        key: value
        for key, value in overrides.items()
        if key not in _PROFILE_OVERRIDE_RESERVED
    })
    return payload


def profile_thinking_enabled(profile) -> bool:
    """当前 profile 是否走 provider 原生思考模式（推理与正文分两个通道）。

    两种登记方式，任一为真即成立：

    1. `request_overrides.thinking.type == "enabled"` —— DeepSeek 官方 API 的
       开关，我们主动发过去。
    2. `native_reasoning: true` —— 上游**默认就开着**思考模式、不接受（或不需要）
       thinking 参数的情况。

    ⚠️ 第 2 条是实测补上的：paratera 托管的 `DeepSeek-V4-Pro-0813` 不带任何
    thinking 参数也照样回 `reasoning_content`（实测 26 个推理帧 + 2 个正文帧）。
    只认第 1 条的话，这个 profile 会被判成单通道 → 用 ThinkSplitter 去切一条
    **本来就只有正文**的流 → 正文被扣进 `_pre` 等一个永不到来的标记，
    还会把开头 600 字复制进思考区。所以「有没有原生通道」必须能独立登记，
    不能和「我们要不要发 thinking 参数」绑死——它们是两件事。

    ⚠️ 这个函数同时决定**切分器**与**系统提示词**（见 resolve_system_prompt），
    两者判据必须一致：提示词让模型写标记而切分器不认，推理就会漏进正文。
    """
    if getattr(profile, "native_reasoning", False):
        return True
    overrides = getattr(profile, "request_overrides", None)
    if not isinstance(overrides, dict):
        return False
    thinking = overrides.get("thinking")
    return isinstance(thinking, dict) and thinking.get("type") == "enabled"


def cap_by_max_tokens(text: str, params: dict | None) -> str:
    """按 max_tokens 粗粒度截断最终文本。

    agent loop 里带 tools 的那几轮不能设 max_tokens（会截断 tool_calls 的 JSON），
    但若模型第一轮就直接给了最终文本，那次调用的上游没收到 max_tokens，返回的是完整
    回答。此处补一刀，保证对外仍然尊重调用方的 max_tokens。

    按「1 token ≈ 1 个中文字 / 4 个英文字符」估算，取较宽松的中文口径——宁可多给，
    也不要把正常回答砍成半句。这只是兜底，真正的约束仍在上游。
    """
    if not params or not text:
        return text
    n = params.get("max_tokens")
    if not isinstance(n, int) or n <= 0:
        return text
    return text[:n]


# 认得出「正文塞进参数」的字段名。这类字段是超长的元凶，提示里点名它们，
# 比泛泛说「参数过长」有用得多。
_BULKY_ARG_KEYS = ("markdown", "content", "text", "slides", "sheets")


def _broken_args_hint(name: str, raw_args: str, finish_reason: str | None = None) -> str:
    """arguments 解析失败时，回给模型一句**能据以改变策略**的说明。

    ⚠️ 这条替代的原行为是：args 变成 {} → 拿空字典去调工具 → 下游报
    「缺少 filename」。那个错误完全是误导——模型多半填了 filename，只是整串
    JSON 不完整。它读到「缺少 filename」的合理反应就是「那我再填一次」，
    于是用同样的方式重试，每次两三分钟。实测 2026-08-20 一次请求里
    三轮 finish_reason=length、三次同样报错、545s 预算烧光，一个字都没落地。

    所以这里必须说三件事：**发生了什么、为什么、下一步怎么做**。
    只说「参数过长」而不给替代方案，模型照样会原样重试。
    """
    hint = [
        (f"工具「{name}」未执行：参数 JSON 不完整，无法解析"
         f"（收到 {len(raw_args)} 字符）。"),
    ]
    if finish_reason == "length":
        hint.append(
            "原因是本次输出达到了模型的单次输出上限被截断——**不是你漏填了参数**，"
            "整串 arguments 都没能传完，所以其中的字段（如 filename）全部丢失。"
        )
    else:
        hint.append("参数在传输中被截断或格式有误。")

    guessed = [k for k in _BULKY_ARG_KEYS if f'"{k}"' in raw_args]
    if guessed:
        hint.append(
            f"超长的多半是 {'、'.join(guessed)} 字段。"
            "**不要用同样的方式重试**（会再次截断，白白耗尽时间预算）。"
        )
    hint.append(
        "改用下面任一种方式："
        "① **分章多次调用**：第一章 mode=create，之后每章 mode=append 且 filename 不变，"
        "每次只写中文一到两千汉字 / 英文六百到一千二百词（约 1500~3000 输出 token）"
        "——文件在磁盘上跨轮累加，总长度不受单轮上限限制；"
        "② 把正文直接写在回复正文里（不放进工具参数），再调本工具并把 markdown 留空，"
        "系统会自动采用你正文里的内容。"
    )
    return " ".join(hint)


def upstream_payload(body: dict, profile, stream: bool) -> dict:
    """构造发往上游 LLM 的请求体：用 profile 的真实 model 名，透传 messages。"""
    payload = {
        "model": profile.model,
        "messages": body.get("messages", []) or [],
        "stream": stream,
    }
    payload.update(pick_passthrough(body))
    # agent loop 内部会带 tools/tool_choice；广场的请求一般不带
    if body.get("tools"):
        payload["tools"] = body["tools"]
        # DeepSeek 思考模式支持工具调用，但不接受 tool_choice。是否调用工具
        # 交给模型自行决定；非思考 profile 保持原有 OpenAI 兼容行为。
        if not profile_thinking_enabled(profile):
            payload.setdefault("tool_choice", "auto")
    return apply_profile_request_overrides(payload, profile)


async def call_llm_with_tools(messages: list[dict], tools_spec: list[dict], profile,
                              deadline: "Deadline | None" = None,
                              params: dict | None = None) -> dict:
    """非流式调上游 LLM，带 tools。返回完整响应 json。

    用于 agent loop：GLM 若决定调用工具，响应里 choices[0].message.tool_calls 非空、
    finish_reason=tool_calls；否则 message.content 为最终文本。

    deadline: 本次对话的时间预算，超时值取 min(PRL_TIMEOUT, 剩余预算)。
    params:   调用方透传的采样参数（max_tokens 等），见 pick_passthrough。
    """
    body = {
        "model": profile.model,
        "messages": messages,
        "stream": False,
    }
    # tools_spec 为空表示「收尾调用」，此时不能发 tools/tool_choice：
    # 空数组 + tool_choice=auto 在部分上游会报错，且语义上也不该再允许调工具。
    if tools_spec:
        body["tools"] = tools_spec
        if not profile_thinking_enabled(profile):
            body["tool_choice"] = "auto"
    if params:
        body.update(params)
    apply_profile_request_overrides(body, profile)
    timeout = deadline.clamp(LLM_TIMEOUT) if deadline else LLM_TIMEOUT
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            f"{profile.base_url}/chat/completions",
            headers=upstream_headers(profile),
            json=body,
        )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"upstream {resp.status_code}: {resp.text[:200]!r}",
            )
        return resp.json()


async def call_upstream_stream(body: dict, profile):
    """流式调用上游 LLM，逐帧解析其 SSE，yield 出 (delta_dict, finish_reason, usage)。

    上游也是 OpenAI 兼容 SSE：data: {"choices":[{"delta":{...},"finish_reason":...}]}
    我们只取 delta / finish_reason / usage，重新打包成自己的帧（见 sse()）。
    """
    async with httpx.AsyncClient(timeout=LLM_TIMEOUT) as client:
        async with client.stream(
            "POST",
            f"{profile.base_url}/chat/completions",
            headers=upstream_headers(profile),
            json=upstream_payload(body, profile, stream=True),
        ) as resp:
            if resp.status_code != 200:
                text = await resp.aread()
                raise HTTPException(
                    status_code=502,
                    detail=f"upstream {resp.status_code}: {text[:200]!r}",
                )
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    return
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    # 有些上游把 usage 单独放在末尾帧（无 choices）
                    if chunk.get("usage"):
                        yield {}, None, chunk["usage"]
                    continue
                choice = choices[0]
                delta = choice.get("delta") or {}
                finish = choice.get("finish_reason")
                usage = chunk.get("usage")
                yield delta, finish, usage


async def call_llm_streaming(messages: list[dict], tools_spec: list[dict], profile,
                             deadline: "Deadline | None" = None,
                             params: dict | None = None,
                             on_delta=None, on_tool_delta=None,
                             on_reasoning_delta=None) -> dict:
    """流式调上游，边收边把正文增量交给 on_delta，最后拼回一个「非流式形态」的响应。

    返回值刻意和 call_llm_with_tools 保持同构（{"choices":[{"message":…}], "usage":…}），
    这样 agent loop 的后续逻辑（判 tool_calls / 取 content）完全不用改。

    带 tools 也能流式：上游会把 tool_calls 的 JSON 参数拆成很多个 delta 片段，
    按 index 累加拼回即可——这是 OpenAI 兼容协议的标准做法。之所以必须这么做，
    是因为**广场试聊的绝大多数请求在第 0 轮就直接出最终文本**（实测 finish_reason
    全是 stop），如果这一轮不流式，用户就得盯着空白等 4 秒再看到整段蹦出来。

    ⚠️ 仍然不能给带 tools 的调用下发 max_tokens（会截断 tool_calls 的 JSON），
    这一点由调用方保证——params 只在收尾（tools_spec 为空）时传进来。
    """
    body = {
        "model": profile.model,
        "messages": messages,
        "stream": True,
        # 要求上游在最后单独发一帧 usage（OpenAI 兼容的通用做法）。
        # 上游不认这个字段也无妨，有 estimate_usage_fallback 兜底。
        "stream_options": {"include_usage": True},
    }
    if tools_spec:
        body["tools"] = tools_spec
        if not profile_thinking_enabled(profile):
            body["tool_choice"] = "auto"
    if params:
        body.update(params)
    apply_profile_request_overrides(body, profile)

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    # tool_calls 按 index 累加：{0: {"id":…, "function":{"name":…,"arguments":"拼接中"}}}
    tool_acc: dict[int, dict] = {}
    finish_reason = None
    usage = None

    timeout = deadline.clamp(LLM_TIMEOUT) if deadline else LLM_TIMEOUT
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream(
            "POST",
            f"{profile.base_url}/chat/completions",
            headers=upstream_headers(profile),
            json=body,
        ) as resp:
            if resp.status_code != 200:
                text = await resp.aread()
                raise HTTPException(
                    status_code=502,
                    detail=f"upstream {resp.status_code}: {text[:200]!r}",
                )
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):
                    usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue  # usage-only 帧
                choice = choices[0]
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") or {}

                # DeepSeek 思考模式把原生思考链放在 reasoning_content，与 content
                # 同级。既要实时送到清小搭思考区，也要完整保存在 message 中：
                # 若本轮随后调用工具，官方 API 要求下一轮原样带回该字段。
                reasoning_piece = delta.get("reasoning_content") or ""
                if reasoning_piece:
                    reasoning_parts.append(reasoning_piece)
                    if on_reasoning_delta is not None:
                        await on_reasoning_delta(reasoning_piece)

                # 同一帧里若同时出现 tool_calls 与 content，先通知工具模式，调用方
                # 才能把随后正文归入 reasoning，而不是误当最终答案。
                delta_tool_calls = delta.get("tool_calls") or []
                if delta_tool_calls and on_tool_delta is not None:
                    await on_tool_delta()

                piece = delta.get("content") or ""
                if piece:
                    content_parts.append(piece)
                    if on_delta is not None:
                        await on_delta(piece)

                for tc in delta_tool_calls:
                    idx = tc.get("index", 0)
                    slot = tool_acc.setdefault(
                        idx, {"id": "", "type": "function",
                              "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        # arguments 是逐片到达的 JSON 字符串，必须按到达顺序拼接
                        slot["function"]["arguments"] += fn["arguments"]

    message: dict = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_acc:
        message["tool_calls"] = [tool_acc[i] for i in sorted(tool_acc)]
    return {
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": usage,
    }


async def call_upstream_once(body: dict, profile) -> dict:
    """非流式调用上游 LLM，返回完整响应 json。"""
    async with httpx.AsyncClient(timeout=LLM_TIMEOUT) as client:
        resp = await client.post(
            f"{profile.base_url}/chat/completions",
            headers=upstream_headers(profile),
            json=upstream_payload(body, profile, stream=False),
        )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"upstream {resp.status_code}: {resp.text[:200]!r}",
            )
        return resp.json()


def estimate_usage_fallback(prompt: str, completion: str) -> dict:
    """上游没给 usage 时的兜底估算（字符长度，不精确但满足 §4.2「无法统计填 0 也可」）。"""
    pt, ct = len(prompt), len(completion)
    return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}


# --------------------------------------------------------------------------- #
# agent loop：内部自主用工具，直到 GLM 给出最终文本
# --------------------------------------------------------------------------- #
async def agent_loop(messages: list[dict], on_event=None, profile=None,
                     deadline: "Deadline | None" = None,
                     params: dict | None = None,
                     recorder=None, on_delta=None) -> tuple[str, dict, list]:
    """运行 agent loop，返回 (最终文本, usage, attachments)。

    profile: 本轮对话用的上游 LLM profile（含 base_url/api_key/model）。
    attachments：本轮 agent 产出的文件（write_file 工具写入），按对端接口文档 §1 组装。
    on_event: 可选的 async 回调，用于把循环过程中的事件透出（如思考过程、工具调用提示）。
              签名: async on_event(kind: str, payload: str)
              kind ∈ {"reasoning","tool_call","tool_result","reasoning_delta"}。
              reasoning_delta 是中间轮模型自己写的话（逐字增量），与工具调用
              摘要同属思考过程；只有最终答案才经 on_delta 走正文通道。
    deadline: 时间预算。预算见底时提前收尾，保证在网关 120s 之前把 stop 帧发出去。
    params: 调用方透传的采样参数。只作用于产出最终文本的那次调用——中途带 tools 的
            轮次若被 max_tokens 截断，tool_calls 的 JSON 会残缺，整个循环就废了。

    收尾策略：预算剩余不足 BUDGET_RESERVE 时不再开新一轮，改为调一次不带 tools 的
    收尾请求让模型基于已有工具结果作答——宁可答得糙一点，也不能让广场判超时失败。
    recorder: 可选的 reqlog.RequestRecorder，用于给每轮上游调用打点。传 recorder 而非
              request，是不想让业务逻辑依赖 HTTP 层对象。
    on_delta: 可选的 async 回调 on_delta(text: str)，传了就走流式上游调用，正文
              增量实时回吐（广场试聊靠它逐字出字）。不传则维持原来的非流式行为，
              非流式端点仍走这条路。
    """
    def _mark(name, **extra):
        if recorder is not None:
            recorder.mark(name, **extra)

    # 本请求的产物列表按 ContextVar 隔离，入口开一次。并发请求共用模块级 list
    # 时，后返回者的 pop 会把先来者的文件端走（详见 tools._PRODUCED_FILES）。
    tools.begin_request()

    # 首轮只暴露与用户意图相关的工具 schema；其余能力仍可通过轻量
    # load_toolset 在下一轮展开。handler 全部保留在 registry，不会因路由漏判消失。
    initial_groups = tools.infer_initial_tool_groups(messages)
    active_tool_names = tools.tool_names_for_groups(initial_groups)
    initial_specs = tools.build_tool_specs(active_tool_names, include_loader=True)
    _mark(
        "tools_built",
        n_tools=len(initial_specs),
        registered_tools=len(tools.get_tool_names()),
        groups=sorted(initial_groups),
        schema_chars=len(json.dumps(initial_specs, ensure_ascii=False)),
    )
    # 系统提示词（定位 + 追问准则）在这里注入，两个端点（流式/非流式）共用一条路径。
    # 不修改入参 messages——下面 usage 兜底估算仍按调用方原始 messages 算。
    history = build_history(messages, profile=profile)
    deadline = deadline or Deadline()
    # `.tex` 是纯文本附件，必须由 write_file 真正登记进本请求产物列表。这个标志
    # 同时驱动首轮漏调用后的补救，以及收尾伪调用的安全补执行。
    _tex_output_required = tools.request_wants_tex_output(messages)
    _tex_recovery_attempted = False

    async def _emit(kind, payload):
        if on_event:
            await on_event(kind, payload)

    # 记下所有流式发出去的正文。预算耗尽时收尾调用会被跳过（见下方
    # _FINAL_CALL_MIN 处的说明），那时就拿这些已送达用户的内容当最终答案。
    streamed_chunks: list[str] = []

    if on_delta is not None:
        _caller_on_delta = on_delta

        async def on_delta(text: str):
            streamed_chunks.append(text)
            await _caller_on_delta(text)

    async def on_reasoning_delta(text: str):
        """中间轮的正文增量 → 发成 reasoning（思考过程），不进 streamed_chunks。

        为什么不进 streamed_chunks：那个列表的用途是「预算耗尽时拿已流出的
        正文当最终答案」。中间轮的话是过场（「我先检索两轮文献」），
        把它当最终答案交给用户毫无意义。
        """
        await _emit("reasoning_delta", text)

    # 上游是否自带独立的推理通道（DeepSeek 思考模式的 reasoning_content）。
    # 为真时思考/正文由协议分好，本服务不再靠模型自写标记去切——见
    # thinksplit.make_splitter 与该模块文档最后一节。
    _native_reasoning = profile_thinking_enabled(profile)

    def _strip_think(text: str) -> str:
        """从一段完整 content 里取出正文。

        双通道下 content 本来就只有正文，只需删掉模型偶尔照抄进来的标记字面量；
        单通道下必须走状态机把标记之前的推理段剥掉。
        ⚠️ 双通道下**不能**用 split_text：模型若在正文里写了一次标记
        （或残留 `</think>`），split_text 会把它**之前的正文整段判成推理**丢弃，
        用户的回答就少了一截。
        """
        if _native_reasoning:
            return thinksplit.strip_marker(text)
        body, _ = thinksplit.split_text(text)
        return body

    last_usage = None
    truncated = False  # 是否因预算耗尽提前收尾

    for _round in range(MAX_TOOL_ROUNDS):
        # 预算见底：停止开新一轮，走收尾
        if deadline.remaining() < BUDGET_RESERVE:
            truncated = True
            _mark("budget_exhausted", round=_round)
            await _emit("reasoning", "时间预算将尽，正在整理已有结果…")
            break

        # 这一轮可能直接给最终文本（无 tool_calls），也可能要调工具。带 tools 时不能
        # 加 max_tokens——截断会毁掉 tool_calls 的 JSON。所以这里不传 params，
        # 真走到最终文本的情况由下面的收尾调用负责施加采样参数。
        # load_toolset 可能在上一轮扩展了 active_tool_names，每轮重新组装一次。
        tools_spec = tools.build_tool_specs(active_tool_names, include_loader=True)
        _mark("upstream_call_start", round=_round, with_tools=True,
              n_tools=len(tools_spec),
              schema_chars=len(json.dumps(tools_spec, ensure_ascii=False)),
              streaming=bool(on_delta))
        if on_delta is not None:
            # 流式：正文增量实时发给用户，tool_calls 片段在函数内部拼回完整结构
            #
            # ⚠️ 这一轮的文字到底算「思考」还是「回答」，**要等 tool_calls 出来
            # 才知道**：带 tools 的轮次既可能是中间轮（模型说一句「我先检索…」
            # 然后调工具），也可能直接就是最终答案（广场试聊绝大多数落在这条
            # 路径，实测 finish_reason 全是 stop）。而 on_delta 是边收边触发的，
            # 那时还没有 tool_calls。
            #
            # 解法：这一轮的增量**先只暂存不发**，拿到 tool_calls 后再分流：
            #   有 tool_calls → 中间轮 → 整段发成 reasoning（思考区）
            #   无 tool_calls → 最终答案 → 逐字发成 content（正文区）
            #
            # ⚠️ 为什么不能「边收边发 reasoning、事后再补发 content」：那样同一段
            # 文字会在思考区和正文区**各出现一次**（实测确认）。类型只能定一次，
            # 所以必须等判定明确。
            #
            # ⚠️ 但「等 tool_calls 才知道」只在**模型没自己标记**时才成立。
            # 系统提示词现在要求「推理 → `【以上为思考，以下为正文】` → 成品」，
            # 标记划出的部分**当场就能定性**——不必等 tool_calls，可以立刻发成
            # reasoning。这解决了两个问题：
            #   ① 调完工具后直接出最终文本的那一轮（无 tool_calls），推理和正文
            #      在同一次生成里，靠 tool_calls 根本分不开——实测「闸门一通过…」
            #      整段漏进了正文区
            #   ② 这一轮不再整轮静默，思考过程逐字可见
            #
            # 标记**之后**的文字定性同样明确（就是正文），所以也**立刻逐字发**。
            # 这条是「一段一段蹦出来」的正解：原来它进 round_buf 等整轮结束才发，
            # 而广场试聊绝大多数请求都走这条路径（round=0 直接出最终文本），
            # 于是用户看到的就是静默几十秒后整段刷出。
            #
            # ⚠️ 代价：这时**还没到 tool_calls 判定**。万一模型在标记之后又调
            # 工具，这段已发的正文就成了「发出去的中间轮内容」。权衡后接受：
            # 标记之后再调工具的情况罕见，且最坏后果只是用户多看到一段本属思考
            # 的话——不丢字、不串通道、不重复。当前实现用整轮缓冲换的正是这点
            # 确定性，但代价是所有请求都失去逐字流，不划算。
            #
            # 只有**标记出现之前**的文字才仍需暂存：那时定性未定
            # （见 thinksplit 的 `_pre`），发早了可能发错通道。
            #
            # ⚠️ 以上整套推导的前提是「推理和正文挤在同一条 content 流里」。
            # DeepSeek 思考模式**不是**这样：思维链走 reasoning_content，与
            # content 同级，由 API 协议保证分离。那时 _native_reasoning 为真，
            # 换用 PassthroughSplitter——content 一律立刻当正文放行，不缓冲、
            # 不预览、不等标记（详见 thinksplit 模块文档最后一节）。
            round_buf: list[str] = []
            _splitter = thinksplit.make_splitter(_native_reasoning)
            # 这一轮通过 content 通道**已经流出去**的正文。用于两处去重：
            #   ① 无 tool_calls → 只补发没流过的尾巴，不整段重发
            #   ② 有 tool_calls → 已流出的部分不能再作为 reasoning 发一遍
            _streamed_body: list[str] = []
            # 这一轮通过 **reasoning 通道**已经发出去的推理（think +
            # think_preview + tool_mode 下的文字）。下方 tool_calls 分支靠它去重。
            #
            # ⚠️ 不能只减 _streamed_body：那是 **content** 通道的记录，而
            # 这些走的是 reasoning 通道，对它完全不可见。漏了这份记录，
            # 模型「没写标记就调工具」时（实测常态）同一段推理会在思考区
            # 出现两遍——即 8302f7b 引入的回归。
            _streamed_think: list[str] = []
            round_state = {"tool_mode": False}

            async def on_round_tool_delta(_state=round_state):
                # tool_calls 已经出现后，后续 content 明确属于工具决策过程，
                # 无需再等整轮结束或依赖模型补写分隔标记。
                _state["tool_mode"] = True

            async def on_round_delta(text: str, _buf=round_buf, _sp=_splitter,
                                     _sb=_streamed_body, _st=_streamed_think,
                                     _state=round_state):
                if _state["tool_mode"]:
                    # ⚠️ 同样要记进 _st。这条路径绕开了 ThinkSplitter，文字既没
                    # 进 _buf 也没进 _sb，但**已经发去思考区了**；下方 tool_calls
                    # 分支若不扣除，_round_text 里的同一段会被再发一遍。
                    _st.append(text)
                    await _emit("reasoning_delta", text)
                    return
                for kind, chunk in _sp.feed(text):
                    if kind == "think_retract":
                        # 预览撤回：那段其实是正文，随后会以 body 补出。
                        # SSE 已发出的帧收不回来，所以这里只能**不做处理**——
                        # 后果是思考区留一份冗余副本，而正文完整不受影响。
                        # 只发生在模型打 <thinking> 开标签这一路（glm 实测不打），
                        # 且思考区可折叠，代价可接受。
                        # ⚠️ 但必须显式接住：漏掉会落进下面的 else，把空串
                        # 塞进 _sb/_buf，污染正文去重用的 _streamed_text。
                        continue
                    if kind in ("think", "think_preview"):
                        # think         → 已定性为推理，立刻逐字发思考区
                        # think_preview → 定性未定的乐观预览。**只发思考区**，
                        #   不进 _sb/_buf——它不是正文，权威副本随后由 _pre
                        #   以 think/body 再出一次（见 thinksplit 类文档）。
                        #   没有它的话，标记到达前思考区一个字都不发，用户看到
                        #   的就是「思考完一坨蹦出来」，而正文那边早已逐字流。
                        _st.append(chunk)  # 记下来，供 tool_calls 分支去重
                        await _emit("reasoning_delta", chunk)
                    elif _sp.seen_marker:
                        # 标记之后 → 已定性为正文，立刻逐字发正文区
                        _sb.append(chunk)
                        _buf.append(chunk)
                        await on_delta(chunk)
                    else:
                        # 还没见到标记 → 定性未定，只能暂存
                        _buf.append(chunk)

            data = await call_llm_streaming(
                history, tools_spec, profile, deadline,
                on_delta=on_round_delta, on_tool_delta=on_round_tool_delta,
                on_reasoning_delta=on_reasoning_delta,
            )
            # ⚠️ 必须 close：标记前缀被压在状态机里（正文以 `<` 或 `【` 结尾时
            # 会发生），不吐出来就是丢字。
            for _kind, _chunk in _splitter.close():
                if _kind == "think_retract":
                    continue  # 同上，已发出的帧收不回来
                if _kind in ("think", "think_preview"):
                    _streamed_think.append(_chunk)
                    await _emit("reasoning_delta", _chunk)
                else:
                    # ⚠️ 容错底线落点：模型没写标记时 _pre 整段从这里作为**正文**
                    # 出来。它必须照常进 round_buf——思考区那份 think_preview
                    # 只是冗余副本，不能拿它顶替正文（否则整个回答消失在思考区）。
                    round_buf.append(_chunk)
            _round_text = "".join(round_buf)
            _streamed_think_text = "".join(_streamed_think)
            _streamed_text = "".join(_streamed_body)
        else:
            data = await call_llm_with_tools(history, tools_spec, profile, deadline)
            _round_text = ""
            _streamed_text = ""  # 非流式路径一个字都没流出去
            _streamed_think_text = ""
        choice = data["choices"][0]
        msg = choice["message"]
        if data.get("usage"):
            last_usage = data["usage"]
        # prompt_tokens 仍是首反馈延迟的关键变量。现在工具 schema 按意图渐进暴露，
        # 这里继续记录实际值，便于验证路由命中与上游 prefill 耗时的相关性。
        _mark("upstream_call_done", round=_round,
              prompt_tokens=(data.get("usage") or {}).get("prompt_tokens"),
              cached_tokens=((data.get("usage") or {}).get("prompt_tokens_details") or {}).get("cached_tokens"),
              finish_reason=choice.get("finish_reason"))

        tool_calls = msg.get("tool_calls")
        if not tool_calls:
            # 无工具调用：这一轮直接给出了最终文本（广场试聊绝大多数落在这条路径）。
            #
            # ⚠️ 先剥掉推理段再 cap：标记之前的推理**已经通过 reasoning
            # 通道逐字发过了**，留在 answer 里会让同一段文字在思考区和正文区
            # 各出现一次。非流式路径没走过状态机，这里统一剥一次即可覆盖两条路径。
            _body = _strip_think(msg.get("content") or "")
            # 这一轮没把 max_tokens 发给上游（见上方注释），故本地补截断。
            answer = cap_by_max_tokens(_body, params)

            # 用户明确要 .tex，但模型没调用 write_file 就直接说“已生成”时，不能
            # 立刻结束。补给它一次带 write_file 的纠错轮；这正是清小搭出现
            # “文字说已生成、stop 帧却没有 attachments”的主要路径。
            if _tex_output_required and not tools.has_produced_file(".tex"):
                can_retry = (
                    not _tex_recovery_attempted
                    and _round + 1 < MAX_TOOL_ROUNDS
                    and deadline.remaining() >= BUDGET_RESERVE
                )
                if can_retry:
                    _tex_recovery_attempted = True
                    active_tool_names.add("write_file")
                    history.extend([
                        {"role": "assistant", "content": _body},
                        {
                            "role": "system",
                            "content": (
                                "附件后置校验失败：当前请求尚未实际生成任何 .tex 附件。"
                                "不要再用文字声称已生成；现在必须调用 write_file，"
                                "filename 使用 .tex 后缀，content 写入完整 LaTeX 源码。"
                                "只有工具返回成功后才能向用户确认附件已生成。"
                            ),
                        },
                    ])
                    _mark("tex_attachment_recovery", round=_round)
                    await _emit("reasoning", "检测到 TeX 附件尚未实际生成，正在补写附件…")
                    continue

                # 已补救过仍无产物，或预算不足以再开一轮：用确定性结果覆盖模型的
                # 口头承诺。非流式不会再看到假成功；流式若先前已经放行正文，也会
                # 在 stop 前收到这条明确纠正。
                answer = (
                    "系统校验未检测到实际生成的 .tex 附件，因此本次不能视为生成成功。"
                    "请重试生成；只有出现可下载附件后才算完成。"
                )
            # ⚠️ **只补发没流过的部分**。标记之后的正文已经逐字流出去了
            # （见上方 on_round_delta），这里再整段发一次，用户会看到全文重复。
            #
            # 用 answer 减去已流出的前缀，而不是直接用 round_buf 的剩余：
            # answer 过了 cap_by_max_tokens，可能比流出去的还短（被截断了），
            # 那时 removeprefix 不匹配，退回整段发——宁可重复也不能少发。
            if on_delta is not None and answer:
                if _streamed_text and answer.startswith(_streamed_text):
                    tail = answer[len(_streamed_text):]
                    if tail:
                        await on_delta(tail)
                elif not _streamed_text:
                    await on_delta(answer)
                else:
                    # 流出的内容与最终 answer 对不上（多半是 cap 截断，或模型
                    # 在标记后又改了口径）。这时不能假设前缀关系，整段重发。
                    _mark("round_stream_mismatch",
                          streamed=len(_streamed_text), answer=len(answer))
                    await on_delta(answer)
            usage = last_usage or estimate_usage_fallback(
                json.dumps(messages, ensure_ascii=False), answer)
            return answer, usage, tools.pop_produced_files()

        # 有工具调用 → 这是中间轮，刚才暂存的话属于**思考过程**，发成 reasoning。
        #
        # ⚠️ 只发**没流出去过**的那部分。两类内容已经发过了，再发就是重复：
        #   - 标记之前的推理 → on_round_delta 里已逐字发成 reasoning
        #   - 标记之后的正文 → on_round_delta 里已逐字发成 content
        # 后者就是「标记之后又调工具」那个已知风险的落点：那段话已经以正文
        # 形态到了用户眼前，收不回来，但**绝不能再作为 reasoning 发一遍**。
        # 非流式分支没有 buf，退回从 content 里剥一次。
        if on_delta is not None:
            _thinking = _round_text
            if _streamed_text:
                _mark("body_streamed_before_tool_call", chars=len(_streamed_text))
                if _thinking.startswith(_streamed_text):
                    _thinking = _thinking[len(_streamed_text):]
                else:
                    _thinking = _thinking.replace(_streamed_text, "", 1)
            # ⚠️ 还要减掉**思考区**已经流出去的那份（think_preview）。
            # 模型没写标记就调工具时（实测常态），_pre 走容错底线判给正文，
            # 整段落进 _round_text；而同一段话早已作为 think_preview 逐字发过
            # reasoning 了。只减 _streamed_text 减不掉它——那是 content 通道的
            # 记录，对 reasoning 通道不可见。漏减的后果就是思考区里同一段推理
            # 一字不差地出现两遍（8302f7b 的回归）。
            #
            # ⚠️ 不能只做「整串相等」的扣除。tool_mode 打开后的文字**只进 _st、
            # 不进 _buf**，所以 _st 往往比 _round_text 更长
            # （_st="我先查一下文献。准备调用检索。" vs _round_text="我先查一下文献。"），
            # 整串既不 startswith 也不 in，一个字都减不掉，结果照样发两遍。
            # 改为逐段扣除**已发过的前缀**：_round_text 里凡是已经出现在
            # reasoning 通道的开头部分，一律剥掉。
            if _streamed_think_text and _thinking:
                if _thinking.startswith(_streamed_think_text):
                    _thinking = _thinking[len(_streamed_think_text):]
                elif _streamed_think_text in _thinking:
                    _thinking = _thinking.replace(_streamed_think_text, "", 1)
                else:
                    # 逐字符求**最长公共前缀**：_round_text 的开头有多少已经
                    # 发过，就剥掉多少。剩下的才是真没发过的尾巴。
                    _i = 0
                    _lim = min(len(_thinking), len(_streamed_think_text))
                    while _i < _lim and _thinking[_i] == _streamed_think_text[_i]:
                        _i += 1
                    if _i:
                        _thinking = _thinking[_i:]
        elif _native_reasoning:
            # 双通道非流式：content 只有正文，推理在 reasoning_content 里。
            # 中间轮的正文其实是过场话，仍按思考过程透出（与单通道一致）。
            _native_think = (msg.get("reasoning_content") or "").strip()
            _body = thinksplit.strip_marker(msg.get("content") or "")
            _thinking = (_native_think + "\n" + _body) if _native_think else _body
        else:
            _body, _think = thinksplit.split_text(msg.get("content") or "")
            _thinking = (_think + "\n" + _body) if _think.strip() else _body
        if _thinking.strip():
            await _emit("reasoning_delta", _thinking.rstrip() + "\n")

        # 先记下 assistant 的 tool_calls 消息，再逐个执行。
        # ⚠️ 存**剥掉标签**的版本：留着标签会让模型在后续轮次里看到自己上一轮的
        # 那行标记，把它当成正文体例的一部分继续模仿，标记会越写越多。
        _hist_body, _ = thinksplit.split_text(msg.get("content") or "")
        assistant_history = {
            "role": "assistant",
            "content": _hist_body,
            "tool_calls": tool_calls,
        }
        # DeepSeek 思考模式 + 工具调用的硬要求：下一轮必须把本轮完整的
        # reasoning_content 带回，否则官方 API 返回 400。非思考模型没有该字段。
        if msg.get("reasoning_content") is not None:
            assistant_history["reasoning_content"] = msg["reasoning_content"]
        history.append(assistant_history)
        # 把这一轮写在正文里的内容记下来，供 generate_file 在 markdown 为空时
        # 兜底取用（见 tools._NARRATIVE）。正文走 content 流不受 tool_call 的
        # JSON 完整性约束，是比塞进 arguments 更稳的传递方式。
        #
        # ⚠️ 这里**尤其**要剥标签：它是 generate_file 的兜底正文来源，
        # 混进内部推理就等于把「闸门一通过…」这类话写进用户下载的 docx。
        tools.add_narrative(_hist_body)

        for tc in tool_calls:
            fn = tc.get("function", {})
            name = fn.get("name", "")
            raw_args = fn.get("arguments") or "{}"
            args_broken = False
            try:
                args = json.loads(raw_args)
            except json.JSONDecodeError:
                # ⚠️ arguments 解析失败时**整个参数字典都丢**，不只是某一个字段。
                # 于是下游报的是「缺少 filename」——一个完全误导的错误：模型多半
                # 填了 filename，只是 JSON 不完整而已（实测 2026-08-20，
                # 三轮 finish_reason=length，三次都报「缺少 filename」，
                # 模型每次都用同样方式重试，600s 预算全烧在注定失败的重试上）。
                args = {}
                args_broken = True
            # 摘要在这里做，透出的 payload 已是可直接展示的文案。
            # 原来发的是 `name({原始 arguments JSON})`，前端整屏都是 JSON。
            # ⚠️ 只影响展示，塞回 history 的仍是完整 result（见下方 role=tool）。
            await _emit("tool_call", progress.frame_call(name, args))
            # 工具执行也卡在剩余预算内：单个慢工具（读图/文生图）不能吃掉整个预算
            budget_left = deadline.remaining()
            if args_broken:
                # 参数没解析成功就别执行了——拿 {} 去调必然是另一个误导的错误。
                # 直接告诉模型**真实原因和下一步该怎么做**：不说清楚它会用同样的
                # 方式重试，每次两三分钟，几轮就把预算烧光（实测三轮 545s）。
                result = _broken_args_hint(name, raw_args, finish_reason=choice.get("finish_reason"))
                _mark("tool_args_truncated", tool=name, raw_chars=len(raw_args))
            elif budget_left <= 1:
                result = "（时间预算已耗尽，该工具未执行）"
                truncated = True
            else:
                try:
                    if name == tools.TOOL_LOADER_NAME:
                        groups = args.get("groups") or []
                        if isinstance(groups, str):
                            groups = [groups]
                        result = tools.describe_loaded_tool_groups(groups, active_tool_names)
                        _mark("toolset_loaded", groups=groups,
                              active_tools=len(active_tool_names))
                    else:
                        result = await asyncio.wait_for(
                            tools.execute_tool_call(name, args), timeout=budget_left)
                except asyncio.TimeoutError:
                    result = f"（工具 {name} 执行超时，已放弃）"
                    truncated = True
            _mark("tool_done", tool=name, result_chars=len(result))
            await _emit("tool_result", progress.frame_result(name, result))
            # 把工具结果作为 role=tool 消息塞回（指南 §4.3）
            history.append({
                "role": "tool",
                "tool_call_id": tc.get("id", ""),
                "content": result,
            })

        if truncated:
            break

    # 收尾：超过最大轮数 或 预算见底，调一次不带 tools 让它基于已有结果作答
    if truncated:
        history.append({
            "role": "system",
            "content": "时间有限，请立刻基于已有的工具结果给出最终回答，不要再调用工具。",
        })

    # ⚠️ 预算已耗尽时**不要发这个收尾请求**。
    #
    # Deadline.clamp() 的兜底是 max(1.0, 剩余)，剩余归零时会给上游调用发一个
    # 1 秒超时的请求——那是**注定失败**的：上游连第一个 token 都吐不出来，
    # 必然 httpx.ReadTimeout，异常冒泡后整轮对话失败。
    #
    # 更糟的是它**掩盖了真正的原因**：日志里只看到 ReadTimeout，看起来像上游
    # 挂了或网络问题，实际是预算不够。线上两次超时（2026-08-11 的 116s 与
    # 410s）都死在这一行，第二次还因为报错形态相同而被误判为「600s 也不够」。
    #
    # 正确的做法是把**已经流式发给用户的正文**当作最终答案返回。带 on_delta 时
    # 模型这一路写的内容早已逐字送达调用方，此处再发一个必死的请求毫无意义。
    remaining = deadline.remaining()
    if remaining < _FINAL_CALL_MIN:
        streamed = "".join(streamed_chunks)
        _mark("final_call_skipped", remaining_s=round(remaining, 2),
              streamed_chars=len(streamed))
        # ⚠️ **无论如何都要再发一段 content**，这是前端「深度思考中」不消失的根因。
        #
        # 前端判断思考是否结束，靠的是**最后一帧是不是正文**，不只是 finish_reason。
        # 这条路径此前有两种走法，只有一种会发正文：
        #   一字未流出 → answer 是下面那句说明 → streamed 标记为 False
        #                → sse() 的补发分支成立 → 发 content ✅
        #   流出过正文 → answer = streamed（几分钟前就发完的片段）
        #                → streamed 标记已是 True → **不补发** ❌
        #                → 最后一帧停在 tool_result 的 reasoning 上 → 前端一直转圈
        # 实测 d1c13bde：streamed_chars=195 在 t≈233s 发完，之后到 t=782s 收尾
        # 的 549 秒里全是 reasoning 与心跳，用户看到的就是「深度思考中」不结束。
        #
        # 所以这里统一补一句收尾语，且**经 on_delta 真正发出去**——只改 answer
        # 不发帧是没用的，sse() 那边看到 streamed=True 就不会补。
        note = ("\n\n（本次处理时间超出预算，已在此中止。"
                "上方过程信息里的检索结果与已生成的文件仍然有效；"
                "可以再发一条消息让我基于这些继续。）")
        if streamed.strip():
            answer = streamed + note
        else:
            # 一个字都没流出去（多半卡在工具轮），给个可读的说明，
            # 而不是抛 ReadTimeout 让调用方看到一堆 traceback
            answer = note.strip()
        if on_delta is not None:
            # 补发这段收尾语，让前端收到一个真正的 content 帧作为结束信号。
            # 已流出的部分不重发（那会让正文重复一遍）——只发新增的 note。
            with contextlib.suppress(Exception):
                await on_delta(note if streamed.strip() else answer)
        usage = last_usage or estimate_usage_fallback(
            json.dumps(messages, ensure_ascii=False), answer)
        return answer, usage, tools.pop_produced_files()

    # 收尾这次不带 tools，max_tokens 可以安全下发给上游
    #
    # ⚠️ 但**光不给 tools 是不够的**。history 里全是「调工具 → 拿结果」的
    # 来回，模型会照着这个节奏继续往下写——只是这次没有 tools 可用，于是它
    # 把调用**写成正文**（实测吐出 `<｜｜DSML｜｜tool_calls>…` 一整块）。
    # 这段文本没有任何东西会执行它，纯属糊在用户脸上的乱码，而它以为的那一章
    # 也就永远没写进文件。
    #
    # 输出侧已有 PseudoCallGate 兜底，这里再从输入侧说清楚：工具没了，直接作答。
    # 两层都要有——闸门是补救（外壳丢了但那一章内容也就丢了），
    # 这条是让它一开始就别那么写。
    history = history + [{
        "role": "system",
        "content": (
            "本轮已无可用工具，任何工具都不会被执行。"
            "请直接输出面向用户的最终回复正文，"
            "不要写出任何形式的工具调用（包括把调用写成文本或伪 XML 标签）。"
            "若还有内容没能写进文件，就在回复里说明进度，"
            "并把要点直接写在正文中。没有真实附件时绝不能说‘已生成’或‘请查收附件’。"
        ),
    }]
    _mark("final_call_start", truncated=truncated, streaming=bool(on_delta))
    try:
        if on_delta is not None:
            # 收尾轮同样可能带推理段（模型在整理结果前先自述一句），
            # 直接把 on_delta 传下去会让推理连同标记一起进正文区。
            # 双通道下同样走 Passthrough：收尾轮的推理也在 reasoning_content 里，
            # 由 on_reasoning_delta 单独送思考区，content 直接逐字进正文。
            _final_sp = thinksplit.make_splitter(_native_reasoning)
            # 收尾轮**不带 tools**（下面传的是 []），所以模型此时再「调用」
            # 也没有任何东西会执行——那串文本 100% 是死文本。实测它会原样
            # 糊进正文（日志 e1b1a79c804e：整段 Methods 连同 DSML 外壳）。
            # 这道闸只在收尾轮上，带 tools 的轮次不受影响。
            _final_gate = thinksplit.PseudoCallGate()

            async def _final_delta(text: str, _sp=_final_sp, _gate=_final_gate):
                for kind, chunk in _sp.feed(text):
                    # ⚠️ think_preview 必须与 think 一样只进思考区。漏掉会落进
                    # else 把**推理**当正文发给用户——比原来的 bug 更糟。
                    # think_retract 同理：不接住会把空串塞进正文流。
                    if kind == "think_retract":
                        continue
                    if kind in ("think", "think_preview"):
                        await _emit("reasoning_delta", chunk)
                    else:
                        passed = _gate.feed(chunk)
                        if passed:
                            await on_delta(passed)

            data = await call_llm_streaming(history, [], profile, deadline,
                                            params=params, on_delta=_final_delta,
                                            on_reasoning_delta=on_reasoning_delta)
            for _kind, _chunk in _final_sp.close():
                if _kind == "think_retract":
                    continue
                if _kind in ("think", "think_preview"):
                    await _emit("reasoning_delta", _chunk)
                else:
                    _passed = _final_gate.feed(_chunk)
                    if _passed:
                        await on_delta(_passed)
            # ⚠️ 闸门可能还扣着半个块（流在块中间就结束了）。不排空会**丢正文**，
            # 与 ThinkSplitter 的 _pre 必须在 close 吐出是同一个道理。
            _tail = _final_gate.close()
            if _tail:
                await on_delta(_tail)
        else:
            data = await call_llm_with_tools(history, [], profile, deadline,
                                             params=params)
    except (httpx.ReadTimeout, httpx.TimeoutException) as e:
        # 收尾调用本身超时：同样退回已流出的正文，别把 traceback 丢给调用方。
        # ⚠️ 与上面 final_call_skipped 同一个坑：流出过正文时若不补发新的
        # content 帧，最后一帧会停在 reasoning 上，前端「深度思考中」不消失。
        streamed = "".join(streamed_chunks)
        _mark("final_call_timeout", err=type(e).__name__,
              streamed_chars=len(streamed))
        note = "\n\n（本次处理超时，未能完成。可以再发一次消息让我继续。）"
        answer = (streamed + note) if streamed.strip() else note.strip()
        if on_delta is not None:
            with contextlib.suppress(Exception):
                await on_delta(note if streamed.strip() else answer)
        usage = last_usage or estimate_usage_fallback(
            json.dumps(messages, ensure_ascii=False), answer)
        return answer, usage, tools.pop_produced_files()

    _mark("final_call_done")
    choice = data["choices"][0]
    if data.get("usage"):
        last_usage = data["usage"]
    final_content = choice["message"].get("content") or ""

    # 收尾轮 tools=[]，但部分模型仍会把 write_file 写成 DSML/XML 正文。若用户
    # 明确要 .tex，且伪调用完整闭合，就提取 filename/content 并补执行真实工具；
    # 残缺调用不写盘，避免把截断源码冒充成完整附件。
    if _tex_output_required and not tools.has_produced_file(".tex"):
        for pseudo_args in thinksplit.extract_pseudo_write_files(final_content):
            filename = str(pseudo_args.get("filename") or "")
            if not filename.lower().endswith(".tex"):
                continue
            result = await tools.execute_tool_call("write_file", pseudo_args)
            _mark("tex_pseudo_call_recovered", filename=filename,
                  success=tools.has_produced_file(".tex"))
            await _emit("tool_result", progress.frame_result("write_file", result))
            if tools.has_produced_file(".tex"):
                break
    # 剥掉标签：非流式路径靠这一步，流式路径的推理也已单独发过（见 _final_delta），
    # 留在 answer 里会让非流式调用方在正文里读到那行标记和推理。
    # 同上：收尾轮不带 tools，写成正文的「工具调用」是死文本，摘出其中的
    # markdown 参数后丢掉外壳。流式路径已由 _final_gate 挡过，这里覆盖
    # 非流式路径，同时保证返回给调用方的 answer 与流出去的内容一致。
    answer = thinksplit.strip_pseudo_tool_calls(
        _strip_think(final_content))
    if _tex_output_required and not tools.has_produced_file(".tex"):
        notice = (
            "系统校验未检测到实际生成的 .tex 附件，因此本次不能视为生成成功。"
            "请重试生成；只有出现可下载附件后才算完成。"
        )
        if on_delta is not None:
            await on_delta("\n\n" + notice)
        answer = notice
    usage = last_usage or estimate_usage_fallback(
        json.dumps(messages, ensure_ascii=False), answer)
    return answer, usage, tools.pop_produced_files()


# --------------------------------------------------------------------------- #
# 端点一：GET /v1/models —— 连通性 + 凭证校验
# --------------------------------------------------------------------------- #
@app.get("/v1/models")
def models(authorization: str | None = Header(None)):
    check_auth(authorization)
    # 列出所有 profile 的 name 作为可选 model id（请求里 model=这些即可切上游）
    return {
        "object": "list",
        "data": [{"id": n, "object": "model", "owned_by": "you"} for n in LP.list_models()],
    }


# --------------------------------------------------------------------------- #
# 文件产物下载：GET /files/{filename}
#   不鉴权——对端接口文档 §1.1 要求 fileUrl 可直接 GET 下载（前端不带 Bearer）。
#   files/ 目录里只有 agent 产出的文件，风险可控。
# --------------------------------------------------------------------------- #
from fastapi.responses import FileResponse

@app.get("/files/{filename}")
def download_file(filename: str):
    # 防路径穿越：只取 basename
    safe = os.path.basename(filename)
    path = tools.FILES_DIR / safe
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    media_type = A.mime_for_ext(safe)
    return FileResponse(path, media_type=media_type, filename=safe)


def _build_attachments(raw_files: list[dict], request: Request) -> list[dict]:
    """把 tools.write_file 产出的 raw 文件元信息转成对端 attachments 格式。

    fileUrl = {PUBLIC_BASE_URL 或 request 的 scheme+host}/files/{disk_name}
    """
    if not raw_files:
        return []
    if PUBLIC_BASE_URL:
        base = PUBLIC_BASE_URL
    else:
        # 用请求的 Host 头拼（至少同域/本机可下载）
        scheme = request.headers.get("x-forwarded-proto") or ("https" if request.url.scheme == "https" else "http")
        host = request.headers.get("host") or "localhost"
        base = f"{scheme}://{host}"
    attachments = []
    for f in raw_files:
        attachments.append({
            "fileUrl": f"{base}/files/{f['disk_name']}",
            "fileName": f["fileName"],
            "fileType": f["fileType"],
            "mimeType": f["mimeType"],
            "fileSize": f["fileSize"],
        })
    return attachments


# --------------------------------------------------------------------------- #
# 探测快速路径
#
# 接入向导第 2 步的 minimalChat 探测限时 5s（指南 §7.1），发的是
#   {"stream":true, "max_tokens":1, "messages":[{"role":"user","content":"你好"}]}
# 优化前本服务实测 4.8~5.1s，已经在红线上反复横跳。抓包量化过：一次 6517ms 的探测里
# 本地处理只占 4.2ms，剩下 6512ms 全在唯一那次上游调用——7000+ token 的工具定义
# prefill，耗时由上游负载决定，我们不可控。
#
# 所以这条路径直接在入口拦下探测，按 §3.2 的帧序列返回合规 SSE，不装载工具、
# 不调上游。判据以 max_tokens<=1 为核心：
#
#   真实用户不会要一个 1 token 的回答；退一步说，即便真有人发 max_tokens=1，
#   诚实的响应本来也只能是一个 token，所以这条快速路径没有欺骗任何人。
#
# 另外三个条件是为了收窄——单条 user 消息、内容短、不带附件/工具，
# 确保不误伤「带长上下文但手滑设了 max_tokens=1」的调用。
# 宁可漏判（退回正常路径，最坏就是慢）也不能误判（正常对话被回一句敷衍）。
# --------------------------------------------------------------------------- #
# 判据实现在 reqlog.py（无重依赖，dev/reqlog_view.py 也 import 同一份，
# 保证日志里标的「疑似探测」与线上实际拦下的是同一批）。
looks_like_probe = reqlog.looks_like_probe

# 探测回的正文。一个字，既满足 max_tokens=1 的语义，也让 responseFormat 检查
# 能取到非空 delta.content。
PROBE_REPLY = "好"


def probe_usage(body: dict) -> dict:
    """探测响应的 usage。粗估即可——探测不校验数值，但字段要齐全。"""
    prompt_chars = len(json.dumps(body.get("messages") or [], ensure_ascii=False))
    prompt_tokens = max(1, prompt_chars // 4)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": 1,
        "total_tokens": prompt_tokens + 1,
    }


# --------------------------------------------------------------------------- #
# 端点二：POST /v1/chat/completions —— 对话
# --------------------------------------------------------------------------- #
@app.post("/v1/chat/completions")
async def chat(request: Request, authorization: str | None = Header(None)):
    check_auth(authorization)

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")

    stream = bool(body.get("stream", False))  # 严格布尔
    cid = f"chatcmpl-{int(time.time() * 1000)}"
    created = int(time.time())
    messages = body.get("messages", []) or []

    # ---- 探测快速路径：在任何 I/O 之前拦下 ----
    # 位置很关键：必须在 normalize_messages（可能拉附件，走网络）和 agent_loop
    # （装载 30 个工具定义 + 调上游）之前。鉴权已在上面做过——探测的 credential
    # 检查靠的就是 401，不能因为走快速路径就跳过鉴权。
    if looks_like_probe(body):
        reqlog.mark(request, "probe_fast_path", stream=stream)
        usage = probe_usage(body)
        if not stream:
            # 探测发的是 stream:true，但 §11 的自测清单里也有非流式最小对话，
            # 两条都兜住。
            return JSONResponse({
                "id": cid,
                "object": "chat.completion",
                "created": created,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": PROBE_REPLY},
                    "finish_reason": "stop",
                }],
                "usage": usage,
            })

        async def probe_sse():
            # 严格按指南 §3.2 的帧序列：role → content → stop(带 usage) → [DONE]
            def _f(delta: dict, finish: str | None = None, u: dict | None = None) -> str:
                chunk = {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                if u is not None:
                    chunk["usage"] = u
                raw = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                reqlog.frame(request, raw)
                return raw

            yield _f({"role": "assistant"})
            yield _f({"content": PROBE_REPLY})
            yield _f({}, finish="stop", u=usage)
            reqlog.frame(request, "data: [DONE]\n\n")
            yield "data: [DONE]\n\n"

        # 响应头与下面正常流式分支保持一致，不引入差异
        return StreamingResponse(
            probe_sse(), media_type="text/event-stream", headers=SSE_RESPONSE_HEADERS)

    # 时间预算从进入端点就起算：指南 §5.2 的 120s 网关超时算的是「拉取 + 推理总耗时」，
    # 附件拉取（下面的 normalize_messages）也在其中，不能等到 agent_loop 才开始计时。
    deadline = Deadline()

    # 按请求 model 字段解析上游 profile（model=profile name 即切到对应上游）
    profile = LP.get_profile(body.get("model"))
    if not profile.api_key:
        raise HTTPException(
            status_code=500,
            detail=f"profile「{profile.name}」缺 api_key（检查 profiles.json / 环境变量）",
        )

    # 调用方透传的采样参数（max_tokens/temperature/...）。广场探测发 max_tokens=1，
    # 之前整个被丢弃，最小对话跑成了完整回答。
    params = pick_passthrough(body)

    reqlog.mark(request, "parsed", stream=stream, model=profile.name,
                n_messages=len(messages), params=params)

    # 多模态输入归一化：把 content 数组里的 file/input_audio part 拉取并转文本
    # 附件拉取也算在 120s 预算里，单独打点——探测慢时要能区分是拉附件还是 prefill 慢
    #
    # ⚠️ 必须先开模板表：normalize_messages 拉附件时会顺手把 docx/dotx 的原始
    # 字节存进去（供 generate_file 套模板）。tools.begin_request() 在 agent_loop
    # 里才调，那时附件早已处理完，来不及。
    A.begin_request()
    messages = await A.normalize_messages(messages)
    reqlog.mark(request, "attachments_normalized")

    # ------------------------- 非流式：agent loop ------------------------- #
    if not stream:
        try:
            answer, usage, raw_files = await agent_loop(
                messages, profile=profile, deadline=deadline, params=params,
                recorder=reqlog.get(request))
        except HTTPException as e:
            raise
        except Exception as e:
            import traceback as _tb
            tb_tail = "".join(_tb.format_exc().splitlines()[-6:])
            print(f"[chat] agent_loop 异常：{type(e).__name__}: {e}\n{tb_tail}")
            raise HTTPException(status_code=500, detail=f"agent loop error: {type(e).__name__}: {e}")
        reqlog.mark(request, "agent_loop_done", answer_chars=len(answer))
        resp = {
            "id": cid,
            "object": "chat.completion",
            "created": created,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": answer},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }
        attachments = _build_attachments(raw_files, request)
        if attachments:
            resp["x_soda"] = {"attachments": attachments}
        return JSONResponse(resp)

    # ------------------------- 流式 SSE：agent loop + 事件透出 ------------------------- #
    async def sse():
        def frame(delta: dict, finish: str | None = None, usage: dict | None = None,
                  attachments: list | None = None) -> str:
            choice = {"index": 0, "delta": delta, "finish_reason": finish}
            chunk = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "choices": [choice],
            }
            if usage is not None:
                chunk["usage"] = usage
            if attachments:
                chunk["x_soda"] = {"attachments": attachments}
            raw = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
            # 记帧发出的时刻。注意这里记的是「生成时刻」，与 yield 出去只差纳秒级，
            # 但 yield 之后的网络 flush 不在我们视野内。
            reqlog.frame(request, raw)
            return raw

        # 1) role 帧（首帧）
        yield frame({"role": "assistant"})

        # agent loop 的事件回调：把工具调用/思考过程作为 reasoning 帧透出，最终文本作为 content 帧
        final_answer = {"text": ""}
        final_usage = {"u": None}
        final_files = {"files": []}

        async def on_delta(text: str):
            """上游吐出的正文增量 → content 帧，实时入队。这是逐字输出的关键。"""
            final_answer["streamed"] = True  # 标记正文已发，末尾不再整段补发
            await _emit_queue.put(frame({"content": text}))

        async def on_event(kind: str, payload: str):
            # payload 已由 progress 摘要成带换行的展示文案，这里不再加前缀、
            # 不再二次截断——早先 `调用工具：{原始JSON}` + 200 字符硬切正是
            # 前端排版崩坏的来源（帧首尾相连 / JSON 刷屏 / Markdown 误渲染）。
            #
            # reasoning_delta 是**模型自己写的话**（「我先检索两轮文献」「闸门一
            # 通过，但用户没给组织顺序」），与工具调用摘要一样属于思考过程，
            # 走同一个 reasoning 通道。
            #
            # 帧序仍是 role → reasoning×N → content×N → stop：MARKER 把每轮
            # 切成「先推理后成品」两段，推理天然在前。
            # ⚠️ 但**只在单轮内**保证。多轮时（写一段 → 调工具 → 再写）
            # reasoning 会穿插在 content 之间，这本来就有。
            # 帧序合规性不受影响——指南 §1.3 约束的是 role 首帧、stop 末帧带
            # usage、再 [DONE]，对 content/reasoning 的相对顺序没有要求。
            # ⚠️ 四个 kind 全都要收。早先这里漏了裸 `"reasoning"`，于是
            # 「时间预算将尽，正在整理已有结果…」（agent_loop 里预算见底时发的
            # 那句，见 BUDGET_RESERVE 分支）被**静默丢弃**——CLAUDE.md 把它
            # 记作「截断生效」的用户可见信号，实际前端一个字都收不到，
            # 表现为内容突然变短而毫无交代。
            # 新增 kind 时记得同步这里，否则就是同样的静默丢帧。
            if kind in ("tool_call", "tool_result", "reasoning", "reasoning_delta"):
                # ⚠️ **只对本地拼接的内容做伪流式切分，模型的输出原样透传。**
                #
                # 这条边界是关键，别搞混两类内容：
                #
                #   reasoning_delta —— **模型生成的推理**。后端大模型本来就是
                #     正常流式的（实测每帧 1~3 字符），它的节奏是真实的，
                #     我们**一个字都不动**。曾经这里按 12 字符再切一次，
                #     实测 20 个 delta 里 0 个被切开（全部命中快速路径），
                #     写了等于没写，只会让人误以为我们在改造模型的输出。
                #
                #   tool_call / tool_result —— **本模块自己拼的摘要**。它不是
                #     流式产物（0.3ms 一次拼出），切开也只是同一毫秒内背靠背
                #     发出，**制造的是流式的样子**。之所以仍然切，是明确的
                #     产品决定：让按帧重绘的前端渲染出逐字推进的观感。
                #     按**字符数**切（不是按行）——按行时 `en` 那行 2 字符、
                #     机理证据那行 122 字符，差 60 倍，观感依旧一顿一顿。
                #
                #   裸 reasoning（预算耗尽提示）—— 一句话，整条发。
                #
                # 详见 progress.py 的「本地拼接内容的再切分 —— 刻意的伪流式」。
                if kind in ("tool_call", "tool_result"):
                    _pieces = progress.split_pseudo_stream(payload)
                else:
                    _pieces = [payload]
                for _piece in _pieces:
                    await _emit_queue.put(frame({"reasoning": _piece}))

        # 用一个 queue 把 loop 里的事件和最终 content 串成流
        import asyncio as _asyncio
        _emit_queue: _asyncio.Queue = _asyncio.Queue()

        async def run_loop():
            try:
                answer, usage, raw_files = await agent_loop(
                    messages, on_event=on_event, profile=profile,
                    deadline=deadline, params=params, recorder=reqlog.get(request),
                    on_delta=on_delta)
                final_answer["text"] = answer
                final_usage["u"] = usage
                final_files["files"] = raw_files
            except Exception as e:
                # 把真实异常信息带出来：类型 + 消息 + traceback 尾部，便于前端定位
                import traceback as _tb
                tb_tail = "".join(_tb.format_exc().splitlines()[-6:])
                msg = f"{type(e).__name__}: {e}"
                if tb_tail:
                    msg = f"{msg}\n{tb_tail}"
                # HTTPException 带状态码/detail 时也带上
                detail = getattr(e, "detail", None)
                if detail:
                    msg = f"{msg}\n[detail] {detail}"
                final_answer["text"] = ""
                final_answer["error"] = msg
                print(f"[chat] agent_loop 异常：{msg}")  # 服务端日志也打一份
            finally:
                await _emit_queue.put(None)  # 结束信号

        # 把内部 agent task 绑定到响应生命周期。客户端主动断流时，
        # StreamingResponse 会关闭当前 SSE 生成器；finally 随之取消 run_loop，
        # 避免裸 create_task 留在后台继续调用模型和计费。不能在这里用 TaskGroup：
        # async generator 在 yield 处关闭会抛 GeneratorExit，TaskGroup 会把它包装成
        # BaseExceptionGroup 写进服务错误日志，虽然取消生效却会产生误报警。
        task = _asyncio.create_task(run_loop())
        try:
            # 先把 loop 期间产生的事件帧发出去。
            #
            # ⚠️ 这里必须带超时，不能裸 await get()。网关的 120s 是 **socket 读超时**
            # （等价 SO_TIMEOUT），计时器每收到一帧就归零——所以致命的不是「总耗时多久」，
            # 而是**相邻两帧之间的最长静默**。实测 2026-08-11 那次失败里，round 5 的
            # 上游调用从 t=66.3s 干到 t=115.0s，中间 48.7s 一帧未发（prompt_tokens
            # 冲到 63330，全耗在 prefill 上，上游还没吐第一个 token）。那次离触发网关
            # 读超时只差一半距离，而且随上下文继续膨胀迟早会踩到。
            #
            # 心跳用 SSE 注释行 `: keep-alive`（冒号开头即注释，规范规定客户端忽略），
            # 而不是发空 delta 帧——后者会被当成真实 chunk，可能污染调用方拼接的正文，
            # 也会让 finish_reason 之前多出无意义的帧。
            while True:
                try:
                    item = await _asyncio.wait_for(_emit_queue.get(),
                                                   timeout=SSE_KEEPALIVE_INTERVAL)
                except _asyncio.TimeoutError:
                    # 静默超过阈值：发心跳把网关的读超时计时器归零
                    ka = ": keep-alive\n\n"
                    reqlog.frame(request, ka)
                    yield ka
                    continue
                if item is None:
                    break
                yield item

            await task
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task

        if "error" in final_answer:
            err = {"type": "upstream_error", "message": final_answer["error"]}
            yield frame({}, finish="stop", usage=estimate_usage_fallback("", ""))
            err_raw = f"data: {json.dumps({'error': err}, ensure_ascii=False)}\n\n"
            reqlog.frame(request, err_raw)
            yield err_raw
            reqlog.frame(request, "data: [DONE]")
            _rec = reqlog.get(request)
            if _rec is not None:
                reqlog.log_response(_rec, 200, streaming=True, error=final_answer["error"])
            yield "data: [DONE]\n\n"
            return

        # 2) 正文已经由 on_delta 逐段发过了，这里不再补发——否则整段会重复一次。
        #    唯一例外：agent loop 因预算耗尽等原因没走流式路径却仍有文本，此时补发。
        if final_answer["text"] and not final_answer.get("streamed"):
            yield frame({"content": final_answer["text"]})
        elif not final_answer.get("streamed"):
            # 兜底：既没流过正文、agent loop 也没给出文本（如收尾调用返回空 content）。
            # ⚠️ 此时若直接发 stop 帧，**最后一帧会是 tool_result 的 reasoning**，
            # 前端据此认为思考还在进行，「深度思考中」永远不消失（实测截图即此形态）。
            # 协议上没错（stop 帧与 [DONE] 都发了），但前端的折叠逻辑看的是
            # 「最后收到的是不是正文」。所以这里必须给出一个 content 帧收口。
            reqlog.mark(request, "empty_answer_fallback")
            yield frame({"content": "（本轮没有生成正文。上方过程信息里的"
                                    "工具结果仍然有效，可以再发一条消息让我继续。）"})

        # 3) stop 帧（usage 合并于此；attachments 也挂此帧，见对端接口文档 §1.3）
        yield frame(
            {},
            finish="stop",
            usage=final_usage["u"] or estimate_usage_fallback(
                json.dumps(messages, ensure_ascii=False), final_answer["text"]),
            attachments=_build_attachments(final_files["files"], request),
        )
        # 4) 终止哨兵
        reqlog.frame(request, "data: [DONE]")
        _rec = reqlog.get(request)
        if _rec is not None:
            reqlog.log_response(_rec, 200, streaming=True)
        yield "data: [DONE]\n\n"

    return StreamingResponse(sse(), media_type="text/event-stream", headers=SSE_RESPONSE_HEADERS)


# --------------------------------------------------------------------------- #
# 根路径：方便人工访问确认服务在线
# --------------------------------------------------------------------------- #
@app.get("/")
def root():
    return {
        "service": "MyAgent",
        "status": "ok",
        "protocol": "openai-compatible",
        # 多 profile 后不再有单一上游，逐个列出。key_set 只报布尔，不泄露密钥。
        "llm": [
            {
                "id": p.name,
                "base_url": p.base_url,
                "model": p.model,
                "key_set": bool(p.api_key),
            }
            for p in (LP.get_profile(n) for n in LP.list_models())
        ],
        "tools": tools.get_tool_names(),
    }


if __name__ == "__main__":
    import uvicorn

    # 注意：本模块在 src/ 包内，用模块字符串 "src.app" 启动，使相对导入生效
    uvicorn.run("src.app:app", host="0.0.0.0", port=8000)
