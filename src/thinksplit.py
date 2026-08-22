"""把模型一次生成里的「内部推理」与「正文」分开 —— 流式状态机。

## 要解决什么

`agent_loop` 分流思考/正文的判据是**这一轮有没有 tool_calls**：有 → 中间轮，
整段发 reasoning；无 → 最终答案，整段发 content（`app.py` 的 `tool_calls` 分支）。

这条判据在「调完工具后模型直接出最终文本」时失效。实测截图：

    ▸ 检查信息齐备度（co2rr / intro，已抽取 4 项）      ← 思考区
    ↳ 信息齐备，可以动笔                                ← 思考区
    闸门一通过，信息齐备。但用户只给了素材、没给组织顺序…  ← 正文（但这是推理！）
    一、引言大纲                                        ← 正文（这才是回答）

「闸门一通过…」是内部推理，和大纲**在同一次生成里**，没有 tool_calls 可以
拿来分界。所以判据只能来自模型自己的标记——它写的时候知道哪句是推理。

于是约定：模型先写推理，再写一行固定标记 `【以上为思考，以下为正文】`，
之后才是成品。本模块负责在**流式**下边收边切，因为标记可能被上游拆在
两个 delta 里（甚至逐字符）。

⚠️ **为什么是标记不是 `<thinking>` 标签**：实测上游根本不打标签，
详见下方 `MARKER` 的注释——那是这个模块最反直觉的一条。

## 为什么不是「收完整段再用正则切」

那样就退回「静默几十秒 → 全文突然出现」。最终答案是本服务最长的输出（几千字），
逐字流是广场试聊的硬要求（指南 §7.2）。必须边收边判。

## 两个缓冲，别搞混

| 缓冲 | 压住什么 | 何时释放 |
| --- | --- | --- |
| `_hold` | 可能是标记/标签**前缀**的尾巴（`<`、`【以上`…） | 下一片到达，或 `close()` |
| `_pre` | 标记出现**之前**的全部文字，定性未知 | 见到标记 → think；`close()` → body |

`_hold` 解决「标记被切碎」：`<` 或 `【` 单独到达时无法判断是标记开头还是
正文里的普通字符，只能压住。长度有上界（最长的是 MARKER，13 字符），
所以最多延迟 13 个字符，对逐字流观感没有影响。

`_pre` 解决「标记的语义是**回溯**的」：标记说的是「**以上**为思考」，
可流式下「以上」的文字在标记到达时早就流走了。所以**权威归属**必须等标记裁决。

## think_preview：让思考区也能逐字流

初版的 `_pre` 是「一个字都不发」，代价写作「那段只有 2~4 句，可接受」。
**实测这个假设不成立**：模型的推理段远不止 2~4 句，加上首字 prefill 的几十秒，
用户看到的就是「思考区静默很久 → 整段一坨刷出」，而正文那边早已逐字流
（390 帧 / 最大单帧 11 字符）。两边观感割裂。

⚠️ **注意这不是传输层缓冲。** 这些字符压根没离开状态机——没入队、没 yield。
排查时容易误判成 nginx 攒包，旁证有二：① 同一条流上的正文是逐字的
② 心跳 `: keep-alive` 每 15s 照常穿透。

解法：`_pre` 阶段**一边攒一边吐 `think_preview`**。攒的那份决定权威归属，
吐的那份只进思考区、让用户实时看到。三种收场：

| 收场 | `_pre` 判给 | 预览如何处理 |
| --- | --- | --- |
| 见到 MARKER / 孤立闭标签 | think | 减掉已预览前缀，不重复 |
| 见到 `<thinking>` 开标签 | **body** | 发 `think_retract` 请调用方撤掉 |
| 流结束仍无标记（容错底线） | **body** | 思考区留冗余副本，刻意接受 |

⚠️ 后两种里正文**一字不减**——`_previewed` 只用于扣减 think，绝不扣 body。
预览之所以敢这么乐观，正因为它只进**可折叠的思考区**：猜错的代价是思考区
多一段冗余，而反过来（拿预览顶替正文）会让整个回答消失。

### ⚠️ 预览必须有预算：猜错的代价与长度成正比

上面「冗余的代价可接受」有个**未写明的前提**：`_pre` 那段是推理，而推理很短。
这个前提在模型**完全不写标记**时不成立——整篇成稿都落在 `_pre` 里，于是
思考区和正文区各出现一份**逐字相同的全文**。2026-08-22 线上实测：
一次 25.4s / 1315 帧的 co2rr 引言请求，`round=0` 直接出最终文本、无 tool_calls、
模型一个标记都没写，用户看到的是同一篇 2000 字引言在思考区和正文区各刷一遍。

⚠️ 这与「模型没写标记 → 推理漏进正文」是**两个不同的 bug**，别混。后者是
分不出来（可接受的退化），前者是**分出来了却发两遍**（比不分更糟——用户
读到一半发现下面又是同样的内容，会以为服务坏了）。

所以预览有**字符预算** `_PREVIEW_BUDGET`：超出即停止预览（已发出的不撤回，
但不再增加）。判据是「推理段不会太长」——实测 glm 的推理段 114~340 字，
预算取 600 留足余量。超预算说明这多半**不是推理**，赌注不该再加。

⚠️ 预算**只关预览，不关权威归属**。`_pre` 照常攒全、照常在标记到达时整段
判给 think、在流结束时整段判给 body。所以：

- 模型写了标记 → 前 600 字已预览过，剩下的在标记到达时作为 `think` 补出，
  思考区内容**一字不少**（只是超预算那截不是逐字流，与改动前一致）
- 模型没写标记 → 思考区最多留 600 字冗余，而不是整篇全文

换言之预算把「猜错的代价」从 O(全文) 压到 O(600)，容错底线一字未动。

⚠️ `think_retract` 在 SSE 下**收不回来**（帧已发出），app.py 只能忽略，
结果是思考区留冗余副本。只发生在模型打开标签这一路（glm 实测不打）。

⚠️ 非流式的 `split_text` 必须 `preview=False`：预览会把权威 think 减成空，
推理整段消失（实测 `推理{MARKER}正文` → `('正文', '')`）。

## 容错：模型不写标记就当全是正文

**这条是本模块的底线。** 模型不是每次都听话，尤其是被调用方的 system 消息
覆盖了表述之后。没有标记时 `_pre` 在 `close()` 整段作为**正文**发出，
行为完全退回改动前——即「思考漏进正文」的现状，不会更差。

⚠️ 反过来（没标记就当推理）是**绝对不行**的：模型偶尔不听话就会让整个
回答消失在思考区，用户看到空白正文。宁可漏一次推理，不可丢一次回答。

未闭合的 `<thinking>`（模型写了开标签就被截断）则在 `close()` 时按**推理**
吐出：那段文字确实是推理，且用户已通过 reasoning 通道看到前半段，
丢掉后半段会让思考区断在半句。

## ⚠️ 上游自带 reasoning_content 时，本模块整个不该介入（`PassthroughSplitter`）

以上所有机制——标记、`_pre`、预览、预算——都是在给**同一条 content 流**
做事后切分，前提是「上游只有一个通道，推理和正文混在里面」。glm 是这样。

**DeepSeek 思考模式不是。** 它把思维链放在 `reasoning_content`，与 `content`
**同级**，由 API 协议保证分离。这时 content 流里**只有正文**，本模块的每一条
假设都反过来变成危害：

| 机制 | 单通道（glm）下的作用 | 双通道（DeepSeek）下的后果 |
| --- | --- | --- |
| `_pre` 暂存 | 等标记裁决归属 | 正文被无故扣住，等一个**永不到来**的标记 |
| `think_preview` | 让思考区也逐字流 | 把**正文**前 600 字复制进思考区 |
| MARKER 识别 | 划分推理/正文 | 模型不写它（原生通道已分好），只会误伤 |

⚠️ 尤其是预览那条：`_PREVIEW_BUDGET` 的设计前提是「`_pre` 里装的是推理，
猜错代价 O(600)」。双通道下 `_pre` 里装的**必然是正文**，等于稳定地把正文
开头复制一份到思考区——从「小概率押错」变成「每次必错」。

所以双通道下换用 `PassthroughSplitter`：content 一律当正文**立刻**放行，
不缓冲、不预览、不识别标记。推理由 `call_llm_streaming` 的 `on_reasoning_delta`
直接送思考区，两条通道各走各的，谁也不碰谁。

⚠️ **仍然要剥标记的字面量**（`strip_marker`）：模型偶尔会照着系统提示词把
`【以上为思考，以下为正文】` 写进 content。双通道下这行字没有分割语义，
但留着就是显示给用户的乱码，所以按字面量删掉。
"""
from __future__ import annotations

