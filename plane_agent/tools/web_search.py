"""web_search 工具后端：Tavily / DeepSeek（零第三方依赖，urllib 直调）。

设计要点：
- 只做一件事：query -> 干净的文本结果，供 LLM 以 role=tool 消费。
- 失败降级为「明确的失败文本」而不是抛异常，让模型知道搜索失败、
  不要在「风险与不确定性」里把失败当成事实编造。
- NET-3：provider 分流。tavily（默认）走 /search；deepseek 走 /v1/tools/search。
  两者整理成同一文本格式，共用 max_chars 截断，避免下游格式分叉。
- API key 从 config.web_search 读，由环境变量注入优先，绝不写死在代码/仓库：
  - TAVILY_API_KEY          -> web_search.api_key（tavily 分支）
  - DEEPSEEK_SEARCH_API_KEY -> web_search.deepseek_api_key（deepseek 分支，
    回退读 api_key，允许配置里直接填同一个字段）
- 结果截断：8GB 本地模型上下文有限，控制返回体积，避免撑爆 KV cache。
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request

log = logging.getLogger("plane-agent")

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
DEEPSEEK_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"

# 工具定义已集中到 tools/registry.py（ADV-3）；本模块只负责 web_search 后端执行。

# V2-B1：来源清单的固定表头。正文摘录里可能出现任意 URL，若直接从整段结果抽来源，
# 会把正文里的无关外链当成"本轮检索来源"污染证据链。这里单独列一份顶层 URL 清单，
# 供 llm.py 精确抽取（result_sources），不再对全文跑正则。
SOURCE_MANIFEST_HEADER = "来源清单（仅检索结果顶层 URL，标注引用时只用这些）："


def result_sources(text: str) -> list[str]:
    """从搜索结果文本里只取顶层来源清单的 URL。

    V2-B1：与正文摘录解耦——正文里出现的链接不参与来源判定，
    避免 raw_content 打开后无关外链污染 runtime["source_urls"]。
    """
    if not text or SOURCE_MANIFEST_HEADER not in text:
        return []
    tail = text.split(SOURCE_MANIFEST_HEADER, 1)[1]
    urls: list[str] = []
    for ln in tail.splitlines():
        ln = ln.strip()
        if ln.startswith("- "):
            url = ln[2:].strip()
            if url.startswith(("http://", "https://")):
                urls.append(url)
    return urls


def provider_of(cfg: dict) -> str:
    """返回归一化的 provider 名；未知/缺省按 tavily（向后兼容）。"""
    name = (cfg.get("web_search", {}).get("provider") or "tavily").strip().casefold()
    return name if name in {"tavily", "deepseek"} else "tavily"


def api_key(cfg: dict) -> str:
    """按 provider 返回搜索 key：deepseek 优先专有字段，回退通用字段。"""
    ws = cfg.get("web_search", {})
    if provider_of(cfg) == "deepseek":
        return (ws.get("deepseek_api_key") or ws.get("api_key") or "").strip()
    return (ws.get("api_key") or "").strip()


def is_configured(cfg: dict) -> bool:
    return bool(api_key(cfg))


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _request(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
    )
    for k, v in headers.items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _query_terms(query: str) -> list[str]:
    """把查询切成用于相关性打分的词：中文 2 字以上片段 + 英文/数字词。

    纯确定性、不依赖分词库（与 memory.compress_body 同一取舍）。
    """
    terms: list[str] = []
    for tok in re.findall(r"[\u4e00-\u9fa5]{2,8}|[A-Za-z0-9][A-Za-z0-9._+-]{1,}", query or ""):
        terms.append(tok.casefold())
    return terms


def _pick_paragraphs(text: str, query: str, limit: int) -> str:
    """从正文里挑与查询最相关的段落，拼到不超过 limit 字。

    V2-B1：raw_content 动辄上万字，整段塞进 2000 字预算必然截掉真正相关的中段。
    这里按"段落包含查询词的数量"打确定性分数，优先保留高分段，再回填原文顺序，
    保证读起来仍是通顺上下文，而不是关键词碎片。
    """
    text = (text or "").strip()
    if not text:
        return ""
    if len(text) <= limit:
        return text
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paras) <= 1:
        return _clip(text, limit)
    terms = _query_terms(query)

    def score(p: str) -> int:
        low = p.casefold()
        return sum(low.count(t) for t in terms)

    ranked = sorted(range(len(paras)), key=lambda i: (-score(paras[i]), i))
    chosen: list[int] = []
    used = 0
    for i in ranked:
        p = paras[i]
        # 至少留一点余量给省略号与换行
        if used + len(p) + 2 > limit and chosen:
            continue
        chosen.append(i)
        used += len(p) + 2
        if used >= limit:
            break
    if not chosen:
        return _clip(text, limit)
    chosen.sort()  # 回填原文顺序，保持上下文连贯
    out = "\n\n".join(paras[i] for i in chosen)
    return _clip(out, limit)


def _format_result(query: str, answer: str, items: list[dict], cfg: dict) -> str:
    """Tavily/DeepSeek 共用的格式化 + 截断，保证下游拿到同一种文本结构。

    V2-B1：优先用 raw_content（正文）按查询相关性选段，没有正文才退回 snippet 摘要。
    末尾追加结构化「来源清单」，供 llm.py 精确抽取来源，不靠扫全文正则。
    """
    ws_cfg = cfg.get("web_search", {})
    per_result = int(ws_cfg.get("result_chars", 500))
    hard_cap = int(ws_cfg.get("max_chars", 4000))
    lines: list[str] = [f"搜索「{query}」的结果："]
    if answer:
        lines.append(f"摘要：{_clip(answer, 400)}")
    if not items and not answer:
        lines.append("无结果：未找到相关公开信息。请如实说明，不要编造。")

    sources: list[str] = []
    for i, item in enumerate(items, 1):
        title = _clip(item.get("title") or "", 120)
        url = (item.get("url") or "").strip()
        raw = (item.get("raw") or "").strip()
        snippet = (item.get("snippet") or item.get("content") or "").strip()
        if raw:
            # 有正文：按查询相关性选段，预算仍是 result_chars（默认 500 字/条）
            body = _pick_paragraphs(raw, query, per_result)
            body_label = "正文节选"
        else:
            body = _clip(snippet, per_result)
            body_label = "摘要"
        lines.append(f"{i}. {title}\n   来源：{url}\n   {body_label}：{body}")
        if url.startswith(("http://", "https://")) and url not in sources:
            sources.append(url)

    text = "\n".join(lines)
    # 来源清单是 B1 证据链的唯一权威来源：必须始终存在且只含检索结果顶层 URL。
    # 一旦清单缺失，llm.py 会回退到全文正则抽取，正文节选里的无关外链就会混入
    # runtime["source_urls"]，绕过来源隔离。因此清单超长时只压缩清单本身，
    # 不再走「删除清单」的降级分支。
    suffix = "\n…（结果已截断）"
    # 清单至少留 1 条，最多占 half；其余来源截断并显式告知，保证 result_sources
    # 永远能拿到至少一个可信 URL。单条 URL 就超预算时仍保留完整 URL（宁可总量略超，
    # 也不产出截断 URL——那会失效且污染证据链）。
    manifest_budget = max(0, hard_cap - len(suffix) - 1)
    half = hard_cap // 2
    manifest = ""
    if sources:
        kept = [f"- {u}" for u in sources[:1]]
        used = len(SOURCE_MANIFEST_HEADER) + 1 + sum(len(x) + 1 for x in kept)
        for u in sources[1:]:
            line = f"- {u}"
            if used + len(line) + 1 > half and len(kept) >= 1:
                break
            kept.append(line)
            used += len(line) + 1
        manifest = "\n\n" + SOURCE_MANIFEST_HEADER + "\n" + "\n".join(kept)
        dropped = len(sources) - len(kept)
        if dropped:
            manifest += f"\n（另有 {dropped} 条来源因预算省略）"
        # 单条 URL 超长导致清单突破硬上限时，保留清单完整性，仅裁正文
        if len(manifest) > manifest_budget and len(kept) == 1:
            manifest_budget = len(manifest)
    body_cap = manifest_budget - len(manifest) - len(suffix)
    if body_cap < 1:
        body_cap = 1
    if len(text) > body_cap:
        # 正文超预算时优先保前部结果（排序即相关度）
        text = text[:body_cap].rstrip() + suffix
    return text + manifest


def _search_tavily(query: str, key: str, cfg: dict, timeout: int) -> str:
    ws_cfg = cfg.get("web_search", {})
    # V2-B1：默认打开正文。此前写死 False 导致「提取内容」实为 500 字摘要拼凑，
    # 这是 GROWTH-24 交付质量差的根源。可用 include_raw_content=false 关回旧行为。
    include_raw = bool(ws_cfg.get("include_raw_content", True))
    payload = {
        "api_key": key,
        "query": query,
        "search_depth": ws_cfg.get("search_depth", "basic"),
        "max_results": int(ws_cfg.get("max_results", 5)),
        "include_answer": True,
        "include_raw_content": include_raw,
    }
    try:
        data = _request(TAVILY_SEARCH_URL, payload, {"Content-Type": "application/json"}, timeout)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:200]
        log.warning("Tavily HTTP %s: %s", exc.code, body)
        return f"搜索失败（HTTP {exc.code}）：{body}。请如实说明信息不可获取，不要编造。"
    except urllib.error.URLError as exc:
        log.warning("Tavily 连不上: %s", exc.reason)
        return f"搜索失败（网络不可达）：{exc.reason}。请如实说明信息不可获取，不要编造。"
    except Exception as exc:  # noqa: BLE001
        log.warning("Tavily 异常: %s", exc)
        return f"搜索失败：{type(exc).__name__}。请如实说明信息不可获取，不要编造。"
    items = [
        {
            "title": r.get("title"),
            "url": r.get("url"),
            "snippet": r.get("content"),
            # V2-B1：正文与摘要分开传，由 _format_result 决定用哪个
            "raw": r.get("raw_content") if include_raw else "",
        }
        for r in (data.get("results") or [])
    ]
    return _format_result(query, (data.get("answer") or "").strip(), items, cfg)


def _search_deepseek(query: str, key: str, cfg: dict, timeout: int) -> str:
    ws_cfg = cfg.get("web_search", {})
    payload = {
        "query": query,
        "count": int(ws_cfg.get("max_results", 5)),
        "need_content": True,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
    }
    try:
        data = _request(DEEPSEEK_SEARCH_URL, payload, headers, timeout)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:200]
        log.warning("DeepSeek Search HTTP %s: %s", exc.code, body)
        return f"搜索失败（HTTP {exc.code}）：{body}。请如实说明信息不可获取，不要编造。"
    except urllib.error.URLError as exc:
        log.warning("DeepSeek Search 连不上: %s", exc.reason)
        return f"搜索失败（网络不可达）：{exc.reason}。请如实说明信息不可获取，不要编造。"
    except Exception as exc:  # noqa: BLE001
        log.warning("DeepSeek Search 异常: %s", exc)
        return f"搜索失败：{type(exc).__name__}。请如实说明信息不可获取，不要编造。"
    items = [
        {
            "title": r.get("title"),
            "url": r.get("url"),
            # snippet 缺失时回退 summary / content（DeepSeek 响应字段不固定）。
            "snippet": r.get("snippet") or r.get("summary") or r.get("content"),
            # V2-B1：need_content=True 时 content 即正文，交给 _format_result 选段。
            "raw": r.get("content") or "",
        }
        for r in (data.get("results") or [])
    ]
    return _format_result(query, "", items, cfg)


def web_search(query: str, cfg: dict, *, timeout: int = 30) -> str:
    """执行搜索，返回可直接回填 role=tool 的纯文本结果。永不抛异常。"""
    key = api_key(cfg)
    provider = provider_of(cfg)
    if not key:
        env_hint = "TAVILY_API_KEY" if provider == "tavily" else "DEEPSEEK_SEARCH_API_KEY"
        return (
            f"搜索未执行：未配置 {env_hint}（provider={provider}）。"
            "请把需要联网核实的事实列入「风险与不确定性」，不要编造。"
        )
    if provider == "deepseek":
        return _search_deepseek(query, key, cfg, timeout)
    return _search_tavily(query, key, cfg, timeout)
