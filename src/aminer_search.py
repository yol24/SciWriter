"""AMiner 论文检索（datacenter REST 接口，非 MCP）。

供 tools.py 的 search_paper_smart 工具调用。

为什么不用 MCP 的 search_paper
------------------------------
MCP 那个 `search_paper` 的 `title` 是**标题字面子串匹配**，不是语义检索。
实测词数每增一个命中就骤降：

    title="CO2 reduction"                 -> 3 条
    title="CO2 reduction copper"          -> 1 条
    title="CO2 reduction copper ethylene" -> 0 条

模型习惯的搜索引擎式关键词堆叠必然打空，而响应是
`code:200 success:true msg:"no data"`，从返回码看不出异常——2026-08-11
那次上下文雪崩（116s ReadTimeout）的源头就在这里。

本模块接的两个接口支持真正的语义/布尔检索，正好补上这个缺口：

===============  ==========  ==========================================
接口             单价        擅长
===============  ==========  ==========================================
qa/search        0.05 元/次  布尔检索（topic_high 嵌套数组，内 OR 外 AND）
qa/searchPro     0.70 元/次  自然语言 + 年份/引用/期刊过滤 + 排序
===============  ==========  ==========================================

差价 14 倍，所以默认走便宜的 qa/search，**只有真正需要过滤/排序时才升级到
Pro**（见 search_papers 的 _needs_pro 判断）。

鉴权
----
两个接口都直接复用 `AMINER_TOKEN`（与 MCP 同一个），**不需要自己签 JWT**。
文档说要用 API Key 现签，但实测现成 token 直接放 Authorization 头即可
（注意：**不带 "Bearer " 前缀**，与 MCP 那边的写法不同）。

两个接口的返回形状不一致，踩过的坑记在 _parse_* 里。

对外函数：
  search_papers(...) -> str   拼好的可读文本，失败抛 RuntimeError
"""
from __future__ import annotations

import json
import os

import requests

_BASE = os.environ.get(
    "AMINER_QA_BASE",
    "https://datacenter.aminer.cn/gateway/open_platform/api/paper/qa",
)
_TIMEOUT = float(os.environ.get("AMINER_QA_TIMEOUT", "40"))

# 单次返回上限。检索结果整条进 history，太多会撑大 prompt——那正是
# 116s 雪崩的机制（firecrawl 一次灌 7 万字符）。这里主动卡住。
_MAX_SIZE = 20


def _token() -> str:
    tok = os.environ.get("AMINER_TOKEN", "").strip()
    if not tok:
        raise RuntimeError("AMINER_TOKEN 未设置，无法检索 AMiner")
    return tok


def _post(path: str, body: dict) -> dict:
    """发请求并做 HTTP 层错误映射。业务层错误码由调用方判。"""
    headers = {
        "Content-Type": "application/json;charset=utf-8",
        # 注意：这里**不加 Bearer 前缀**，与 MCP 的 headers 写法不同（实测）
        "Authorization": _token(),
    }
    try:
        r = requests.post(f"{_BASE}/{path}", json=body, headers=headers,
                          timeout=_TIMEOUT)
    except requests.RequestException as e:
        raise RuntimeError(f"AMiner 请求失败：{e}")

    if r.status_code == 401:
        raise RuntimeError("AMiner token 无效或已过期（401）")
    if r.status_code != 200:
        raise RuntimeError(f"AMiner 检索失败 {r.status_code}: {r.text[:300]}")
    try:
        return r.json()
    except ValueError:
        raise RuntimeError(f"AMiner 返回非 JSON: {r.text[:300]}")


def _check_business_error(j: dict, api: str) -> None:
    """业务错误码统一处理。

    ⚠️ 两个接口的返回形状不同，这里的判断是实测出来的：
      - qa/search    有 code 字段（200 正常；500 + msg 说明必填项缺失等）
      - qa/searchPro **没有 code 字段**，只有 success
    所以不能统一按 code 判，否则 Pro 会被误判为失败。
    """
    if j.get("success") is False or (j.get("code") not in (None, 200)):
        msg = j.get("msg") or j.get("message") or "未知错误"
        code = j.get("code")
        raise RuntimeError(f"AMiner {api} 返回错误 code={code}: {msg}")


def _fmt_authors(authors: list, limit: int = 4) -> str:
    names = []
    for a in authors or []:
        if isinstance(a, dict):
            n = a.get("name") or a.get("name_zh") or ""
        else:
            n = str(a)
        if n:
            names.append(n)
    if not names:
        return ""
    shown = ", ".join(names[:limit])
    return shown + (" et al." if len(names) > limit else "")


def _search_basic(topic_terms: list[list[str]], size: int) -> tuple[list[dict], str]:
    """qa/search —— 便宜通道（0.05 元/次）。

    topic_high 是**嵌套数组的 JSON 字符串**（不是数组本身），内层 OR、外层 AND：
        [["CO2 reduction","CO2RR"], ["ethylene","C2H4"]]
        => (CO2 reduction 或 CO2RR) 且 (ethylene 或 C2H4)
    这正好覆盖学术术语的同义变体问题。

    ⚠️ `use_topic` 是**必填**——不传会 500「必填字段 use_topic 不存在」，
    而不是走默认值（实测）。
    """
    body = {
        "use_topic": True,
        "topic_high": json.dumps(topic_terms, ensure_ascii=False),
        "size": size,
    }
    j = _post("search", body)
    _check_business_error(j, "qa/search")
    # 这个接口的 data 是**扁平 list**，字段只有 doi/id/title/title_zh，
    # 没有 year / citations / authors
    items = j.get("data") or []
    total = j.get("total")
    return (items if isinstance(items, list) else []), f"{total}" if total else "?"