import re

# ⚠️ **为什么是一行中文标记，不是 `<thinking>` 标签。**
#
# 初版用的是 `<thinking>…</thinking>`，实测**上游根本不打标签**（glm，
# 2026-08-21，直连上游对照实验）：
#
#   - 标签指令放系统提示词顶部     → 不打
#   - 加重措辞、在闸门二处再强调一次 → 不打
#   - 塞进 check_readiness 的返回值 → 不打（连「改数据结构比改提示词有效」
#                                       这条经验都没救回来）
#
# 换成「先写推理 → 另起一行写固定标记 → 再写成品」的**格式指令**后 3/3 命中，
# 且思考区拿到 114~340 字真实推理，正文零泄漏。
#
# 推测原因：`<thinking>` 是训练里被当作**特殊控制符**的东西，模型倾向于
# 「在内部想、不输出」；而「另起一行写某某」是普通的排版指令，服从度高得多。
#
# ⚠️ 换模型（deepseek/qwen/kimi）后**要重跑 dev/check_think_e2e.py**：
# 这条结论是对 glm 实测的，不保证跨模型成立。
#
# 标记本身要满足：正文里绝不会自然出现、不含 Markdown 元字符（否则前端渲染
# 会吃掉它）、模型不容易写错一个字。中文方括号串同时满足这三条。
MARKER = "【以上为思考，以下为正文】"

