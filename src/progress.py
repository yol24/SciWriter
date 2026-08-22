"""思考过程（reasoning 帧）的文案摘要 —— 只管「怎么说给人看」，不改任何行为。

## 为什么单独一个模块

`app.py` 原来直接把原始 JSON 拼进 reasoning 帧：

    f"调用工具：{name}({json.dumps(args)})"      # arguments 原样
    f"工具返回：{result[:200]}"                   # 响应体前 200 字符

前端实测（2026-08-20 截图）暴露三个问题，全在「发出去的文本」这一层：

1. **帧不带换行**，前端把增量直接拼接，于是上一条的结尾和下一条的开头黏成
   一行——`Mitigating Intrinsic Interfacial Degradation in ...调用工具：` 就是
   这么来的，论文标题和下一次调用挤在一起。
2. **原始 JSON 透出**，`{"code":200,"success":true,"data":[{"abstract":"…`
   占满整屏，对用户零信息量。
3. **前端按 Markdown 渲染**，AMiner 返回里的 `1. ` `2. ` 被当成有序列表，
   把后续文本缩进裹进列表项。发的是纯文本，渲染的是 Markdown。

⚠️ 前端是清小搭平台的，**我们只能控制发出去的内容，控制不了它怎么渲染**。
所以策略只能是「发前端不会误解的文本」，不是调 CSS。

## 设计取舍

- 摘要**只用于展示**。塞回 history 的仍是完整 `result`（`app.py` 里那条
  `role=tool` 消息不走这里）——模型需要完整数据，用户不需要。
- 拿不准的一律**退回通用摘要**，绝不抛异常：这是纯展示路径，
  为了好看让整轮对话崩掉是不可接受的。`safe_*` 系列全程兜 Exception。
- 不追求覆盖所有工具。认识的工具给专门文案，不认识的给「工具名 + 长度」，
  仍比原始 JSON 强得多。
"""
from __future__ import annotations

import json
import re

# 展示用的长度上限。原来是 200 字符切原始 JSON，往往正好截在半个字段中间
# （截图里 `"abstract": "Conventional semi-transparent…stabilit` 就是），
# 既难看又没信息。摘要化之后不需要这么长。
_MAX_PREVIEW = 120
_MAX_QUERY = 60
# 一行里最多列几个缺失项。多了就撑成一大段，反而看不清。
#
# ⚠️ **抽到的槽位不设上限，全列出来**（原来是 6，后放宽到 12，现在取消）。
# 这一段是唯一能让用户看见「模型从我的话里理解到了什么」的地方——抽错了
# （把目标产物读成催化剂、把对照组读成主样品）只有在这里能一眼发现，
# 折叠掉任何一项都可能正好折掉抽错的那项。实测一次完整的 co2rr 抽取
# 有 13 项，取 6 时后半段（机理证据、稳定性、对照组）全看不见。
#
# 不怕撑长：逐项一行，长了是往下滚而不是糊成一坨；而且思考区可折叠。
# 真正的长度控制在**单值预算**上（见下），不在项数上。
#
# 缺失项仍取 5——缺 5 项以上时用户要做的是补信息，不是逐条核对。
_MAX_MISSING = 5

# 单个槽位值的显示上限。⚠️ **按语言分开**：早先统一 18，那是照中文定的
# （18 个汉字够说清一个催化剂体系），但英文 18 字符连两个词都放不下——
# 实测 `interface electronic structure modulation` 被切成
# `interface electro…`，四个值里三个截在半个词中间，看起来像坏了。
# 中西文按等宽折算：中文字形宽约为拉丁的两倍，N 汉字 ≈ 2N 拉丁字符。
#
# ⚠️ **18/34 太紧，已废弃。** 那是照「一个槽位放一个短名词」定的，但
# readiness 的槽位实际装的是整句描述（催化剂体系、性能三元组、机理证据
# 清单）。实测 2026-08-22 一次 co2rr 全文请求，13 项里**每一项都溢出**：
#
#     Ag 单原子锚定于 Cu2O 衍生多孔铜骨架（Ag1/OD-Cu）  →  …衍生…（截在括号前）
#     C2H4 FE 峰值 68.3% @ -1.05 V vs RHE              →  …（电位被切掉）
#     总电流密度 320 mA cm-2，C2H4 分电流密度 219 …     →  分电流密度的数值没了
#
# 性能数据被截在数字中间是最糟的一种——用户看不出模型抽的是 219 还是 21。
# 放宽后上面三项都能完整显示。上限仍然保留：它防的是模型把整段
# 用户输入塞进一个槽位（那种情况下截断是对的）。
#
# 一路放宽的轨迹：18/34 → 40/76 → 50/100 → 90/180（2026-08-22 定）。
# 90 汉字容得下机理证据清单这类最长的槽位（实测 A6 是 78 字符），
# 也就是说**常规输入下基本不再触发截断**，`…` 只在真正异常时出现。
# 配合逐行发帧（见下方「伪流式」），行长不再是观感瓶颈。
_MAX_SLOT_VAL_CJK = 90
_MAX_SLOT_VAL_LATIN = 180


