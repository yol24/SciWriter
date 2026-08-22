"""端到端验思考/正文分流：推理进 reasoning 区，正文只留给用户看的内容。

跑法（先起服务）：
    uv run uvicorn src.app:app --port 8077
    uv run python dev/check_think_e2e.py                 # 默认 deepseek（双通道）
    E2E_MODEL=glm uv run python dev/check_think_e2e.py   # 单通道（标记流派）

⚠️ **这个脚本必须真调上游**。ThinkSplitter 的单元测试（check_thinksplit.py）
只能证明「模型写了标记就切得对」，证明不了「模型真的会写标记」——后者是
提示词的事，只有实跑才知道。**初版用 `<thinking>` 标签就是栽在这里**：
单元测试全绿，实跑发现上游根本不打标签。两个脚本各管一半，都要跑。

⚠️ **两种上游的分流机制不同，但判据同一套**，所以换 profile 后要重跑：
  - deepseek 思考模式 → 推理走 `reasoning_content`（双通道，协议保证分离），
    模型**不写**标记，服务端用 PassthroughSplitter 不做切分
  - glm 等           → 推理和正文挤在一条 content 流里，只能靠模型写 MARKER，
    服务端用 ThinkSplitter 边收边切
下面每条判定在两种模式下都必须过，失败时先看 model= 那行确定走的哪条路。

判据：
  1. 正文里**不能出现** `<thinking>` 字面量（切分漏了）
  2. 正文里**不能出现**判定类措辞（「闸门」「信息齐备」等）——这正是
     截图里漏进正文的那类话。失败时看漏词位置：在开头 = 模型没写标记
     （改提示词），在中段 = 切分漏了（改 thinksplit）
  3. reasoning 区**要有**模型自己写的话，不能只有 `▸ 工具` 摘要
     （否则说明模型压根没写标记，整条链路没生效）
  4. 正文**必须分多帧到达**——⚠️ 这条只能看帧的形态，看不出来自最终文本：
     整段一次性发和逐字发拼出的字符串**完全一样**。原来正文进 round_buf
     等整轮结束才发，用户看到的就是静默几十秒后整段刷出
"""
import json
import os
import sys
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
load_dotenv()

from src.thinksplit import MARKER  # noqa: E402 —— 必须在 sys.path 之后

BASE = os.getenv("E2E_BASE", "http://127.0.0.1:8077")
KEY = os.getenv("AGENT_API_KEY", "")
# ⚠️ 两种上游的分流机制**完全不同**，但对外可观测的判据是同一套，所以同一个
# 脚本两边都要跑：
#   deepseek（默认）→ 双通道，推理走 reasoning_content，模型不写标记
#   glm / qwen 等   → 单通道，靠模型自己写 MARKER 划界
# 换 profile 只改这个变量：`E2E_MODEL=glm uv run python dev/check_think_e2e.py`
MODEL = os.getenv("E2E_MODEL", "deepseek")

# 复现截图里的场景：给了 CO2RR 素材，但**没说怎么组织**——按闸门二应当先出
# 大纲并停下，而「闸门一通过…所以过闸门二」那句推理正是漏进正文的那句。
PROMPT = (
    "帮我写一篇论文的引言。体系是 Cu2O 衍生的铜催化剂用于电催化 CO2 还原制乙烯，"
    "在 flow cell 里 -1.1 V vs RHE 下乙烯法拉第效率 62%，电流密度 300 mA cm-2，"
    "稳定性测了 50 小时。本文的增量是通过氧化物衍生形成的晶界提升了 C-C 偶联。"
    "机理证据有 in-situ Raman 和 operando XAS。稿件投英文期刊。"
)