# 标签仍然识别：模型偶尔会自己打出来（训练惯性），认下来总比漏进正文强。
#
# ⚠️ `<think>` / `</think>`（不带 ing）是**必须**认的，不是可选项：
# glm 会吐出**孤零零一个 `</think>`**、前面没有开标签——这是原生思考链的
# 残留（上游把思考段吞了、只漏出闭合标签）。实测 dev/check_frames.py 里
# 正文开头就是 `</think>我按你提供的内容整理了一版信息卡…`，
# 不认的话这个字面量会直接显示给用户。
OPEN = "<thinking>"
CLOSE = "</thinking>"
OPEN_SHORT = "<think>"
CLOSE_SHORT = "</think>"

_TAGS = (OPEN, CLOSE, OPEN_SHORT, CLOSE_SHORT)
_OPENS = (OPEN, OPEN_SHORT)
_CLOSES = (CLOSE, CLOSE_SHORT)

# PENDING 最多压住多少字符：最长的标记/标签本身。超过这个长度还没匹配上，
# 说明它不是标记开头，积压内容整体作为普通文本放行。
_MAX_HOLD = max(len(MARKER), *(len(t) for t in _TAGS))

# 触发 PENDING 的首字符。`<` 是标签，`【` 是标记。
_TRIGGERS = ("<", MARKER[0])

# `_pre` 阶段最多乐观预览多少字符到思考区（见模块文档「预览必须有预算」）。
#
# ⚠️ 这个值防的是**模型完全不写标记**时整篇正文被复制进思考区。实测 glm
# 的推理段 114~340 字，600 留了近一倍余量：正常写标记时预算根本用不到，
# 一旦超出就说明「这段大概率不是推理」，不该继续加注。
#
# ⚠️ 只影响**预览**，不影响权威归属——`_pre` 照常攒全，超预算的部分在标记
# 到达时仍作为 think 整段补出（思考区内容一字不少，只是那截不是逐字流）。
_PREVIEW_BUDGET = 600


def _is_prefix_of_tag(s: str) -> bool:
    """s 是否可能是某个标记/标签的**真前缀**（还没收完，但有希望）。

    `<th`      → True（`<thinking>` 的前缀）
    `【以上`    → True（MARKER 的前缀）
    `<x` `【注】` → False（哪个都不是，放行）
    """
    return any(t.startswith(s) and s != t for t in (*_TAGS, MARKER))