def _slot_budget(s: str) -> int:
    """按值本身的语言给显示预算：CJK 占比高走窄的，否则走宽的。

    判据只用于**展示截断**，判错的后果仅是这一项长一点或短一点，
    与 docgen 的 lang 判定（会影响排版）完全无关，故不必精确。
    """
    if not s:
        return _MAX_SLOT_VAL_CJK
    cjk = sum(1 for ch in s if "一" <= ch <= "鿿")
    return _MAX_SLOT_VAL_CJK if cjk * 3 >= len(s) else _MAX_SLOT_VAL_LATIN

# 与 readiness._EMPTY_WORDS 同源：模型爱用这些占位写法表示「没填」，
# 展示时当成没抽到，否则会报出一堆「已抽取」其实全是空壳。
# ⚠️ 这里**不 import readiness**：progress 是纯展示层，只依赖标准库
# （理由同 reqlog——被 dev 脚本 import 时不该拉起别的模块）。
# 两处各留一份，同步靠这条注释。
_EMPTY_WORDS = {"", "未提供", "n/a", "na", "—", "-", "无", "待补充",
                "[待补充]", "未知", "none", "null"}


def _as_slots(raw) -> dict:
    """把 slots 归一成 dict。模型可能整体传成 JSON 字符串（readiness 也这么救）。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    return raw if isinstance(raw, dict) else {}


def _slot_value(v) -> str:
    """取槽位的展示值。值可能嵌一层 {"value": …}，也可能是 list。"""
    if isinstance(v, dict):
        v = v.get("value", "")
    if isinstance(v, list):
        return "、".join(str(x) for x in v)
    return str(v)


def _has_value(v) -> bool:
    """槽位是否真的填了东西。值可能嵌一层 {"value": …}。"""
    if isinstance(v, dict):
        v = v.get("value", "")
    if v is None or isinstance(v, (list, dict)):
        return bool(v)
    return str(v).strip().lower() not in _EMPTY_WORDS


# 控制字符（除 \t\n\r 外）在 SSE / 前端里可能显示成乱码方块或干扰解析。
# 工具返回是外部数据（MCP server、网页抓取），出现这些完全可能。
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clip(s: str, n: int) -> str:
    s = _CTRL.sub("", str(s))
    s = " ".join(s.split())  # 压掉换行与连续空格，避免撑破单行
    return s if len(s) <= n else s[: n - 1] + "…"


# 前端把 reasoning 当 Markdown 渲染，这些行首模式会变成列表/标题/引用。
# 只处理**行首**：句中的 `1.` `-` 是正常文字，动了反而破坏原意。
_MD_LINE_START = re.compile(r"^(\s*)([-*+>#]|\d+[.)])(\s)", re.MULTILINE)


def escape_markdown(text: str) -> str:
    """让文本在 Markdown 渲染的前端里保持纯文本外观。

    行首的 `1. ` `- ` `# ` 前插一个零宽字符（U+200B）。
    为什么用零宽而不是反斜杠转义：反斜杠在**不**解析 Markdown 的前端里会
    原样显示成 `\\1.`，反而更脏；零宽字符两种前端下都不可见。
    """
    return _MD_LINE_START.sub("\\1\u200b\\2\\3", text or "")


# --------------------------------------------------------------------------- #
# 工具调用 → 一句人话
# --------------------------------------------------------------------------- #
def _summarize_call(name: str, args: dict) -> str:
    """把一次工具调用说成一句人话。args 已是 dict。"""
    a = args or {}

    if name in ("search_paper_smart", "mcp__aminer__search_paper"):
        q = _clip(a.get("query") or a.get("title") or a.get("keyword") or "", _MAX_QUERY)
        bits = []
        if a.get("year_from"):
            bits.append(f"{a['year_from']}- 年")
        if a.get("size"):
            bits.append(f"取 {a['size']} 条")
        tail = f"（{' / '.join(bits)}）" if bits else ""
        return f"检索文献：{q}{tail}"

    if name.startswith("mcp__aminer__get_paper_detail"):
        return "读取文献详情"
    if name.startswith("mcp__aminer__"):
        return f"AMiner：{name.rsplit('__', 1)[-1]}"

    if name == "web_search":
        return f"联网搜索：{_clip(a.get('query') or a.get('q') or '', _MAX_QUERY)}"

    if name == "check_readiness":
        task = a.get("task_type") or "full"
        disc = a.get("discipline") or "general"
        # 报**抽到了什么**而不只是「N 项」。这里是唯一能让用户看见「模型从我
        # 的话里理解到了什么」的地方——抽错了（比如把目标产物读成催化剂）
        # 在这一步就能发现，等信息卡出来才发现要多绕一轮。
        slots = _as_slots(a.get("slots"))
        filled = [(k, _slot_value(v)) for k, v in slots.items() if _has_value(v)]
        head = f"检查信息齐备度（{disc} / {task}）"
        if not filled:
            return head + "：未抽到任何信息"
        # 列**值**而不是槽位 ID：`A1、A3a` 是内部编号，用户看不懂，也看不出
        # 抽对没抽对。列值才能一眼发现「把目标产物读成催化剂」这类抽取错误。
        # （槽位的中文名在 config 里，但 progress 是纯展示层、只依赖标准库，
        # 不去读判据表——理由同 reqlog。）
        # ⚠️ 按**显示后的文本**去重。不同槽位存同一个值是常态（A5 本文增量与
        # B4 结构主线往往就是同一句话），但展示成「…调控、…调控」看起来纯粹
        # 像渲染 bug。截断也会制造重复：两个不同的长值裁到 18 字符后可能撞成
        # 一样，所以必须在 _clip **之后**去重。
        _seen: set[str] = set()
        _vals: list[str] = []
        for _, v in filled:
            t = _clip(v, _slot_budget(str(v)))
            if t and t not in _seen:
                _seen.add(t)
                _vals.append(t)
        # ⚠️ 逐项一行，不用 `、` 连成一串。槽位值**自身就含顿号**
        # （`原位拉曼、原位 XAS、DFT 计算`），拿顿号当分隔符时用户根本分不清
        # 哪个顿号是分隔、哪个是值的一部分——13 项连起来是 300+ 字符一整行，
        # 正是「看着像被截断」的观感来源（其实一个字没少）。
        # 缩进对齐 `frame_call` 的 `▸ ` 前缀，与 _summarize_readiness 同一套排版。
        #
        # ⚠️ **不截项数，全列**（见 _MAX_MISSING 上方的注释）。所以这里没有
        # 「另 N 项未列出」的分支——列表就是全部，条数报的也是全部。
        shown = "".join(f"\n     · {t}" for t in _vals)
        # 计数报**去重后**的条数，否则「已抽取 3 项」与实际列出的行数对不上。
        return f"{head}：已抽取 {len(_vals)} 项{shown}"

    if name == "generate_file":
        fmt = a.get("format") or a.get("filename") or "文件"
        lang = a.get("lang")
        # 显示工具调用实际收到的原始 mode，而不是根据默认值推断。这样模型在
        # reasoning 里声称传了 append 时，用户仍能直接核对服务端收到的是
        # "append"、带弯引号的 "“append”"，还是根本没有这个字段。
        if "mode" not in a:
            mode_text = "<未提供>"
        else:
            try:
                mode_text = json.dumps(a.get("mode"), ensure_ascii=False)
            except (TypeError, ValueError):
                mode_text = repr(a.get("mode"))
        details = [f"实际 mode={mode_text}"]
        if lang:
            details.append(str(lang))
        return f"生成文档：{fmt}（{'，'.join(details)}）"

    if name == "use_skill":
        return f"载入写作规范：{a.get('name') or a.get('skill') or ''}"

    if name in ("read_file", "write_file", "list_files"):
        label = {"read_file": "读取文件", "write_file": "写入文件",
                 "list_files": "列出文件"}[name]
        target = a.get("filename") or a.get("path") or ""
        return f"{label}{('：' + _clip(target, 50)) if target else ''}"

    if name == "get_time":
        return "查询当前时间"

    # 不认识的工具：给工具名 + 第一个字符串参数，仍比整串 JSON 可读
    for v in a.values():
        if isinstance(v, str) and v.strip():
            return f"{name}：{_clip(v, _MAX_QUERY)}"
    return f"{name}"


def describe_call(name: str, args: dict) -> str:
    """工具调用 → 展示文案。任何异常都退回工具名。"""
    try:
        return _summarize_call(name or "", args if isinstance(args, dict) else {})
    except Exception:
        return f"{name}"


# --------------------------------------------------------------------------- #
# 工具返回 → 一句结论
# --------------------------------------------------------------------------- #
# AMiner 检索结果里的命中统计。search_paper_smart 自己会拼一段中文说明，
# 里面就有「命中约 N 篇，返回 M 条」，直接复用比重新解析 JSON 稳。
_HIT_RE = re.compile(r"命中约?\s*(\d+)\s*篇[^0-9]{0,6}返回\s*(\d+)\s*条")


def _summarize_readiness(obj: dict) -> str:
    """闸门一的判定结果 → 几行人话。

    这是整条思考链里**信息量最大的一步**：闸门过没过、缺哪几项、
    哪些是替用户默认好的。原来只说「信息齐备，可以动笔」，
    用户看不出判定依据，缺项也要等信息卡出来才知道。

    ⚠️ 多行输出。`frame_result` 只在开头加 `  ↳ `，续行自己缩进对齐。
    """
    lines: list[str] = []

    # 走了兜底表要显眼说明——通用门槛和专用学科该问的东西差别很大，
    # 而这通常意味着 DISCIPLINES 漏登记（见 CLAUDE.md「学科包」第 3 步）。
    fb = obj.get("fallback_discipline")

    if obj.get("ready"):
        lines.append("信息齐备，可以动笔")
    else:
        missing = obj.get("missing") or []
        n = obj.get("ask_exactly_n") or len(missing)
        names = [str(m.get("name") or m.get("id") or "?")
                 for m in missing if isinstance(m, dict)][:_MAX_MISSING]
        tail = f"：{('、'.join(names))}" if names else ""
        if len(missing) > _MAX_MISSING:
            tail += " 等"
        lines.append(f"信息不齐，需确认 {n} 项{tail}")

    # assumptions 是「已替用户决定好的默认值」——用户最该过目的就是这些，
    # 因为它们会以【待核实】的形式进正文，而模型按 instruction **不会问**。
    # ⚠️ 展示归展示：这里报出来不等于让模型去问，塞回 history 的仍是原始
    # JSON，字段名 assumptions_do_not_ask 本身就是给模型看的约束。
    assume = [str(x) for x in (obj.get("assumptions_do_not_ask") or []) if str(x).strip()]
    if assume:
        # 只报**条数 + 第一条**。整段列出来会把这一行撑到几百字符盖过判定结论
        # （实测 6 条假设拼出 200+ 字符），而用户此刻要的是「过没过、缺什么」。
        # 完整内容随后就在信息卡/正文的【待核实】里，不会丢。
        first = _clip(assume[0], 60)
        more = f"，另 {len(assume) - 1} 项" if len(assume) > 1 else ""
        lines.append(f"已按默认值填 {len(assume)} 项（将标注【待核实】）：{first}{more}")

    # ⚠️ fallback_discipline 是 **True/None** 而不是学科名（readiness.py:480
    # 是 `fellback or None`）。当成名字拼进去会显示「走 True 兜底判据表」。
    if fb:
        lines.append("⚠️ 未登记学科，按 general 通用门槛判定（可能漏登记 DISCIPLINES）")

    return "\n     ".join(lines)


def _summarize_result(name: str, result: str) -> str:
    text = result or ""

    # 1) 检索类：只报命中数，不报标题列表（标题里的 `1. ` 正是把前端
    #    渲染成有序列表的元凶，而且用户此刻并不需要逐条看）
    m = _HIT_RE.search(text)
    if m:
        hit, ret = m.group(1), m.group(2)
        if ret == "0":
            return f"未命中（约 {hit} 篇候选），正在调整检索词"
        return f"命中约 {hit} 篇，取回 {ret} 条"

    # 2) JSON 响应：只报成败与条数，绝不透出 data 内容。
    #    截图里那一大片 "code": 200 / "success": true / "abstract": … 就是这段。
    s = text.lstrip()
    if s.startswith(("{", "[")):
        try:
            obj = json.loads(text)
        except Exception:
            return f"已返回结构化结果（{len(text)} 字符）"
        if isinstance(obj, dict):
            if obj.get("success") is False or (obj.get("code") not in (None, 200, 0)):
                return f"调用失败：{_clip(obj.get('msg') or obj.get('error') or '未知原因', 60)}"
            data = obj.get("data")
            if isinstance(data, list):
                return f"取回 {len(data)} 条记录" if data else "无结果"
            # check_readiness 的判定结果：直接说结论，这是用户最该看到的一条
            if "ready" in obj:
                return _summarize_readiness(obj)
            return f"已返回结构化结果（{len(text)} 字符）"
        if isinstance(obj, list):
            return f"取回 {len(obj)} 条记录"

    # 3) 出错/超时/预算耗尽这类短提示原样保留——它们本就是给人看的
    if text.startswith("（") or "出错" in text[:20] or "超时" in text[:20]:
        return _clip(text, _MAX_PREVIEW)

    # 4) 其余：截断预览。escape 在 describe_result 统一做
    if len(text) > _MAX_PREVIEW:
        return f"{_clip(text, _MAX_PREVIEW)}（共 {len(text)} 字符）"
    return _clip(text, _MAX_PREVIEW) or "（空结果）"


def describe_result(name: str, result: str) -> str:
    """工具返回 → 展示文案。任何异常都退回长度说明。"""
    try:
        return escape_markdown(_summarize_result(name or "", result or ""))
    except Exception:
        return f"已返回结果（{len(result or '')} 字符）"


# --------------------------------------------------------------------------- #
# 成帧
# --------------------------------------------------------------------------- #
# ⚠️ 前后都要换行。前端把 reasoning 增量直接拼接，不带换行就会首尾相连——
# 这是截图里排版崩坏的首要原因，比内容摘要更立竿见影。
def frame_call(name: str, args: dict) -> str:
    return f"\n\n▸ {describe_call(name, args)}\n"


def frame_result(name: str, result: str) -> str:
    return f"  ↳ {describe_result(name, result)}\n"


# --------------------------------------------------------------------------- #
# 本地拼接内容的再切分 —— **刻意的「伪」流式**
# --------------------------------------------------------------------------- #
# ⚠️ **先说清楚这一层在做什么，别把它当成修 bug。**
#
# 适用范围只有一个：**本模块自己拼出来的工具摘要**（`▸ …` / `  ↳ …`）。
# 它不是流式产物——由完整的 args 一次拼出，实测 0.3ms 完成
# （日志 t=8365.1 → 8365.4）。切开之后这些帧仍在**同一毫秒内**背靠背发出，
# **切分并不能让内容真的「逐渐产生」**。
#
# 那为什么还要切：**这是一个明确的产品决定**（作者 2026-08-22 指定）。
# 目标不是修正传输，而是让前端渲染出逐字推进的观感——很多前端按帧逐个
# append 并触发重绘，一帧 700 字符会一次性铺满，多帧则依次出现。
# 效果**取决于前端如何批处理渲染**，我们这边无法验证，只能提供素材。
#
# 所以命名和注释都如实叫它「伪流式」：**我们知道它是装的，装的理由是观感。**
#
# ⚠️ **模型生成的推理（reasoning_delta）不在此列，一律原样透传。**
# 后端大模型本来就是正常流式的（实测每帧 1~3 字符），它的节奏是真实的，
# 我们不该去干预——曾经有过一个按 12 字符再切的 `split_think_frames`，
# 实测 20 个 delta 里 0 个被切开（全部命中「不超过上限就原样返回」的快速
# 路径），写了等于没写，只会让读代码的人误以为我们在改造模型的输出。
# **伪装只施加于确实不是流式产物的内容**，这条边界要清楚。
#
# ## 为什么按字符数切，不按行切
#
# 早先按行切（`splitlines`），问题是**帧的大小完全由内容决定**：`en` 那行
# 2 个字符，机理证据那行 122 个字符，同一段摘要里差 60 倍，观感依旧是
# 一顿一顿。打字机效果要的是**均匀的字符速率**，与行结构无关。
#
# ⚠️ 但按字符切必须避开两个会破坏排版的切点（这正是当初改用按行切的理由，
# 现在用 `_SAFE_CUT` 在字符切法里单独处理）：
#
#   1. **行首零宽字符**（U+200B，escape_markdown 插的防误渲染标记）
#      必须与它保护的 `1. ` / `- ` 留在同一帧。拆开后前端拼接时零宽虽然
#      还在，但可能已不在行首，转义失效，`1. ` 又会被渲染成有序列表。
#   2. **换行符**尽量不要成为一帧的开头。`\n` 单独打头会让前端在重绘时
#      先插一个空行再补内容，视觉上抖一下。
#
# 至于「把 `▸ 检查信息齐备度（` 从词中间断开」——那是**打字机效果本身的
# 特征**，不是 bug：逐字出字必然会在词中间停顿。当初按行切时把它当成
# 缺陷是判断错了，逐字流对正文一直都是这么出的。
#
# ⚠️ 底线不变：**只切位置，不动内容。** 拼接结果必须与输入逐字符相同，
# 不丢字、不加字。这一条由 dev/check_progress.py 断言。

# 每帧几个字符。
#
# 参考前端打字机的常规取值：60fps 下中文 1~2 字/帧（60~120 字/秒）观感最好，
# 低于 1 字/帧会明显卡顿。我们**不控制渲染节奏**（没有 requestAnimationFrame，
# 也不加 sleep——那会真的拖慢请求并占用 REQUEST_BUDGET），所以这个值决定的
# 不是速率而是**粒度**：前端每次 append 拿到多少字。
#
# 取 2：与模型真实流式的帧大小（1~3 字符）处于同一量级，这样伪流式的工具
# 摘要与真流式的模型推理在思考区里**看起来是同一种节奏**，不会一眼看出
# 哪段是装的。取 1 会让帧数翻倍（700 字符 → 700 帧）而观感几乎无差别。
_FRAME_CHARS = 2

# 不宜作为一帧**开头**的字符：换行（会让前端先插空行再补内容，视觉抖动）、
# 零宽（必须跟紧它保护的行首标记）。遇到这些就把切点往后挪一格。
_UNSAFE_LEAD = ("\n", "​")


def split_pseudo_stream(text: str, size: int = _FRAME_CHARS) -> list[str]:
    """把本地拼的工具摘要按**字符数**切成等大的小片（伪流式，见上方注释）。

    ⚠️ **只切位置，不动内容**：拼接结果与输入逐字符相同，不丢字、不加字。

    切点会避开 `_UNSAFE_LEAD`（换行、零宽），保证它们不落在一帧的开头——
    这是按字符切唯一需要照顾的排版约束，其余一律按固定字符数切。
    """
    if not text:
        return []
    if len(text) <= size:
        return [text]

    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        j = min(i + size, n)
        # 切点若会让**下一帧**以换行/零宽开头，就把它往后挪，
        # 把那个字符并进当前帧。最多挪到末尾，不会死循环。
        while j < n and text[j] in _UNSAFE_LEAD:
            j += 1
        out.append(text[i:j])
        i = j
    return out