def main() -> int:
    body = {
        "model": MODEL,
        "stream": True,
        "messages": [{"role": "user", "content": PROMPT}],
    }
    content, reasoning = [], []
    # 记每个 content 帧的到达时刻与大小：验「逐字流」不能只看最终文本，
    # 整段一次性发和逐字发**拼出来的字符串完全一样**，只有帧的形态能区分。
    t0 = time.perf_counter()
    content_frames: list[tuple[float, int]] = []
    # 思考区同样要记帧形态。⚠️ 上一版只记了 content，于是「思考区憋到标记
    # 才整段刷出」这个 bug 全绿蒙混过关——因为 "".join() 的结果与逐字流一样。
    reasoning_frames: list[tuple[float, int]] = []
    print(f"→ POST {BASE}/v1/chat/completions（真调上游，可能要 1~3 分钟）\n")
    with httpx.Client(timeout=900) as c, c.stream("POST", f"{BASE}/v1/chat/completions",
                  headers={"Authorization": f"Bearer {KEY}"}, json=body) as r:
        if r.status_code != 200:
            print(f"HTTP {r.status_code}: {r.read()[:300]!r}")
            return 1
        for line in r.iter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                d = json.loads(data)["choices"][0].get("delta") or {}
            except Exception:  # noqa: BLE001,S112 —— 心跳/注释行，跳过即可
                continue
            if d.get("content"):
                content.append(d["content"])
                content_frames.append((time.perf_counter() - t0, len(d["content"])))
            if d.get("reasoning"):
                reasoning.append(d["reasoning"])
                reasoning_frames.append((time.perf_counter() - t0, len(d["reasoning"])))

    body_text, think_text = "".join(content), "".join(reasoning)

    print("=" * 70)
    print("【思考区 reasoning】")
    print(think_text[:1200] or "（空）")
    print("=" * 70)
    print("【正文区 content】")
    print(body_text[:1200] or "（空）")
    print("=" * 70)

    failed = 0

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal failed
        print(f"  {'ok  ' if ok else 'FAIL'} {name}{('  ← ' + detail) if detail and not ok else ''}")
        if not ok:
            failed += 1

    print(f"\n判定（model={MODEL}）：")
    check("正文无 <thinking> 字面量", "<thinking>" not in body_text and "</thinking>" not in body_text)
    check("思考区无 <thinking> 字面量", "<thinking>" not in think_text)
    # 标记字面量在两种模式下都不该出现在正文里：单通道要被 ThinkSplitter 吃掉，
    # 双通道要被 PassthroughSplitter 按字面量删掉（模型偶尔会照抄）。
    check("正文无分隔标记字面量", MARKER not in body_text,
          "标记漏进正文 —— 切分器没吃掉它")

    leaked = [w for w in ("闸门", "信息齐备", "可以动笔", "过闸门二") if w in body_text]
    # 失败时把上下文打出来：漏词在**正文开头**说明模型没写标记（提示词的锅），
    # 在正文中段说明是切分漏了（thinksplit 的锅）——两者修法完全不同。
    ctx = ""
    if leaked:
        at = body_text.find(leaked[0])
        ctx = f"漏出：{leaked}，首次出现在第 {at} 字符：…{body_text[max(0, at - 40):at + 60]!r}…"
    check("正文无判定类措辞", not leaked, ctx)

    # 模型自己写的话 = 去掉工具摘要行（▸ / ↳ 开头）后还剩内容。
    # ⚠️ 两种模式下这条为空的**原因不同**，修法也不同：
    #   双通道 → 上游没回 reasoning_content（thinking 参数没生效？查 profiles.json）
    #   单通道 → 模型没写 MARKER（提示词的锅，见 thinksplit 模块文档）
    own = "\n".join(ln for ln in think_text.splitlines()
                    if ln.strip() and not ln.lstrip().startswith(("▸", "↳")))
    check("思考区有模型自己写的话（分流生效）", len(own.strip()) > 20,
          f"只有工具摘要（own={len(own.strip())} 字符）—— "
          f"双通道查 thinking 参数是否生效，单通道查模型有没有写标记")
    check("正文非空", len(body_text.strip()) > 50)

    # ⚠️ 这条是「一段一段蹦出来」那个问题的验收判据。
    # 一帧 = 整段一次性发（回归）；多帧 = 真的在逐字流。
    n = len(content_frames)
    biggest = max((sz for _, sz in content_frames), default=0)
    check(f"正文分多帧到达（{n} 帧，最大单帧 {biggest} 字符）", n > 5,
          f"只有 {n} 帧 —— 正文仍是整段发，逐字流没生效")
    if content_frames:
        first, last = content_frames[0][0], content_frames[-1][0]
        print(f"       首帧 {first:.1f}s → 末帧 {last:.1f}s"
              f"，跨度 {last - first:.1f}s，共 {n} 帧 / {len(body_text)} 字符")

    # ⚠️ 思考区的同款判据。改前这里恒为 1 帧（_pre 憋到标记才整段吐），
    # 表现为「思考完一坨蹦出来」，而正文那边早已逐字流——两边观感割裂。
    # 排除工具摘要帧（▸/↳ 开头）：那些本来就是整条发的，混进来会让这条恒绿。
    own_frames = [(t, sz) for (t, sz), txt in zip(reasoning_frames, reasoning)
                  if not txt.lstrip().startswith(("▸", "↳"))]
    rn = len(own_frames)
    rbig = max((sz for _, sz in own_frames), default=0)
    check(f"思考区分多帧到达（{rn} 帧，最大单帧 {rbig} 字符）", rn > 5,
          f"只有 {rn} 帧 —— 推理仍是整段发（_pre 没吐 think_preview？）")
    if own_frames:
        rf, rl = own_frames[0][0], own_frames[-1][0]
        print(f"       首帧 {rf:.1f}s → 末帧 {rl:.1f}s，跨度 {rl - rf:.1f}s，共 {rn} 帧")

    print()
    if failed:
        print(f"✗ {failed} 项失败")
        return 1
    print("✓ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
