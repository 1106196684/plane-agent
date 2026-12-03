"""OpenAI 兼容的 LLM 调用封装（LM Studio / Ollama / DeepSeek / Hermes 网关通用）。

所有 provider 都走 /chat/completions 和 /models 两个端点。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request


class LLMError(RuntimeError):
    pass


def _request(url: str, payload: dict, api_key: str, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise LLMError(f"LLM HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}") from None
    except urllib.error.URLError as exc:
        raise LLMError(f"LLM 连不上 {url}: {exc.reason}（Local Server 是否已启动？）") from None


def chat(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict],
    *,
    max_tokens: int = 1600,
    temperature: float = 0.3,
    timeout: int = 900,
    enable_thinking: bool = False,
    tools: list[dict] | None = None,
    tool_choice: str = "auto",
    provider: str = "",
) -> dict:
    """调用 /chat/completions，返回原始响应 dict（含 choices / finish_reason）。

    NET-2：思考开关按 provider 翻译。DeepSeek 不认 `enable_thinking`、默认开思考且
    effort=high，故雲端端点改用 `thinking:{type:disabled/enabled}`；本地/LM Studio
    及其它 OpenAI 兼容端点保持原 `enable_thinking:false`，确保 A4 本地路径零退化。
    provider 缺省/未知一律按本地处理。
    """
    payload: dict = {
        "model": model,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if (provider or "").strip().casefold() == "deepseek":
        # DeepSeek 思考模式：显式关/开，不塞 enable_thinking（不认且会污染请求）。
        payload["thinking"] = {"type": "enabled" if enable_thinking else "disabled"}
    elif enable_thinking is False:
        # 本地 Qwen3 等混合思考模型：关闭思考，避免 token 全烧在 reasoning。
        payload["enable_thinking"] = False
    # function calling：把工具定义透传给 provider（LM Studio / OpenAI 兼容端点通用）
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice
    url = base_url.rstrip("/") + "/chat/completions"
    return _request(url, payload, api_key, timeout)


def list_models(base_url: str, api_key: str, timeout: int = 8) -> list[str]:
    """返回该 provider 已就绪的模型 id 列表。"""
    url = base_url.rstrip("/") + "/models"
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [m.get("id") for m in data.get("data", [])]