def _search_pro(query: str, size: int, year_from: int | None,
                year_to: int | None, min_citations: int | None,
                venues: list[str] | None, sort: str | None) -> tuple[list[dict], str]:
    """qa/searchPro —— 贵通道（0.70 元/次），支持自然语言与过滤。"""
    body: dict = {"query": query, "query_type": "auto"}
    if year_from is not None:
        body["year_from"] = year_from
    if year_to is not None:
        body["year_to"] = year_to
    if min_citations is not None:
        body["min_citations"] = min_citations
    if venues:
        body["venues"] = venues
    if sort:
        body["sort"] = sort

    # ⚠️ Pro 接口**间歇性返回空**：同一个请求连发两次，可能一次 10 条一次 0 条
    # （实测复现）。响应里常带 QUERY_UNDERSTANDING_SOFT_TIMEOUT 警告，说明是
    # 上游查询理解模块超预算后降级所致，与我们的参数无关。
    # 空结果对模型的危害不是"少几篇"——是它会据此认定"这个方向没有文献"，
    # 转而去 firecrawl 抓全文，正是 116s 雪崩的触发链。所以这里重试一次。
    items: list = []
    total = "?"
    for attempt in range(2):
        j = _post("searchPro", body)
        _check_business_error(j, "qa/searchPro")
        data = j.get("data") or {}
        items = data.get("items") or []
        tot = data.get("total") or {}
        if tot.get("value") is not None:
            total = f"{tot['value']}{'+' if tot.get('relation') == 'gte' else ''}"
        if items:
            break
        if attempt == 0:
            print("[aminer] searchPro 返回空，重试一次"
                  f"（warnings={[w.get('code') for w in (data.get('warnings') or [])]}）")
    # 接口自己不收 size，本地截断（也顺带控制进 history 的体积）
    return items[:size], total


def search_papers(
    query: str,
    terms: list[list[str]] | None = None,
    size: int = 8,
    year_from: int | None = None,
    year_to: int | None = None,
    min_citations: int | None = None,
    venues: list[str] | None = None,
    sort: str | None = None,
) -> str:
    """检索论文，返回拼好的可读文本。

    通道选择：任一过滤/排序条件出现就走 Pro，否则走便宜的 basic。
    差价 14 倍，所以不要无谓地传过滤条件。

    terms 缺省时由 query 切词兜底——但切词质量远不如调用方自己给，
    所以工具描述里要求模型显式传 terms。
    """
    if not (query or "").strip() and not terms:
        raise RuntimeError("query 与 terms 不能同时为空")
    size = max(1, min(int(size or 8), _MAX_SIZE))

    needs_pro = any(x is not None for x in (year_from, year_to, min_citations)) \
        or bool(venues) or bool(sort)

    if needs_pro:
        items, total = _search_pro(query, size, year_from, year_to,
                                   min_citations, venues, sort)
        channel = "qa/searchPro"
    else:
        if not terms:
            # 兜底：按空格切词，每个词单独一组（全 AND）。质量一般，聊胜于无。
            terms = [[w] for w in query.split() if w]
        items, total = _search_basic(terms, size)
        channel = "qa/search"

    return _format(items, total, channel, query, terms, year_from, year_to,
                   min_citations, venues, sort)


def _format(items: list[dict], total: str, channel: str, query: str,
            terms, year_from, year_to, min_citations, venues, sort) -> str:
    cond = []
    if terms and channel == "qa/search":
        cond.append("检索词 " + " AND ".join("(" + " OR ".join(g) + ")" for g in terms))
    elif query:
        cond.append(f"检索 {query!r}")
    if year_from or year_to:
        cond.append(f"年份 {year_from or ''}-{year_to or ''}")
    if min_citations:
        cond.append(f"引用≥{min_citations}")
    if venues:
        cond.append("期刊 " + "/".join(venues))
    if sort:
        cond.append(f"排序 {sort}")

    lines = [f"AMiner 检索（{channel}）：" + "；".join(cond),
             f"命中约 {total} 篇，返回 {len(items)} 条"]
    if not items:
        lines.append("")
        lines.append(
            "⚠️ 本次没有结果，但这**不代表该方向没有文献**（本接口偶发返空）。"
            "请依次尝试：① 减少 AND 组或补充同义变体 ② 去掉年份/引用/期刊过滤 "
            "③ 换一批术语重试。不要因为一次空结果就断定文献不存在，"
            "更不要转去抓取网页全文——那会撑爆上下文。"
        )
        return "\n".join(lines)

    lines.append("")
    for i, p in enumerate(items, 1):
        title = (p.get("title") or p.get("title_zh") or "(无标题)").strip()
        lines.append(f"{i}. {title}")
        zh = (p.get("title_zh") or "").strip()
        if zh and zh != title:
            lines.append(f"   中文标题：{zh}")
        au = _fmt_authors(p.get("authors"))
        if au:
            lines.append(f"   作者：{au}")
        if p.get("year"):
            lines.append(f"   年份：{p['year']}")
        if p.get("doi"):
            lines.append(f"   DOI：{p['doi']}")
        pid = p.get("paper_id") or p.get("id")
        if pid:
            # 拿到 ID 后可用 MCP 的 get_paper_detail 取摘要等完整信息
            lines.append(f"   AMiner ID：{pid}")
    lines.append("")
    lines.append("（需要摘要/引用数等完整信息时，用 AMiner ID 调 "
                 "mcp__aminer__get_paper_detail）")
    return "\n".join(lines).strip()