class ThinkSplitter:
    """流式切分器。喂进增量文本，吐出 (kind, text) 列表。

    kind ∈ {"body", "think", "think_preview"}。同一次 feed 可能同时产出多种——
    一个 delta 里既有正文结尾也有标签和推理开头是完全可能的（上游按 token 切，
    不按语义切）。

    ⚠️ **`think_preview` 是乐观预览，只能进思考区。** `_pre` 阶段的文字权威
    归属未定（要等标记裁决），但绝大多数情况下是推理。为了让思考区也能逐字流，
    它一边攒进 `_pre` 一边以 `think_preview` 吐出。调用方必须：

        think_preview → 只发 reasoning 通道，**不可**进正文、不可进 history
        think / body  → 权威归属，按原样分流

    标记到达时 `_pre` 判给 think，已预览的前缀会被减掉（不重复）；模型没写
    标记时 `_pre` 判给 body 照常整段发，思考区那份预览成为冗余副本——刻意接受，
    因为容错底线（宁可漏一次推理，不可丢一次回答）必须优先。

    用法：

        sp = ThinkSplitter()
        for piece in stream:
            for kind, text in sp.feed(piece):
                ...
        for kind, text in sp.close():   # ⚠️ 必须调，否则积压的尾巴会丢
            ...
    """

    def __init__(self, preview: bool = True) -> None:
        """preview=False 关闭 think_preview，只产出权威的 think/body。

        ⚠️ 非流式路径（`split_text`）**必须**关掉。它会丢弃 think_preview，
        而预览一旦发出，`_previewed` 就会把随后的权威 think 减成空——推理
        整段消失（实测：`推理{MARKER}正文` 切出 `('正文', '')`）。
        预览的意义只在「让思考区边收边显示」，一次性切分没有这个需求。
        """
        self._preview = preview
        self._in_think = False
        self._hold = ""  # PENDING 状态下压住的、可能是标记前缀的尾巴
        # MARKER 未出现前，标签外的文字先攒在这里（见 feed 里 MARKER 分支的注释）。
        # 它的定性要等「标记到没到」才能确定，所以**权威归属**在此期间不能定。
        self._pre: list[str] = []
        self._seen_marker = False
        # `_pre` 阶段已经作为**预览**发出去的字符数（见 "think_preview"）。
        # 标记到达时靠它把 _pre 减去已预览的部分，避免思考区重复一遍。
        self._previewed = 0

    # ------------------------------------------------------------------ #
    def feed(self, text: str) -> list[tuple[str, str]]:
        """喂一片增量，返回 [(kind, text), …]，可能为空（全被压住了）。"""
        if not text:
            return []

        out: list[tuple[str, str]] = []
        buf = self._hold + text
        self._hold = ""
        # emit 缓冲：把连续同类的片段合并，避免一个字符一个元组
        cur = ""

        def flush() -> None:
            nonlocal cur
            if not cur:
                return
            if self._in_think:
                # 标签内 → 已定性，立刻发
                out.append(("think", cur))
            elif self._seen_marker:
                # 标记之后 → 已定性为正文，逐字发（这是最长的那段，必须实时）
                out.append(("body", cur))
            else:
                # 标记未到 → **权威**定性未知，仍攒进 _pre 等标记裁决。
                #
                # 但同时吐一份 `think_preview`：这段绝大多数情况下就是推理
                # （模型按格式写时必然如此），不发的话思考区要憋到标记到达才
                # 整段刷出——实测就是「思考完一坨蹦出来」的元凶，而正文那边
                # 早已逐字流（390 帧 / 最大单帧 11 字符）。
                #
                # ⚠️ preview 是**只能进思考区**的乐观输出，绝不能进正文：
                #   模型写了标记   → _pre 判给 think，已预览的部分要减掉（不重复）
                #   模型没写标记   → _pre 判给 body 照常整段发，思考区那份预览
                #                    就成了冗余副本——但思考区是可折叠的过程信息，
                #                    冗余的代价远小于正文重复，更远小于丢字。
                # 容错底线（见模块文档「容错：模型不写标记就当全是正文」）
                # 因此完全不变：正文的权威归属仍由 _pre 决定，preview 不参与。
                self._pre.append(cur)
                # ⚠️ 预算用尽后**停止预览但继续攒**（见模块文档「预览必须有
                # 预算」）。不停的话，模型完全不写标记时整篇正文会被复制进
                # 思考区——线上实测的「思考过程与正文逐字相同」正是这条。
                #
                # ⚠️ `_previewed` 必须与实际发出的字符数严格一致：标记到达时
                # 靠它切 `tail`。少记会让思考区重复一截，多记会**吃掉**推理，
                # 所以这里只加真正 emit 出去的长度。
                if self._preview and self._previewed < _PREVIEW_BUDGET:
                    room = _PREVIEW_BUDGET - self._previewed
                    shown = cur[:room]
                    out.append(("think_preview", shown))
                    self._previewed += len(shown)
            cur = ""

        i = 0
        while i < len(buf):
            ch = buf[i]
            if ch not in _TRIGGERS:
                cur += ch
                i += 1
                continue

            rest_m = buf[i:]
            if rest_m.startswith(MARKER):
                # 标记到达：它**之前**的所有内容都是推理。
                #
                # ⚠️ 这就是 `_pre` 缓冲存在的理由。标记的语义是「之前算推理」，
                # 而流式下「之前」的文字在标记到达时早就流过去了——除非先攒着。
                # 所以 MARKER 模式下正文**先全部攒进 _pre 不发**，直到：
                #   见到标记  → _pre 整段作为推理发出，之后的才是正文
                #   流结束还没见到 → _pre 整段作为**正文**发出（模型没按格式写，
                #                    退回改动前的行为，不丢字也不错分）
                # ⚠️ 先 flush 再取 _pre：cur 里还攒着**尚未进 _pre** 的字符，
                # 直接清空就是丢字（实测：整段推理消失）。flush 会按当前状态
                # 把它并进 _pre。
                flush()
                if self._pre:
                    # ⚠️ 减掉已经作为 think_preview 发过的前缀，否则思考区里
                    # 同一段推理会出现两遍。正常情况下 _previewed 恰好等于
                    # _pre 的总长（每次 flush 都预览过），这里 tail 为空——
                    # 即「标记到达时思考区已经流完了」，正是本次改动的目的。
                    _pre_text = "".join(self._pre)
                    tail = _pre_text[self._previewed:]
                    if tail:
                        out.append(("think", tail))
                    self._pre = []
                self._previewed = 0
                self._seen_marker = True
                i += len(MARKER)
                continue

            # 遇到 `<`：可能是标签，也可能是正文里的小于号。看后面跟着什么。
            rest = buf[i:]

            # 开标签：进入 THINK。
            hit = next((t for t in _OPENS if rest.startswith(t)), None)
            if hit:
                flush()
                # ⚠️ 见到**开**标签说明模型走的是标签流派，不会再有 MARKER。
                # 攒在 _pre 里的是开标签**之前**的内容 —— 那是正文（推理在
                # 标签里面），现在就得发。
                #
                # ⚠️ 不发的话会**乱序**：_pre 要到 close() 才吐，而标签内的
                # 推理和标签后的正文早就发出去了，结果 `前文<thinking>推理
                # </thinking>后文` 切出来是 `后文前文`（实测）。
                # 已定性的内容必须**立刻**发，这是流式下顺序正确的前提。
                if self._pre:
                    # ⚠️ 这里 _pre 判给**正文**，不能减 _previewed——正文一个字
                    # 都不能少，必须整段发。
                    #
                    # 但之前已经把它当推理预览出去了（开标签之前无从得知），
                    # 所以先发一个 retract 让调用方把思考区那份撤掉，否则同一段
                    # 话会在思考区和正文区各出现一次。撤销只作用于**思考区**，
                    # 正文不受影响——这正是「预览只进可折叠的思考区」的价值。
                    if self._previewed:
                        out.append(("think_retract", ""))
                    out.append(("body", "".join(self._pre)))
                    self._pre = []
                self._previewed = 0
                self._seen_marker = True
                self._in_think = True
                i += len(hit)
                continue

            # 闭标签：回到 BODY。
            #
            # ⚠️ **孤立的闭标签**（前面没有开标签）是 glm 的常态而非异常：
            # 原生思考链被上游吞掉，只漏出一个 `</think>`。实测正文开头就是
            # `</think>我按你提供的内容整理了一版信息卡…`。
            # 此时它**之前**的内容其实是推理——语义与 MARKER 完全一致，
            # 所以复用 `_pre`：标记未定时攒着的内容整段判给 think。
            # 这也顺带修掉了初版注释里那条「BODY 下遇到孤立闭标签，前面那段
            # 收不回来」的限制——`_pre` 本来就还没发出去。
            hit = next((t for t in _CLOSES if rest.startswith(t)), None)
            if hit:
                flush()
                if not self._in_think and not self._seen_marker and self._pre:
                    # 孤立闭标签：语义同 MARKER（之前的都是推理），同样减掉预览。
                    _pre_text = "".join(self._pre)
                    tail = _pre_text[self._previewed:]
                    if tail:
                        out.append(("think", tail))
                    self._pre = []
                self._previewed = 0
                self._in_think = False
                # 闭标签之后的内容定性已明确（就是正文），不必再攒进 _pre——
                # 攒着会让**成对**标签的场景下正文一直憋到 close() 才出，
                # 那就丢掉逐字流了。
                self._seen_marker = True
                i += len(hit)
                continue

            # 不是完整标签。它可能是被切断的标签前缀 → 压住等下一片。
            if _is_prefix_of_tag(rest) and len(rest) < _MAX_HOLD:
                flush()
                self._hold = rest
                return out

            # 确定不是标签（`<` 后面跟的东西哪个标签都对不上）→ 当普通字符
            cur += ch
            i += 1

        flush()
        return out

    # ------------------------------------------------------------------ #
    def close(self) -> list[tuple[str, str]]:
        """流结束。把积压的尾巴吐出去。

        ⚠️ 必须调用。`_hold` 里可能压着「看起来像标签前缀、其实是正文」的
        字符（比如正文以 `<` 结尾），不吐就是丢字。
        """
        out: list[tuple[str, str]] = []
        if self._hold:
            # 压住的尾巴归到当前 _pre 逻辑里一起判，不能直接当正文发——
            # 它可能是标记未到期间的内容。
            if self._in_think:
                out.append(("think", self._hold))
            elif self._seen_marker:
                out.append(("body", self._hold))
            else:
                self._pre.append(self._hold)
            self._hold = ""

        if self._pre:
            # ⚠️ **容错底线**：整段流结束都没见到标记 → 模型没按格式写 →
            # 攒下的内容整体当**正文**发出。这退回的正是改动前的行为
            # （推理漏在正文里），不丢字、不错分。
            # 绝不能因为「没见到标记」就把它当推理——那会让模型不听话时
            # 整个回答消失在思考区里，用户看到空白正文，比现状糟得多。
            #
            # ⚠️ **不减 _previewed**：这条路径的产物是正文，必须一字不少。
            #
            # 但已经作为 think_preview 流进思考区的那份是**纯冗余**——同一段
            # 话马上要以正文再发一遍。先发 retract 请调用方撤掉思考区那份，
            # 语义与开标签那一路完全一致（预览押错了，认赔）。
            #
            # ⚠️ 撤销只作用于**思考区**，正文一字不受影响。SSE 下帧已发出、
            # 撤不回来，app.py 那边只能忽略；但非 SSE 调用方（dev 脚本、测试、
            # 将来可能的 WebSocket）能真正撤掉，所以该发还是要发——收不收得住
            # 是调用方的事，状态机的职责是**如实报告归属变更**。
            if self._previewed:
                out.append(("think_retract", ""))
            out.append(("body", "".join(self._pre)))
            self._pre = []
        self._previewed = 0
        return out

    @property
    def in_think(self) -> bool:
        return self._in_think

    @property
    def seen_marker(self) -> bool:
        """标记（或闭标签）是否已出现——即「之后的内容都是正文」是否已确定。

        调用方靠它决定 body 片段能不能**立刻发**：为真说明定性已明确，
        可以逐字流；为假说明还在 `_pre` 阶段，发早了可能发错通道。
        """
        return self._seen_marker


