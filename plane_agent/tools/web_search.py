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
import urllib.error
import urllib.request

log = logging.getLogger("plane-agent")

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
DEEPSEEK_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"

# 工具定义已集中到 tools/registry.py（ADV-3）；本模块只负责 web_search 后端执行。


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


def _format_result(query: str, answer: str, items: list[dict], cfg: dict) -> str:
    """Tavily/DeepSeek 共用的格式化 + 截断，保证下游拿到同一种文本结构。"""
    ws_cfg = cfg.get("web_search", {})
    per_result = int(ws_cfg.get("result_chars", 500))
    lines: list[str] = [f"搜索「{query}」的结果："]
    if answer:
        lines.append(f"摘要：{_clip(answer, 400)}")
    if not items and not answer:
        lines.append("无结果：未找到相关公开信息。请如实说明，不要编造。")
    for i, item in enumerate(items, 1):
        title = _clip(item.get("title") or "", 120)
        url = (item.get("url") or "").strip()
        snippet = _clip(item.get("snippet") or item.get("content") or "", per_result)
        lines.append(f"{i}. {title}\n   来源：{url}\n   {snippet}")
    text = "\n".join(lines)
    hard_cap = int(ws_cfg.get("max_chars", 4000))
    if len(text) > hard_cap:
        text = text[:hard_cap].rstrip() + "\n…（结果已截断）"
    return text


def _search_tavily(query: str, key: str, cfg: dict, timeout: int) -> str:
    ws_cfg = cfg.get("web_search", {})
    payload = {
        "api_key": key,
        "query": query,
        "search_depth": ws_cfg.get("search_depth", "basic"),
        "max_results": int(ws_cfg.get("max_results", 5)),
        "include_answer": True,
        "include_raw_content": False,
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
        {"title": r.get("title"), "url": r.get("url"), "snippet": r.get("content")}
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
