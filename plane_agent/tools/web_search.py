"""web_search 工具后端：Tavily（零第三方依赖，urllib 直调）。

设计要点：
- 只做一件事：query -> 干净的文本结果，供 LLM 以 role=tool 消费。
- 失败降级为「明确的失败文本」而不是抛异常，让模型知道搜索失败、
  不要在「风险与不确定性」里把失败当成事实编造。
- API key 从 config.web_search.api_key 读（由环境变量 TAVILY_API_KEY 注入优先），
  绝不写死在代码或仓库里。
- 结果截断：8GB 本地模型上下文有限，控制返回体积，避免撑爆 KV cache。
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("plane-agent")

TAVILY_SEARCH_URL = "https://api.tavily.com/search"

# OpenAI 兼容的 function calling 定义。qwen3-8b 已实测能正确输出该 tool_calls。
TOOL_DEFS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the internet for up-to-date or factual information. "
                "Use this when the answer needs real-time facts, public records, "
                "news, or anything you cannot be certain about from training data."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The search query in Chinese or English.",
                    }
                },
                "required": ["query"],
            },
        },
    }
]


def api_key(cfg: dict) -> str:
    return (cfg.get("web_search", {}).get("api_key") or "").strip()


def is_configured(cfg: dict) -> bool:
    return bool(api_key(cfg))


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def web_search(query: str, cfg: dict, *, timeout: int = 30) -> str:
    """执行搜索，返回可直接回填 role=tool 的纯文本结果。永不抛异常。"""
    key = api_key(cfg)
    if not key:
        return (
            "搜索未执行：未配置 TAVILY_API_KEY。"
            "请把需要联网核实的事实列入「风险与不确定性」，不要编造。"
        )

    ws_cfg = cfg.get("web_search", {})
    max_results = int(ws_cfg.get("max_results", 5))
    per_result = int(ws_cfg.get("result_chars", 500))
    payload = {
        "api_key": key,
        "query": query,
        "search_depth": ws_cfg.get("search_depth", "basic"),
        "max_results": max_results,
        "include_answer": True,
        "include_raw_content": False,
    }
    req = urllib.request.Request(
        TAVILY_SEARCH_URL,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
    )
    req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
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

    results = data.get("results") or []
    answer = (data.get("answer") or "").strip()

    lines: list[str] = [f"搜索「{query}」的结果："]
    if answer:
        lines.append(f"摘要：{_clip(answer, 400)}")
    if not results and not answer:
        lines.append("无结果：未找到相关公开信息。请如实说明，不要编造。")
    for i, item in enumerate(results, 1):
        title = _clip(item.get("title") or "", 120)
        url = (item.get("url") or "").strip()
        snippet = _clip(item.get("content") or "", per_result)
        lines.append(f"{i}. {title}\n   来源：{url}\n   {snippet}")

    # 总长度兜底：防止长结果撑爆本地模型的上下文
    text = "\n".join(lines)
    hard_cap = int(ws_cfg.get("max_chars", 4000))
    if len(text) > hard_cap:
        text = text[:hard_cap].rstrip() + "\n…（结果已截断）"
    return text
