"""Benchmark MyAgent's first meaningful feedback latency across model profiles.

The benchmark calls MyAgent's OpenAI-compatible streaming endpoint instead of
calling the upstream model directly.  It therefore measures the latency users
actually experience, including MyAgent prompt construction, tool definitions,
model routing, function-calling decisions, and SSE forwarding.

Examples
--------
Run all configured profiles and all four scenarios twice::

    uv run python dev/benchmark_first_feedback.py --repeats 2

Run selected profiles against a remote deployment::

    uv run python dev/benchmark_first_feedback.py \
      --base http://203.0.113.10:8000/v1 --key sk-xxx \
      --models glm qwen kimi --repeats 3

Only inspect the test design::

    uv run python dev/benchmark_first_feedback.py --dry-run

The API key is read from AGENT_KEY or AGENT_API_KEY and is never written to the
result files.  By default the client consumes the complete response after the
first sentence has been timed.  This avoids leaving detached agent tasks running
on the server after an early client disconnect.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent.parent
PROFILES_FILE = ROOT / "profiles.json"

# Chinese and English sentence endings.  Newline matters for MyAgent reasoning
# frames: progress messages are deliberately emitted as one human-readable line.
SENTENCE_END_RE = re.compile(r"[。！？!?；;\n]")


SCENARIOS: dict[str, dict[str, str]] = {
    "daily_chat": {
        "name": "日常对话",
        "purpose": "普通中文交流，不要求检索或写作工具，观察基础对话的首句等待。",
        "prompt": (
            "我今天下午有两小时空闲，想在锻炼、阅读和处理邮件之间做安排。"
            "请给我一个简洁、现实的时间分配建议，并先说最重要的一条原则。"
        ),
    },
    "academic_search": {
        "name": "学术检索",
        "purpose": "要求真实文献检索，观察模型决定调用检索工具时的第一条进度反馈。",
        "prompt": (
            "请检索2023年至今关于铜基催化剂电催化CO₂还原生成C₂+产物的代表性论文，"
            "重点关注结构重构与选择性的关系。先说明你准备采用的检索范围，然后开始检索；"
            "最终只需列出3篇最相关文献。"
        ),
    },
    "academic_writing": {
        "name": "学术写作",
        "purpose": "给出完整写作事实，观察写作闸门与正文生成链路的第一句反馈。",
        "prompt": (
            "请按“研究背景—现有缺口—本文方法—主要贡献”的顺序，写一段约300字的中文论文引言。"
            "研究对象是锡基催化剂电催化CO₂还原制甲酸；现有工作在工业电流密度下稳定性不足；"
            "本文增量是构建疏水微环境以抑制析氢；核心结果为在300 mA cm⁻²下甲酸法拉第效率92%，"
            "稳定运行100小时；证据包括原位拉曼、接触角、同位素实验和DFT；"
            "对照为未修饰锡催化剂；目标体裁是中文学术论文引言，不需要生成文件。"
        ),
    },
    "literature_polish": {
        "name": "文献润色",
        "purpose": "提供短篇英文原文，观察润色任务进入校订流程时的第一句反馈。",
        "prompt": (
            "请润色下面这段英文论文文字，使其符合材料化学期刊风格。保留原意、数值和引用标记，"
            "不要新增事实，直接给出润色后的英文，并用一句中文说明最主要的修改。\n\n"
            "The catalyst show a high selectivity for formate at 300 mA cm-2, and the Faradaic efficiency "
            "can reach 92%. This result may be caused by the hydrophobic environment which suppress the "
            "hydrogen evolution reaction [12]."
        ),
    },
}


@dataclass
class RunResult:
    run_id: int
    repeat: int
    scenario: str
    scenario_name: str
    profile: str
    upstream_model: str
    started_at: str
    http_status: int | None = None
    headers_ms: float | None = None
    first_frame_ms: float | None = None
    first_visible_ms: float | None = None
    first_sentence_ms: float | None = None
    first_content_ms: float | None = None
    total_ms: float | None = None
    first_feedback_type: str | None = None
    first_sentence: str = ""
    completed: bool = False
    error: str = ""


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    env_file = ROOT / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)


def normalize_base(base: str) -> str:
    base = base.rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


def load_profiles() -> dict[str, str]:
    data = json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
    return {
        str(item["name"]): str(item.get("model") or item["name"])
        for item in data.get("profiles", [])
        if isinstance(item, dict) and item.get("name")
    }


def discover_profiles(session: requests.Session, base: str, key: str, timeout: float) -> list[str]:
    response = session.get(
        f"{base}/models",
        headers={"Authorization": f"Bearer {key}"},
        timeout=(15, timeout),
    )
    response.raise_for_status()
    return [str(item["id"]) for item in response.json().get("data", []) if item.get("id")]


def first_sentence(text: str) -> str | None:
    # Some reasoning streams start with one or more bare newlines.  A newline
    # is a valid end marker only after visible text; counting an empty line as
    # the "first sentence" systematically under-reports tool-oriented models.
    visible = text.lstrip()
    if not visible:
        return None
    match = SENTENCE_END_RE.search(visible)
    if not match:
        return None
    sentence = visible[: match.end()].strip()
    return sentence or None


def _round_ms(start: float, now: float | None = None) -> float:
    return round(((now if now is not None else time.perf_counter()) - start) * 1000, 1)


def run_once(
    session: requests.Session,
    *,
    run_id: int,
    repeat: int,
    scenario_key: str,
    profile: str,
    upstream_model: str,
    base: str,
    key: str,
    timeout: float,
    stop_after_first_sentence: bool,
) -> RunResult:
    scenario = SCENARIOS[scenario_key]
    result = RunResult(
        run_id=run_id,
        repeat=repeat,
        scenario=scenario_key,
        scenario_name=scenario["name"],
        profile=profile,
        upstream_model=upstream_model,
        started_at=datetime.now(UTC).astimezone().isoformat(timespec="seconds"),
    )
    payload = {
        "model": profile,
        "stream": True,
        "messages": [{"role": "user", "content": scenario["prompt"]}],
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    started = time.perf_counter()
    visible_buffer = ""

    try:
        with session.post(
            f"{base}/chat/completions",
            headers=headers,
            json=payload,
            stream=True,
            timeout=(15, timeout),
        ) as response:
            result.headers_ms = _round_ms(started)
            result.http_status = response.status_code
            if response.status_code != 200:
                result.error = f"HTTP {response.status_code}: {response.text[:300]}"
                result.total_ms = _round_ms(started)
                return result

            # chunk_size=1 prevents requests from buffering several short SSE
            # frames before exposing them to the benchmark clock.
            for raw_line in response.iter_lines(decode_unicode=True, chunk_size=1):
                if not raw_line or raw_line.startswith(":") or not raw_line.startswith("data:"):
                    continue
                now = time.perf_counter()
                if result.first_frame_ms is None:
                    result.first_frame_ms = _round_ms(started, now)
                data = raw_line[5:].strip()
                if data == "[DONE]":
                    result.completed = True
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if chunk.get("error"):
                    result.error = json.dumps(chunk["error"], ensure_ascii=False)[:500]
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                for feedback_type in ("reasoning", "content"):
                    piece = delta.get(feedback_type)
                    if not isinstance(piece, str) or not piece:
                        continue
                    if result.first_visible_ms is None:
                        result.first_visible_ms = _round_ms(started, now)
                        result.first_feedback_type = feedback_type
                    if feedback_type == "content" and result.first_content_ms is None:
                        result.first_content_ms = _round_ms(started, now)
                    if result.first_sentence_ms is None:
                        visible_buffer += piece
                        sentence = first_sentence(visible_buffer)
                        if sentence is not None:
                            result.first_sentence_ms = _round_ms(started, now)
                            result.first_sentence = sentence[:500]
                            if stop_after_first_sentence:
                                result.total_ms = _round_ms(started, now)
                                return result

            if result.first_sentence_ms is None and visible_buffer.strip():
                # A short answer without terminal punctuation still counts once
                # the stream has completed.
                result.first_sentence_ms = _round_ms(started)
                result.first_sentence = visible_buffer.strip()[:500]
            result.total_ms = _round_ms(started)
    except requests.RequestException as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        result.total_ms = _round_ms(started)
    except Exception as exc:  # noqa: BLE001 - one bad model must not abort the matrix
        result.error = f"{type(exc).__name__}: {exc}"
        result.total_ms = _round_ms(started)
    return result


def percentile(values: list[float], q: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lower = int(pos)
    upper = min(lower + 1, len(ordered) - 1)
    weight = pos - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def summarize(records: Iterable[RunResult]) -> dict[str, Any]:
    rows = list(records)
    grouped: dict[tuple[str, str], list[RunResult]] = defaultdict(list)
    for row in rows:
        grouped[(row.scenario, row.profile)].append(row)

    cells: dict[str, dict[str, Any]] = {}
    scenario_medians: dict[str, dict[str, float]] = defaultdict(dict)
    for (scenario, profile), group in grouped.items():
        values = [r.first_sentence_ms for r in group if r.first_sentence_ms is not None and not r.error]
        success = len(values)
        cell = {
            "attempts": len(group),
            "successes": success,
            "median_ms": round(statistics.median(values), 1) if values else None,
            "mean_ms": round(statistics.mean(values), 1) if values else None,
            "p95_ms": round(percentile(values, 0.95), 1) if values else None,
            "min_ms": round(min(values), 1) if values else None,
            "max_ms": round(max(values), 1) if values else None,
        }
        cells[f"{scenario}::{profile}"] = cell
        if cell["median_ms"] is not None:
            scenario_medians[profile][scenario] = cell["median_ms"]

    overall: dict[str, Any] = {}
    for profile in dict.fromkeys(r.profile for r in rows):
        by_scenario = scenario_medians.get(profile, {})
        balanced = statistics.mean(by_scenario.values()) if by_scenario else None
        profile_rows = [r for r in rows if r.profile == profile]
        task_rows = [r for r in profile_rows if r.scenario != "daily_chat" and not r.error]
        tool_path_rows = [r for r in task_rows if r.first_feedback_type == "reasoning"]
        overall[profile] = {
            "balanced_mean_of_scenario_medians_ms": round(balanced, 1) if balanced is not None else None,
            "scenarios_succeeded": len(by_scenario),
            "attempts": len(profile_rows),
            "errors": sum(bool(r.error) for r in profile_rows),
            "feedback_types": dict(Counter(r.first_feedback_type or "none" for r in profile_rows)),
            "task_scenarios_succeeded": len(task_rows),
            "tool_path_scenarios": len(tool_path_rows),
            "tool_path_compliant": (
                len(tool_path_rows) == len(task_rows) if task_rows else None
            ),
        }
    return {"cells": cells, "overall": overall}


def _fmt_ms(value: float | None) -> str:
    return "—" if value is None else f"{value / 1000:.2f} s"


def build_report(bundle: dict[str, Any]) -> str:
    records = [RunResult(**item) for item in bundle["records"]]
    summary = bundle["summary"]
    models: dict[str, str] = bundle["models"]
    settings = bundle["settings"]

    lines = [
        "# MyAgent 国产大模型首句反馈延迟分析",
        "",
        f"- 测试时间：{bundle['generated_at']}",
        f"- Agent 地址：`{settings['base']}`",
        f"- 每个模型 × 场景重复：{settings['repeats']} 次",
        f"- 执行顺序：随机化（seed={settings['seed']}），请求间隔 {settings['delay']} 秒",
        f"- 测量模式：{'检测首句后主动断流' if settings['stop_after_first_sentence'] else '记录首句后继续消费完整响应'}",
        "",
        "## 结论摘要",
        "",
    ]

    ranking = sorted(
        (
            (profile, item["balanced_mean_of_scenario_medians_ms"])
            for profile, item in summary["overall"].items()
            if item["balanced_mean_of_scenario_medians_ms"] is not None
        ),
        key=lambda item: item[1],
    )
    if ranking:
        winner, winner_ms = ranking[0]
        lines.append(
            f"四场景等权综合最快的是 **{winner}（{models.get(winner, winner)}）**，"
            f"场景中位数的均值为 **{_fmt_ms(winner_ms)}**。"
        )
        if len(ranking) > 1:
            runner, runner_ms = ranking[1]
            lines.append(
                f"第二名是 **{runner}（{models.get(runner, runner)}）**，"
                f"为 **{_fmt_ms(runner_ms)}**；两者相差 {_fmt_ms(runner_ms - winner_ms)}。"
            )
    else:
        lines.append("本轮没有模型在任一场景成功产生可识别的首句反馈。")

    compliant_ranking = [
        (profile, value)
        for profile, value in ranking
        if summary["overall"][profile]["tool_path_compliant"]
    ]
    if compliant_ranking:
        compliant_winner, compliant_ms = compliant_ranking[0]
        if not ranking or compliant_winner != ranking[0][0]:
            lines.append(
                f"若只比较三个任务型场景都进入 Agent 工具/进度路径的模型，最快的是 "
                f"**{compliant_winner}（{models.get(compliant_winner, compliant_winner)}）**，"
                f"综合首句延迟为 **{_fmt_ms(compliant_ms)}**。"
            )

    error_total = sum(bool(r.error) for r in records)
    if error_total:
        lines.append(f"共 {len(records)} 次请求中有 **{error_total} 次异常**，排名只使用成功样本。")
    if settings["repeats"] < 3:
        lines.append(
            f"**本轮每格只有 {settings['repeats']} 个样本，属于探索性快照；"
            "“中位数”和 P95 尚不具备稳定统计意义。**"
        )
    lines.extend([
        "",
        (
            "> 该排名衡量的是 MyAgent 端到端用户体验，不是裸模型 TTFT。它包含系统提示词、"
            "工具定义 prefill、模型的 function-calling 决策以及 MyAgent 的 SSE 转发开销。"
        ),
        "",
        "## 综合排名",
        "",
        "| 排名 | Profile | 上游模型 | 四场景等权首句延迟 | 任务型工具路径 | 成功场景 | 异常/请求 |",
        "|---:|---|---|---:|---:|---:|---:|",
    ])
    for index, (profile, value) in enumerate(ranking, 1):
        item = summary["overall"][profile]
        lines.append(
            f"| {index} | {profile} | {models.get(profile, profile)} | {_fmt_ms(value)} | "
            f"{item['tool_path_scenarios']}/{item['task_scenarios_succeeded']} | "
            f"{item['scenarios_succeeded']}/{len(bundle['scenarios'])} | "
            f"{item['errors']}/{item['attempts']} |"
        )

    incompatible = [
        (profile, item) for profile, item in summary["overall"].items()
        if item["errors"] or item["tool_path_compliant"] is False
    ]
    if incompatible:
        lines.extend([
            "",
            "### Agent 路径兼容性提示",
            "",
        ])
        for profile, item in incompatible:
            if item["errors"] == item["attempts"]:
                lines.append(
                    f"- **{profile}（{models.get(profile, profile)}）**："
                    f"{item['errors']}/{item['attempts']} 请求失败，不应作为当前 MyAgent 后端。"
                )
            elif item["tool_path_compliant"] is False:
                lines.append(
                    f"- **{profile}（{models.get(profile, profile)}）**：三个任务型场景中仅 "
                    f"{item['tool_path_scenarios']}/{item['task_scenarios_succeeded']} 首先进入 "
                    "`reasoning`/工具路径；原始速度快，但存在绕过检索或写作闸门的风险。"
                )

    lines.extend(["", "## 分场景结果", ""])
    for scenario_key, scenario in SCENARIOS.items():
        lines.extend([
            f"### {scenario['name']}",
            "",
            scenario["purpose"],
            "",
            "| 排名 | Profile | 上游模型 | 首句中位数 | P95 | 成功/请求 |",
            "|---:|---|---|---:|---:|---:|",
        ])
        scenario_rows = []
        for profile in models:
            cell = summary["cells"].get(f"{scenario_key}::{profile}")
            if cell:
                scenario_rows.append((profile, cell))
        scenario_rows.sort(key=lambda x: x[1]["median_ms"] if x[1]["median_ms"] is not None else float("inf"))
        for index, (profile, cell) in enumerate(scenario_rows, 1):
            lines.append(
                f"| {index} | {profile} | {models[profile]} | {_fmt_ms(cell['median_ms'])} | "
                f"{_fmt_ms(cell['p95_ms']) if cell['successes'] >= 2 else '—'} | "
                f"{cell['successes']}/{cell['attempts']} |"
            )
        lines.append("")

    lines.extend([
        "## 指标解释",
        "",
        "- `headers_ms`：请求发出到收到 HTTP 响应头。",
        "- `first_frame_ms`：收到第一条非心跳 SSE 数据帧；通常只是 `role=assistant`，不代表用户已看到文字。",
        "- `first_visible_ms`：收到第一段非空 `reasoning` 或 `content`，即用户界面首次出现有意义文字。",
        "- `first_sentence_ms`：累计可见文字首次出现句号、问号、感叹号、分号或换行的时间；本报告主排名使用它。",
        "- `first_content_ms`：首次收到正式答案 `content` 的时间。工具型任务往往先出现 `reasoning` 进度反馈。",
        "",
        "## 场景设计",
        "",
    ])
    for scenario_key, scenario in SCENARIOS.items():
        lines.extend([
            f"- **{scenario['name']}（`{scenario_key}`）**：{scenario['purpose']}",
            f"  - 提示词：{scenario['prompt'].replace(chr(10), ' ')[:260]}",
        ])

    lines.extend([
        "",
        "## 使用建议与局限",
        "",
        "1. 优先看各场景排名，不要只看综合分。检索与写作会触发不同的工具选择和提示词路径。",
        "2. 至少使用 3 次重复测试后再做生产选型；单次结果只适合发现数量级差异和兼容性问题。",
        "3. 测试应在相近时段、同一部署、同一工具配置下运行。云端排队与网络波动会显著影响结果。",
        "4. 首句快不等于最终质量高。正式选型还应另测任务完成率、引用真实性、工具调用成功率和总耗时。",
        "5. 若某模型出现在 `/models` 但本报告持续报错，通常表示它能做文本生成却不兼容当前 Agent 的 function calling 或流式格式。",
        "",
        "## 异常明细",
        "",
    ])
    errors = [r for r in records if r.error]
    if not errors:
        lines.append("本轮无异常。")
    else:
        lines.extend([
            "| Run | 场景 | Profile | HTTP | 错误 |",
            "|---:|---|---|---:|---|",
        ])
        for row in errors:
            clean_error = row.error.replace("|", "\\|").replace("\n", " ")[:240]
            lines.append(
                f"| {row.run_id} | {row.scenario_name} | {row.profile} | "
                f"{row.http_status or '—'} | {clean_error} |"
            )
    lines.append("")
    return "\n".join(lines)


def write_outputs(output_dir: Path, bundle: dict[str, Any]) -> tuple[Path, Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).astimezone().strftime("%Y%m%d_%H%M%S")
    json_path = output_dir / f"first_feedback_{stamp}.json"
    csv_path = output_dir / f"first_feedback_{stamp}.csv"
    report_path = output_dir / f"first_feedback_report_{stamp}.md"

    json_path.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
    fieldnames = list(asdict(RunResult(0, 0, "", "", "", "", "")).keys())
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(bundle["records"])
    report_path.write_text(build_report(bundle), encoding="utf-8")
    return json_path, csv_path, report_path


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="测试 MyAgent 多模型的首句可见反馈延迟")
    parser.add_argument(
        "--base",
        default=os.environ.get("AGENT_BASE_URL", "http://127.0.0.1:8000/v1"),
        help="MyAgent base URL，可带或不带 /v1",
    )
    parser.add_argument(
        "--key",
        default=(os.environ.get("AGENT_KEY") or os.environ.get("AGENT_API_KEY") or "sk-your-key"),
        help="MyAgent credential；默认读取环境变量",
    )
    parser.add_argument("--models", nargs="+", help="profile 名；默认使用服务端 /models 返回的全部")
    parser.add_argument("--scenarios", nargs="+", choices=list(SCENARIOS), help="默认运行全部四类场景")
    parser.add_argument("--repeats", type=int, default=3, help="每个模型 × 场景重复次数，默认 3")
    parser.add_argument("--timeout", type=float, default=900, help="单请求读取超时秒，默认 900")
    parser.add_argument("--delay", type=float, default=1.0, help="请求间隔秒，默认 1")
    parser.add_argument("--seed", type=int, default=20260821, help="随机执行顺序种子")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports" / "benchmarks")
    parser.add_argument(
        "--stop-after-first-sentence",
        action="store_true",
        help="测到首句后主动断流（省客户端时间，但旧服务可能继续在后台运行）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印模型和场景，不发送请求")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    _load_dotenv()
    args = parse_args(argv or sys.argv[1:])
    if args.repeats < 1:
        raise SystemExit("--repeats 必须 >= 1")
    base = normalize_base(args.base)
    configured = load_profiles()
    session = requests.Session()

    if args.models:
        selected = args.models
    elif args.dry_run:
        selected = list(configured)
    else:
        try:
            selected = discover_profiles(session, base, args.key, min(args.timeout, 60))
        except requests.RequestException as exc:
            print(f"无法读取 {base}/models：{exc}", file=sys.stderr)
            return 2
    unknown = [model for model in selected if model not in configured]
    if unknown:
        print(f"以下 profile 不在本地 profiles.json：{', '.join(unknown)}", file=sys.stderr)
        return 2
    scenario_keys = args.scenarios or list(SCENARIOS)

    print("模型：")
    for profile in selected:
        print(f"  {profile:<10} -> {configured[profile]}")
    print("场景：")
    for key in scenario_keys:
        print(f"  {key:<20} {SCENARIOS[key]['name']}：{SCENARIOS[key]['purpose']}")
    if args.dry_run:
        return 0

    schedule = [
        (repeat, scenario, profile)
        for repeat in range(1, args.repeats + 1)
        for scenario in scenario_keys
        for profile in selected
    ]
    random.Random(args.seed).shuffle(schedule)
    records: list[RunResult] = []
    total = len(schedule)
    for index, (repeat, scenario, profile) in enumerate(schedule, 1):
        print(
            f"[{index:>3}/{total}] {SCENARIOS[scenario]['name']} / {profile} "
            f"(repeat {repeat}) ... ",
            end="",
            flush=True,
        )
        row = run_once(
            session,
            run_id=index,
            repeat=repeat,
            scenario_key=scenario,
            profile=profile,
            upstream_model=configured[profile],
            base=base,
            key=args.key,
            timeout=args.timeout,
            stop_after_first_sentence=args.stop_after_first_sentence,
        )
        records.append(row)
        if row.error:
            print(f"ERROR {row.error[:120]}")
        else:
            print(
                f"首句 {_fmt_ms(row.first_sentence_ms)} | 首可见 {_fmt_ms(row.first_visible_ms)} "
                f"| 总计 {_fmt_ms(row.total_ms)}"
            )
        if index < total and args.delay > 0:
            time.sleep(args.delay)

    bundle = {
        "schema_version": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "settings": {
            "base": base,
            "repeats": args.repeats,
            "timeout": args.timeout,
            "delay": args.delay,
            "seed": args.seed,
            "stop_after_first_sentence": args.stop_after_first_sentence,
        },
        "models": {profile: configured[profile] for profile in selected},
        "scenarios": {key: SCENARIOS[key] for key in scenario_keys},
        "records": [asdict(row) for row in records],
        "summary": summarize(records),
    }
    json_path, csv_path, report_path = write_outputs(args.output_dir, bundle)
    print(f"\nJSON：{json_path}")
    print(f"CSV ：{csv_path}")
    print(f"报告：{report_path}")
    return 1 if all(row.error for row in records) else 0


if __name__ == "__main__":
    raise SystemExit(main())