class PassthroughSplitter:
    """上游自带 `reasoning_content` 时用的「不切分」切分器（接口同 ThinkSplitter）。

    DeepSeek 思考模式下 content 流里**只有正文**，推理走独立的
    `reasoning_content` 字段（见模块文档最后一节）。所以这里不做任何缓冲、
    预览或标记识别，收到什么立刻当 body 放行——这正是逐字流的最优形态。

    ⚠️ 只剥标记的**字面量**：模型偶尔照着系统提示词把标记写进 content，
    双通道下它没有分割语义，留着就是显示给用户的乱码。剥的方式必须与
    ThinkSplitter 一致地处理「标记被切碎在两个 delta 里」，所以仍保留 `_hold`
    —— 但压住的只是标记的**真前缀**，最多 13 个字符，对逐字流无影响。

    ⚠️ `seen_marker` 恒为 True：它的语义是「之后的内容能否立刻定性为正文」，
    双通道下从第一个字符起就成立。调用方（app.py 的 on_round_delta）靠它决定
    body 片段能不能当场发，恒 True 正是我们要的。
    """

    def __init__(self, preview: bool = True) -> None:
        # preview 参数只为与 ThinkSplitter 保持签名一致，此处无意义（不预览）。
        self._hold = ""

    def feed(self, text: str) -> list[tuple[str, str]]:
        if not text:
            return []
        buf = self._hold + text
        self._hold = ""
        out: list[tuple[str, str]] = []
        cur = ""
        i = 0
        while i < len(buf):
            if buf[i] != MARKER[0]:
                cur += buf[i]
                i += 1
                continue
            rest = buf[i:]
            if rest.startswith(MARKER):
                i += len(MARKER)          # 字面量丢弃，不产生任何事件
                continue
            # 可能是被切碎的标记前缀 → 压住等下一片
            if len(rest) < len(MARKER) and MARKER.startswith(rest):
                self._hold = rest
                break
            cur += buf[i]
            i += 1
        if cur:
            out.append(("body", cur))
        return out

    def close(self) -> list[tuple[str, str]]:
        """把压住的尾巴吐出去。它不是完整标记，所以是正文，一个字都不能丢。"""
        out: list[tuple[str, str]] = []
        if self._hold:
            out.append(("body", self._hold))
            self._hold = ""
        return out

    @property
    def in_think(self) -> bool:
        return False

    @property
    def seen_marker(self) -> bool:
        return True


