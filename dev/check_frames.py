"""验证 SSE 帧序：stop 帧之前最后一个实质帧必须是 content。

为什么需要这个脚本：前端判断「深度思考」是否结束，靠的是**最后收到的是不是
正文帧**，而不只是 finish_reason。收尾路径若只发 reasoning 就结束（预算耗尽、
收尾调用超时、收尾返回空 content 三种情况），协议上完全合规——stop 帧与
[DONE] 都发了——但前端会一直转圈。实测 d1c13bde：正文在 t≈233s 发完，
之后到 t=782s 的 549 秒全是 reasoning 与心跳。

用法（默认打本地）：

    uv run python dev/check_frames.py                 # 正常对话 + 预算耗尽两个用例
    uv run python dev/check_frames.py --budget 0.5    # 只跑强制预算耗尽
    uv run python dev/check_frames.py --base http://203.0.113.10:8000 -k sk-xxx

⚠️ --budget 通过环境变量影响的是**本进程内起的 app**，只对默认的进程内模式
生效；打远端服务器时改不了那边的预算，见 --help 里的说明。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

# 从 dev/ 直接跑时项目根不在 sys.path（同 dev/reqlog_view.py 的做法）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ⚠️ 必须在 import src.app 之前设好——REQUEST_BUDGET 在模块导入时读取一次。
_pre = argparse.ArgumentParser(add_help=False)
_pre.add_argument("--budget", type=float)
_known, _ = _pre.parse_known_args()
if _known.budget is not None:
    os.environ["REQUEST_BUDGET"] = str(_known.budget)
os.environ.setdefault("AGENT_API_KEY", "sk-test")


def parse_frames(text: str) -> list[tuple[str, str]]:
    """把 SSE 原文拆成 [(kind, preview), ...]。kind ∈ role/reasoning/content/stop/error/DONE"""
    out: list[tuple[str, str]] = []
    for line in text.splitlines():
        if line.startswith(": "):          # 心跳注释行，不算实质帧
            out.append(("keepalive", ""))
            continue
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if payload == "[DONE]":
            out.append(("DONE", ""))
            continue
        try:
            d = json.loads(payload)
        except Exception:
            continue
        if "error" in d:
            out.append(("error", str(d)[:80]))
            continue
        ch = (d.get("choices") or [{}])[0]
        delta = ch.get("delta") or {}
        if "role" in delta:
            out.append(("role", ""))
        elif "reasoning" in delta:
            out.append(("reasoning", str(delta["reasoning"])[:40].replace("\n", "⏎")))
        elif "content" in delta:
            out.append(("content", str(delta["content"])[:40].replace("\n", "⏎")))
        elif ch.get("finish_reason"):
            out.append(("stop", ch["finish_reason"]))
    return out


def verdict(frames: list[tuple[str, str]]) -> tuple[bool, str]:
    """核心断言：stop 帧之前，最后一个 content/reasoning 帧必须是 content。"""
    kinds = [k for k, _ in frames]
    if "stop" not in kinds:
        return False, "没有 stop 帧（协议不合规）"
    before = [k for k in kinds[: kinds.index("stop")] if k in ("content", "reasoning")]
    if not before:
        return False, "stop 之前一个正文/思考帧都没有"
    if before[-1] != "content":
        return False, f"stop 前最后一个实质帧是 {before[-1]} —— 前端会一直转圈"
    return True, "stop 前最后一个实质帧是 content"


def run_case(client, name: str, body: dict, key: str) -> bool:
    r = client.post("/v1/chat/completions", json=body,
                    headers={"Authorization": f"Bearer {key}"})
    frames = parse_frames(r.text)
    ok, why = verdict(frames)
    kinds = [k for k, _ in frames]
    # 折叠连续同类帧，避免几百个 content 刷屏
    squashed: list[str] = []
    for k in kinds:
        if squashed and squashed[-1].split("×")[0] == k:
            n = int(squashed[-1].split("×")[1]) if "×" in squashed[-1] else 1
            squashed[-1] = f"{k}×{n + 1}"
        else:
            squashed.append(k)
    print(f"\n--- {name}")
    print("   帧序:", " → ".join(squashed))
    for k, v in frames:
        if k == "content" and v:
            print(f"   content: {v}")
    print(f"   {'✅' if ok else '❌'} {why}")
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--budget", type=float,
                    help="强制 REQUEST_BUDGET 秒（仅进程内模式有效，远端改不了）")
    ap.add_argument("--base", help="打远端服务（如 http://203.0.113.10:8000）")
    ap.add_argument("-k", "--key", default=os.environ.get("AGENT_API_KEY", "sk-test"))
    args = ap.parse_args()

    if args.base:
        import httpx
        client = httpx.Client(base_url=args.base.rstrip("/"), timeout=900)
        print(f"[目标] 远端 {args.base}")
        print("⚠️ 远端的 REQUEST_BUDGET 由服务端决定，--budget 在此无效；"
              "要复现预算耗尽需在服务端调小后重启。")
    else:
        from fastapi.testclient import TestClient
        from src import app as APP
        client = TestClient(APP.app)
        print(f"[目标] 进程内 app，REQUEST_BUDGET={os.environ.get('REQUEST_BUDGET', '默认')}")

    ask = ("帮我写一篇电催化 CO2 还原方向的论文引言，"
           "催化剂是 Ag 单原子锚定在 Cu2O 衍生多孔铜上，目标产物乙烯，"
           "峰值 FE 68.3% @ -1.05 V vs RHE，写完生成 docx")
    results = [run_case(client, "对话（含工具轮）", {
        "stream": True, "messages": [{"role": "user", "content": ask}]}, args.key)]

    # 探测快速路径不该被这次改动影响
    results.append(run_case(client, "探测快速路径（回归）", {
        "stream": True, "max_tokens": 1,
        "messages": [{"role": "user", "content": "你好"}]}, args.key))

    print("\n" + "=" * 60)
    print("全部通过 ✅" if all(results) else "存在失败用例 ❌")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
