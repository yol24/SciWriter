"""验 ThinkSplitter：标签被任意切碎时，切分结果必须与一次性喂入完全一致。

跑法：uv run python dev/check_thinksplit.py

重点验三件事：
1. **无标签时逐字符不变** —— 模型不听话是常态，这条是容错底线
2. **标签被拆在两个 delta 里**仍能识别 —— 上游按 token 切，`<think` + `ing>`
   是真实会发生的（这正是不能用「整段收完再正则」的原因之一）
3. **逐字符喂 == 整段喂** —— 用穷举切分点验，避免状态机在某个边界丢字
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.thinksplit import _PREVIEW_BUDGET, MARKER, ThinkSplitter, split_text

FAILED = 0


def check(name: str, got, want) -> None:
    global FAILED
    if got == want:
        print(f"  ok   {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}\n       got  {got!r}\n       want {want!r}")


def feed_in_chunks(text: str, size: int) -> tuple[str, str]:
    """按固定大小切片喂入，返回 (body, think)。

    ⚠️ think_preview **算进 think**，与 app.py 的分流保持一致（两者都进
    reasoning 通道）。不能丢弃：预览发出后 `_previewed` 会把随后的权威
    think 减掉，丢弃就等于推理凭空消失，本函数会误报「流式丢字」。

    这样与 `split_text`（preview=False）比较才有意义——两条路径的**用户可见
    结果**必须一致：正文一字不差，推理一字不差，且都不重复。
    """
    sp = ThinkSplitter()
    body, think = [], []
    for i in range(0, len(text), size):
        for kind, chunk in sp.feed(text[i:i + size]):
            if kind == "think_retract":
                think.clear()  # 预览被撤回：那段其实是正文，随后会以 body 补出
                continue
            (think if kind in ("think", "think_preview") else body).append(chunk)
    for kind, chunk in sp.close():
        if kind == "think_retract":
            think.clear()
            continue
        (think if kind in ("think", "think_preview") else body).append(chunk)
    return "".join(body), "".join(think)


print("\n[1] 无标签 → 全是正文，逐字符不变")
for s in ["普通回答", "带 < 小于号 和 a<b 的正文", "", "<", "<div>不是我们的标签</div>"]:
    check(f"{s[:20]!r}", split_text(s), (s, ""))

print("\n[1b] MARKER 模式（实际生效的那条路径，见 thinksplit.MARKER 注释）")
check(
    "标记前算推理、标记后算正文",
    split_text(f"闸门一通过，信息齐备。{MARKER}\n一、引言大纲"),
    ("\n一、引言大纲", "闸门一通过，信息齐备。"),
)
check(
    "⚠️ 无标记 → 整段当正文（容错底线，退回改动前行为）",
    split_text("模型没按格式写的一整段回答"),
    ("模型没按格式写的一整段回答", ""),
)
check(
    "标记在开头 → 推理为空，全是正文",
    split_text(f"{MARKER}正文"),
    ("正文", ""),
)
check(
    "正文里的【方括号】不误触发",
    split_text("见【表 1】所示，【注】此处从略"),
    ("见【表 1】所示，【注】此处从略", ""),
)

print("\n[2] 基本切分")
check(
    "推理在前正文在后",
    split_text("<thinking>闸门一通过。</thinking>一、引言大纲"),
    ("一、引言大纲", "闸门一通过。"),
)
check(
    "正文里夹一段推理",
    split_text("前文<thinking>推理</thinking>后文"),
    ("前文后文", "推理"),
)
check(
    "多段推理",
    split_text("<thinking>A</thinking>正文1<thinking>B</thinking>正文2"),
    ("正文1正文2", "AB"),
)

print("\n[3] 未闭合 / 畸形标签的容错")
check(
    "开标签未闭合 → 剩余全算推理，不丢字",
    split_text("<thinking>写到一半就被截断"),
    ("", "写到一半就被截断"),
)
# 孤立闭标签（前面没开标签）是 glm 的常态：原生思考链被上游吞掉、只漏出
# 一个 `</think>`。此时闭标签之前的内容就是推理——靠 _pre 缓冲救回来。
check(
    "只有闭标签 → 之前的算推理（_pre 救回）",
    split_text("孤立推理</thinking>正文"),
    ("正文", "孤立推理"),
)
check(
    "⚠️ glm 实测形态：正文开头孤零零一个 </think>（不带 ing）",
    split_text("</think>我按你提供的内容整理了一版信息卡"),
    ("我按你提供的内容整理了一版信息卡", ""),
)
check(
    "短标签成对",
    split_text("<think>推理</think>正文"),
    ("正文", "推理"),
)
# ⚠️ 顺序：已定性的内容必须立刻发，不能等 close()。曾因 _pre 迟发导致
# `前文<thinking>推理</thinking>后文` 切成 `后文前文`。
check(
    "开标签前的正文不被延后（防乱序）",
    split_text("前文<thinking>推理</thinking>后文"),
    ("前文后文", "推理"),
)
check(
    "漏写闭标签又开一个 → 认下新标签",
    split_text("<thinking>A<thinking>B</thinking>正文"),
    ("正文", "AB"),
)

print("\n[4] 标签被任意切碎（穷举每个切分点）")
cases = [
    "<thinking>闸门一通过，信息齐备。</thinking>一、引言大纲\n\n1. 研究背景",
    "先说一句<thinking>内部推理</thinking>再给正文",
    "<thinking>只有推理</thinking>",
    "正文里有 a<b 和 <thinking>推理</thinking> 混排",
    # MARKER 模式：标记本身有 13 个字符，被切碎的概率比标签更高
    f"判定：闸门一已过，可以动笔。{MARKER}\n\n## 引言大纲\n\n第一段：背景",
    f"推理{MARKER}正文",
    f"见【表 1】不触发，{MARKER}之后是正文",
]
for text in cases:
    want = split_text(text)
    label = text[:24].replace("\n", "⏎")
    # 穷举「切成两片」的所有位置
    bad_split = None
    for i in range(len(text) + 1):
        sp = ThinkSplitter()
        body, think = [], []
        for piece in (text[:i], text[i:]):
            for kind, chunk in sp.feed(piece):
                if kind == "think_retract":
                    think.clear()
                    continue
                (think if kind in ("think", "think_preview") else body).append(chunk)
        for kind, chunk in sp.close():
            if kind == "think_retract":
                think.clear()
                continue
            (think if kind in ("think", "think_preview") else body).append(chunk)
        if ("".join(body), "".join(think)) != want:
            bad_split = i
            break
    check(f"{label!r} 两片穷举", bad_split, None)
    # 逐字符 + 固定块大小
    for size in (1, 2, 3, 5, 7):
        check(f"{label!r} 块大小={size}", feed_in_chunks(text, size), want)

print("\n[5] 关键不变量：body + think 的字符总数不多不少")
for text in cases + ["<thinking>A</thinking>", "无标签文本", "尾巴是个<"]:
    body, think = split_text(text)
    # 去掉标签后，剩余字符必须全部出现在 body+think 里
    stripped = (text.replace("<thinking>", "").replace("</thinking>", "")
                    .replace(MARKER, ""))
    check(f"{text[:20]!r} 不丢字", len(body) + len(think), len(stripped))

print("\n[6] seen_marker：标记之后的正文必须能**立刻发**（不再整段憋到最后）")
# 这一条验的是「一段一段蹦出来」那个问题的修法：app.py 的 on_round_delta 靠
# kind + seen_marker 决定 body 片段能不能当场 await on_delta。
# 判据是**逐字喂入时，标记之后的每一片都当场可发**——只要有一片被判成
# 「暂存」，用户那边就会看到卡顿。


def simulate_round(text: str, chunk: int = 1) -> tuple[list[str], list[str], list[str]]:
    """模拟 app.py 的 on_round_delta，返回 (立刻发的正文, 暂存的正文, 推理)。

    ⚠️ 必须与 app.py 的分流**逐分支一致**，否则这个脚本验的是另一套逻辑。
    think 与 think_preview 都进思考区（`live_think`），只有 body 分正文。
    """
    sp = ThinkSplitter()
    live, held, think = [], [], []
    for i in range(0, len(text), chunk):
        for kind, ch in sp.feed(text[i:i + chunk]):
            if kind == "think_retract":
                think.clear()
            elif kind in ("think", "think_preview"):
                think.append(ch)
            elif sp.seen_marker:
                live.append(ch)
            else:
                held.append(ch)
    for kind, ch in sp.close():
        if kind == "think_retract":
            think.clear()
        else:
            (think if kind in ("think", "think_preview") else held).append(ch)
    return live, held, think


body_text = "## 引言大纲\n\n第一段：背景与动机。"
live, held, think = simulate_round(f"判定：信息齐备，可以动笔。{MARKER}{body_text}")
check("标记后的正文全部即时流出", "".join(live), body_text)
check("标记后的正文无暂存残留", "".join(held), "")
check("标记前的推理进思考区", "".join(think), "判定：信息齐备，可以动笔。")

# ⚠️ 无标记时正文**必须**全部走暂存路径：权威定性未定，当正文发早了可能
# 发错通道。这是容错底线（close() 会把它们当正文吐出），不是缺陷。
_no_marker = "模型没写标记的一整段回答"
live, held, think = simulate_round(_no_marker)
check("无标记 → 正文一个字都不即时发（容错底线）", "".join(live), "")
check("无标记 → 正文经 close() 全额补出", "".join(held), _no_marker)
# ⚠️ 无标记时预览押错了：同一段话马上要以正文再发一遍。close() 必须发
# think_retract，能接住的调用方（本函数、dev 脚本）思考区应清空。
#
# 这条曾经断言的是**相反**的结果（「思考区留冗余副本，刻意接受」）。
# 那个假设成立的前提是「_pre 那段是推理，而推理很短」——模型完全不写标记时
# 前提不成立，整篇正文都在 _pre 里，线上表现为思考过程与正文逐字相同
# （2026-08-22，co2rr 引言，2000 字刷两遍）。见 thinksplit「预览必须有预算」。
check("无标记 → 预览被撤回，思考区不留正文副本", "".join(think), "")
check("无标记 → 正文仍一字不少（容错底线未动）", "".join(held), _no_marker)

# ⚠️ SSE 撤不回来，所以状态机还有第二道防线：预览预算。即使调用方忽略
# retract（app.py 就是），思考区最多也只留 _PREVIEW_BUDGET 个字符，
# 而不是整篇全文。这条直接验预算生效，不依赖 retract 被接住。
_long = "模型没写标记的一整段回答。" * 200
_sp_b = ThinkSplitter()
_prev = "".join(
    ch
    for kind, ch in (_sp_b.feed(_long) + _sp_b.close())
    if kind == "think_preview"
)
check("无标记 → 预览不超预算（忽略 retract 时的兜底）",
      len(_prev), _PREVIEW_BUDGET)
check("⚠️ 预算不影响正文", split_text(_long), (_long, ""))

# 孤立 </think> 也应打开即时流（glm 常态）
live, held, _ = simulate_round("</think>正文开头")
check("孤立 </think> 之后即时流", "".join(live), "正文开头")

print("\n[7] 思考区也必须逐字流（修「思考完一坨蹦出来」）")
# ⚠️ 这一条**只能看帧的形态，不能看拼出来的文本**：整段发一帧和逐字发 N 帧，
# "".join() 的结果完全一样。同类教训见 CLAUDE.md「XML 断言不足以验收渲染效果」
# ——上一版正是因为只断言文本内容，让「思考区憋到标记才整段刷出」全绿蒙混过关。


def think_frames(text: str, chunk: int = 1) -> list[str]:
    """逐字喂入，返回**思考区收到的帧序列**（不是拼接后的文本）。"""
    sp = ThinkSplitter()
    frames = []
    for i in range(0, len(text), chunk):
        for kind, ch in sp.feed(text[i:i + chunk]):
            if kind == "think_retract":
                frames.clear()
            elif kind in ("think", "think_preview"):
                frames.append(ch)
    for kind, ch in sp.close():
        if kind == "think_retract":
            frames.clear()
        elif kind in ("think", "think_preview"):
            frames.append(ch)
    return frames


_think_text = "判定：闸门一已过，信息齐备，可以动笔。先列大纲再展开。"
_frames = think_frames(f"{_think_text}{MARKER}## 引言大纲")
check("思考区帧数 > 5（逐字流，不是一坨）", len(_frames) > 5, True)
check("思考区最大单帧 ≤ 5 字符", max(len(f) for f in _frames) <= 5, True)
check("思考区内容完整且不重复", "".join(_frames), _think_text)

print()
if FAILED:
    print(f"✗ {FAILED} 项失败")
    sys.exit(1)
print("✓ 全部通过")
