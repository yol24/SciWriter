"""
联网搜索能力：Tavily Web Search。

供 tools.py 的 web_search 工具调用。固定走 Tavily 通道（TAVILY_API_KEY），
独立于主对话 profile——即便主对话切到别的上游，联网搜索仍可用。

对外函数：
  tavily_search(query, max_results, search_depth, include_answer,
                include_raw_content, topic) -> str
      POST https://api.tavily.com/search，返回拼好的可读文本（含 AI 汇总答案 +
      每条结果的标题/URL/摘要）。失败抛 RuntimeError，由调用方兜底成字符串。
"""
from __future__ import annotations

import os
import json

import requests

# Tavily 通道
_API_KEY = os.environ.get("TAVILY_API_KEY", "")
_ENDPOINT = os.environ.get("TAVILY_ENDPOINT", "https://api.tavily.com/search")
# 搜索超时（advanced 深搜较慢，留足）
_TIMEOUT = float(os.environ.get("TAVILY_TIMEOUT", "30"))


def tavily_search(
    query: str,
    max_results: int = 5,
    search_depth: str = "advanced",
    include_answer: bool = True,
    include_raw_content: bool = False,
    topic: str = "general",
) -> str:
    """调 Tavily 搜索，返回拼好的文本。

    Tavily 鉴权用请求体里的 api_key 字段（官方默认方式，比 Bearer header 兼容性好）。
    返回格式：先放 AI 汇总答案（若有），再逐条列出结果（标题/URL/摘要）。
    """
    if not _API_KEY:
        raise RuntimeError("TAVILY_API_KEY 未设置，无法联网搜索")
    if not query or not query.strip():
        raise RuntimeError("搜索关键词为空")

    body = {
        "api_key": _API_KEY,
        "query": query,
        "max_results": max_results,
        "search_depth": search_depth,
        "include_answer": include_answer,
        "include_raw_content": include_raw_content,
        "topic": topic,
    }
    headers = {"Content-Type": "application/json"}
    try:
        r = requests.post(_ENDPOINT, json=body, headers=headers, timeout=_TIMEOUT)
    except requests.RequestException as e:
        raise RuntimeError(f"Tavily 请求失败：{e}")

    if r.status_code == 401:
        raise RuntimeError("Tavily API key 无效或缺失（401）")
    if r.status_code == 429:
        raise RuntimeError("Tavily 超出额度/被限流（429）")
    if r.status_code != 200:
        raise RuntimeError(f"Tavily 搜索失败 {r.status_code}: {r.text[:300]}")

    try:
        data = r.json()
    except ValueError:
        raise RuntimeError(f"Tavily 返回非 JSON: {r.text[:300]}")

    return _format_results(data, query)


def _format_results(data: dict, query: str) -> str:
    """把 Tavily 响应拼成 agent 易读的文本。"""
    lines: list[str] = [f"搜索关键词：{query}"]

    answer = data.get("answer")
    if answer:
        lines.append("")
        lines.append("【AI 汇总答案】")
        lines.append(str(answer).strip())

    results = data.get("results") or []
    lines.append("")
    lines.append(f"【网页结果 {len(results)} 条】")
    for i, item in enumerate(results, 1):
        title = (item.get("title") or "").strip() or "(无标题)"
        url = (item.get("url") or "").strip()
        content = (item.get("content") or "").strip()
        score = item.get("score")
        lines.append(f"{i}. {title}")
        if url:
            lines.append(f"   链接：{url}")
        if content:
            lines.append(f"   摘要：{content}")
        if score is not None:
            lines.append(f"   相关度：{score}")
        if item.get("raw_content"):
            lines.append(f"   原文：{item['raw_content'][:1000]}…")
        lines.append("")

    rt = data.get("response_time")
    if rt is not None:
        lines.append(f"(耗时 {rt}s)")
    return "\n".join(lines).strip()
