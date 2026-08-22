"""查看 REQLOG 抓到的请求/响应，按时间轴展开。

配合 src/reqlog.py（服务端设 REQLOG=1 才有日志）。主要用途是看清广场探测
实际发了什么，以及 5s 超时耗在哪一段。

用法：
  uv run python dev/reqlog_view.py                  # 今天，最近 10 条
  uv run python dev/reqlog_view.py -n 30            # 最近 30 条
  uv run python dev/reqlog_view.py -d 2026-08-10    # 指定日期
  uv run python dev/reqlog_view.py --slow 5000      # 只看超过 5s 的（探测红线）
  uv run python dev/reqlog_view.py --probe          # 只看疑似探测请求
  uv run python dev/reqlog_view.py --body           # 打印完整请求体
"""

import argparse
import glob
import json
import os
import sys

LOG_DIR = os.environ.get("REQLOG_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs", "requests")


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.reqlog import looks_like_probe  # 判据与线上共用同一份实现


def load(date: str | None):
    if date:
        files = [os.path.join(LOG_DIR, f"{date}.jsonl")]
    else:
        files = sorted(glob.glob(os.path.join(LOG_DIR, "*.jsonl")))[-1:]
    rows = []
    for f in files:
        if not os.path.exists(f):
            print(f"没有日志文件：{f}", file=sys.stderr)
            continue
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=10, help="显示最近 N 次请求")
    ap.add_argument("-d", "--date", help="日期 YYYY-MM-DD，默认最新一天")
    ap.add_argument("--slow", type=float, help="只看耗时超过 N 毫秒的")
    ap.add_argument("--probe", action="store_true", help="只看疑似探测请求")
    ap.add_argument("--body", action="store_true", help="打印完整请求体")
    args = ap.parse_args()

    rows = load(args.date)
    reqs = {r["rid"]: r for r in rows if r["kind"] == "request"}
    resps = {r["rid"]: r for r in rows if r["kind"] == "response"}

    rids = [r["rid"] for r in rows if r["kind"] == "request"]
    items = []
    for rid in rids:
        rq, rs = reqs.get(rid), resps.get(rid)
        if args.probe and not looks_like_probe(rq.get("body") if rq else None):
            continue
        if args.slow and not (rs and rs.get("elapsed_ms", 0) >= args.slow):
            continue
        items.append((rid, rq, rs))

    if not items:
        print("没有匹配的记录。")
        return

    for rid, rq, rs in items[-args.n:]:
        print("═" * 78)
        probe = " 🔍疑似探测" if looks_like_probe(rq.get("body")) else ""
        print(f"{rq['ts']}  {rq['method']} {rq['path']}  rid={rid}{probe}")
        if rq.get("query"):
            print(f"  query: {rq['query']}")
        print(f"  来源: {rq.get('client')}  UA: {rq.get('headers', {}).get('user-agent', '-')}")
        body = rq.get("body")
        text = json.dumps(body, ensure_ascii=False, indent=2 if args.body else None)
        print(f"  请求体({rq.get('body_bytes')}B): {text if args.body else text[:220]}")

        if not rs:
            print("  ⚠️ 没有对应的响应记录（服务可能崩了或仍在处理）")
            continue

        total = rs.get("elapsed_ms", 0)
        flag = "  ❌ 超过探测 5s 红线" if total > 5000 else ""
        print(f"  响应: HTTP {rs['status']}  流式={rs['streaming']}  总耗时={total}ms{flag}")
        if rs.get("first_frame_ms") is not None:
            print(f"        首帧={rs['first_frame_ms']}ms  帧数={rs.get('frame_count')}")

        prev = 0.0
        events = [("mark", m["t_ms"], m) for m in rs.get("marks", [])]
        events += [("frame", f["t_ms"], f) for f in rs.get("frames", [])]
        events.sort(key=lambda x: x[1])
        for kind, t, obj in events:
            gap = t - prev
            bar = "█" * min(int(gap / 100), 40)  # 每 100ms 一格，直观看出耗时大头
            if kind == "mark":
                extra = {k: v for k, v in obj.items() if k not in ("t_ms", "name")}
                label = f"{obj['name']} {extra if extra else ''}"
            else:
                label = f"[帧] {obj['preview'][:70]}"
            print(f"    {t:>9.1f}ms (+{gap:>7.1f}) {bar:<41}{label}")
            prev = t

        if rs.get("error"):
            print(f"  错误: {rs['error'][:300]}")
        if rs.get("body") and args.body:
            print(f"  响应体: {rs['body'][:500]}")

    # 汇总：探测最关心的是耗时分布，不是单次
    durs = [rs.get("elapsed_ms", 0) for _, _, rs in items if rs]
    if len(durs) > 1:
        durs_sorted = sorted(durs)
        over = sum(1 for d in durs if d > 5000)
        print("═" * 78)
        print(f"共 {len(durs)} 次：最快 {min(durs):.0f}ms / 中位 "
              f"{durs_sorted[len(durs_sorted) // 2]:.0f}ms / 最慢 {max(durs):.0f}ms"
              f"　超 5s：{over} 次")


if __name__ == "__main__":
    main()