def make_splitter(native_reasoning: bool, preview: bool = True):
    """按上游是否自带 reasoning 通道选切分器。

    native_reasoning=True  → PassthroughSplitter（DeepSeek 思考模式等双通道上游）
    native_reasoning=False → ThinkSplitter（glm 等单通道上游，靠标记切）

    ⚠️ 判据来自 **profile 配置**（`request_overrides.thinking`），不是「这次流里
    有没有出现 reasoning_content」。后者是运行时才知道的，而切分器必须在收到
    第一个字符**之前**就位；且模型本轮可能压根没产生推理（思考模式下也常见），
    那时按「没有原生通道」退回标记模式，反倒会把正文扣进 `_pre`。
    """
    return PassthroughSplitter(preview=preview) if native_reasoning \
        else ThinkSplitter(preview=preview)


def strip_marker(text: str) -> str:
    """删掉正文里残留的标记字面量（双通道路径的非流式收尾用）。"""
    return text.replace(MARKER, "") if text else text


# 模型把工具调用**写成正文**时的字面量特征。
#
# ⚠️ 这不是我们的格式，是上游自己吐的控制符外壳（实测 `｜｜DSML｜｜`，
# 用的是全角竖线 U+FF5C，不是 ASCII `|`）。不同上游/版本外壳名可能不同，
# 所以判据落在**结构**上：一个 `<…tool_calls>` 或 `<…invoke name=…>` 开头
# 的伪 XML 块，中间夹着 `<…parameter name=…>` 段。
#
# 为什么必须拦：**收尾调用不带 tools**（`call_llm_streaming(history, [], …)`），
# 这时模型再「调用」也没有任何东西会执行它——那串文本 100% 是死文本，
# 只会原样糊在用户脸上。日志 e1b1a79c804e 就是这样：round 11 之后进收尾，
# 模型继续按分章节奏写 `generate_file`，整段 Methods 连同外壳一起进了正文，
# 而文件里一个字都没多。
#
# ⚠️ 只在**收尾轮**用。带 tools 的轮次里这种文本另有含义（模型可能确实
# 想调工具、只是格式跑偏），那属于另一个问题，不在这里处理。
#
# ⚠️ 块是**嵌套**的（`<…tool_calls>` 裹着 `<…invoke>`）。非贪婪匹配到第一个
# `</…invoke>` 就收手，会把外层 `</…tool_calls>` 剩在正文里——实测就是这样漏的。
# 所以结尾允许再跟一串闭合标签，一次吃干净。
_PSEUDO_CALL_RE = re.compile(
    r"<[^<>\n]{0,24}(?:tool_calls|invoke\s+name\s*=)[^<>]*>.*?"
    r"(?:</[^<>\n]{0,24}tool_calls>|</[^<>\n]{0,24}invoke>)"
    r"(?:\s*</[^<>\n]{0,24}(?:tool_calls|invoke)>)*",
    re.DOTALL | re.IGNORECASE,
)

# 收尾轮里模型仍想「调工具」时，把参数里的正文捞回来——直接整段删会让用户
# 什么都拿不到，而这段 markdown 往往就是他要的内容。
_PSEUDO_PARAM_RE = re.compile(
    r"<[^<>\n]{0,24}parameter\s+name\s*=\s*[\"'“”]?markdown[\"'“”]?"
    r"[^<>]*>(.*?)</[^<>\n]{0,24}parameter>",
    re.DOTALL | re.IGNORECASE,
)

# 同上，但用于**没有闭合标签**的残缺块（流在块中间就结束了）：一直取到末尾。
# 收尾轮被截断时这是唯一还能把正文捞回来的机会。
_PSEUDO_PARAM_OPEN_RE = re.compile(
    r"<[^<>\n]{0,24}parameter\s+name\s*=\s*[\"'“”]?markdown[\"'“”]?[^<>]*>(.*)$",
    re.DOTALL | re.IGNORECASE,
)

# 收尾轮偶尔把 write_file 写成 DSML 文本。与只为展示而“剥壳”的正则不同，
# 这里必须拿到完整闭合的 invoke + filename/content，才能安全补执行真实写盘。
_PSEUDO_WRITE_INVOKE_RE = re.compile(
    r"<[^<>\n]{0,24}invoke\s+name\s*=\s*[\"'“”]?write_file[\"'“”]?[^<>]*>"
    r"(.*?)</[^<>\n]{0,24}invoke>",
    re.DOTALL | re.IGNORECASE,
)
_PSEUDO_WRITE_PARAM_RE = re.compile(
    r"<[^<>\n]{0,24}parameter\s+name\s*=\s*[\"'“”]?"
    r"(filename|content)[\"'“”]?[^<>]*>(.*?)</[^<>\n]{0,24}parameter>",
    re.DOTALL | re.IGNORECASE,
)


def extract_pseudo_write_files(text: str) -> list[dict[str, str]]:
    """从完整的收尾伪调用中提取可安全补执行的 ``write_file`` 参数。

    只接收闭合的 invoke，且 filename/content 两项都必须存在；残缺流不会写盘，
    避免把被截断的 LaTeX 源码伪装成完整附件。解析失败一律返回空列表。
    """
    try:
        if not isinstance(text, str) or "write_file" not in text or "<" not in text:
            return []
        calls: list[dict[str, str]] = []
        for invoke in _PSEUDO_WRITE_INVOKE_RE.findall(text):
            args = {
                name.lower(): value.strip()
                for name, value in _PSEUDO_WRITE_PARAM_RE.findall(invoke)
            }
            if args.get("filename") and args.get("content"):
                calls.append({
                    "filename": args["filename"],
                    "content": args["content"],
                })
        return calls
    except (AttributeError, TypeError):
        return []


def strip_pseudo_tool_calls(text: str) -> str:
    """把「写成正文的工具调用」从收尾正文里摘掉，保留其中的 markdown 参数。

    收尾轮没有 tools，这种块永远不会被执行，留着只是乱码。但块里的
    markdown 参数常常是用户真正要的正文，所以**先捞出来再删壳**，
    而不是整段丢弃。

    纯字符串处理，任何情况下都不抛异常——为了好看让整轮对话崩掉不可接受。
    """
    if not text or "<" not in text:
        return text
    try:
        def _unwrap(m: re.Match) -> str:
            inner = "\n\n".join(
                seg.strip() for seg in _PSEUDO_PARAM_RE.findall(m.group(0)) if seg.strip()
            )
            return f"\n\n{inner}\n\n" if inner else ""

        return _PSEUDO_CALL_RE.sub(_unwrap, text)
    except Exception:
        return text


# 流式下认出伪调用块「开头」的特征。见 PseudoCallGate。
_PSEUDO_OPEN_RE = re.compile(
    r"<[^<>\n]{0,24}(?:tool_calls|invoke\s+name\s*=)", re.IGNORECASE)

# 攒到多长还没收完就放弃拦截，整段放行。防的是「误判一个普通 `<`
# 导致正文被无限扣住」——宁可漏掉一次拦截，也不能把用户的正文吞了。
_GATE_BUDGET = 60000


class PseudoCallGate:
    """流式下拦截「写成正文的工具调用」。

    `strip_pseudo_tool_calls` 要看到完整块才能匹配，而流式是一个字一个字来的。
    这里做最小的暂存：只有出现疑似开头（`<` + tool_calls/invoke）才开始扣住，
    此前一律直通——**逐字流不受影响**，因为正常正文根本不含这种开头。

    三种收场：
      1. 收全整块 → 摘出 markdown 参数放行，外壳丢弃
      2. 攒过 _GATE_BUDGET → 判定误判，原样整段放行
      3. 流结束（close）→ 块没收完，尽力摘参数；摘不到就原样放行

    ⚠️ 2 和 3 都**倾向于放行**。丢一段正文比露一段乱码严重得多，
    与 ThinkSplitter「没标记就当全是正文」是同一条底线。
    """

    def __init__(self) -> None:
        self._buf = ""
        self._holding = False

    def feed(self, text: str) -> str:
        """返回可以立刻发给用户的部分（可能是空串）。"""
        if not text:
            return ""
        try:
            if not self._holding:
                # 快路径：没见过 `<` 就不可能是伪调用，直接放行。
                if "<" not in text and not self._buf:
                    return text
                combined = self._buf + text
                m = _PSEUDO_OPEN_RE.search(combined)
                if m is None:
                    # 尾部可能是被切断的 `<` 开头，留一小截等下一片。
                    cut = combined.rfind("<")
                    if cut >= 0 and len(combined) - cut <= 24:
                        self._buf = combined[cut:]
                        return combined[:cut]
                    self._buf = ""
                    return combined
                self._holding = True
                self._buf = combined[m.start():]
                return combined[:m.start()]

            self._buf += text
            done = strip_pseudo_tool_calls(self._buf)
            if done != self._buf:          # 整块收全并被摘掉了
                self._buf = ""
                self._holding = False
                return done
            if len(self._buf) > _GATE_BUDGET:
                out, self._buf = self._buf, ""
                self._holding = False
                return out
            return ""
        except Exception:
            out, self._buf = self._buf + text, ""
            self._holding = False
            return out

    def close(self) -> str:
        """流结束，吐出残留。块没收全时尽力摘参数，摘不到就原样放行。"""
        try:
            if not self._buf:
                return ""
            out = self._buf
            self._buf = ""
            self._holding = False
            m = _PSEUDO_OPEN_RE.search(out)
            if m:
                head = out[:m.start()]          # 块**之前**的正文，一个字都不能丢
                blk = out[m.start():]
                segs = [s.strip() for s in _PSEUDO_PARAM_RE.findall(blk) if s.strip()]
                if not segs:
                    # 块被截断、markdown 参数没有闭合标签：取到末尾。
                    tail = _PSEUDO_PARAM_OPEN_RE.search(blk)
                    if tail and tail.group(1).strip():
                        segs = [tail.group(1).strip()]
                if segs:
                    return (head + "\n\n" + "\n\n".join(segs)).strip("\n")
                # 一个参数都摘不到：块里没有正文可救，只丢外壳，保住 head。
                return head
            return out
        except Exception:
            return ""


def split_text(text: str) -> tuple[str, str]:
    """非流式的一次性切分，返回 (正文, 推理)。

    给非流式路径和测试用。内部就是把整段喂给状态机，保证两条路径的
    切分行为**逐字符一致**——两套实现迟早会漂移。
    """
    # ⚠️ preview=False：见 ThinkSplitter.__init__。开着预览会让权威 think
    # 被减成空，推理整段消失。
    sp = ThinkSplitter(preview=False)
    body: list[str] = []
    think: list[str] = []
    for kind, chunk in sp.feed(text) + sp.close():
        (think if kind == "think" else body).append(chunk)
    return "".join(body), "".join(think)
