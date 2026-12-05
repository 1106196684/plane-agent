"""网关共享判定：与具体本地 provider 无关，worker / doctor / 测试共用。"""

from __future__ import annotations

import re


def is_local_endpoint(base_url: str) -> bool:
    return "127.0.0.1" in base_url or "localhost" in base_url


def normalize_model_id(name: str) -> str:
    """归一化 Ollama `:latest` 别名，供 doctor / 网关做统一模型 ID 比较。"""
    value = str(name or "").strip()
    return value[:-7] if value.endswith(":latest") else value


def same_model_id(left: str, right: str) -> bool:
    """比较两个模型 ID；Ollama 的 `model` 与 `model:latest` 视为同一个。"""
    a, b = normalize_model_id(left), normalize_model_id(right)
    return bool(a) and a == b


def is_cloud_route(route: dict) -> bool:
    """NET-5：显式配了非本地 provider 或云端 base_url 的路由 = 云端路由。"""
    if not isinstance(route, dict):
        return False
    provider = str(route.get("provider") or "").strip().casefold()
    if provider and provider != "local":
        return True
    base = str(route.get("base_url") or "").strip()
    return bool(base) and not is_local_endpoint(base)


def agent_model_ids(cfg: dict) -> list[str]:
    """返回 plane-agent 可能加载的模型 ID 集合（去重、保序）。"""
    ids: list[str] = []

    def add(value: object) -> None:
        name = str(value or "").strip()
        if name and name not in ids:
            ids.append(name)

    add(cfg.get("llm", {}).get("default_model"))
    add(cfg.get("agent", {}).get("triage_model"))
    for route in cfg.get("routes", []) or []:
        if isinstance(route, dict) and not is_cloud_route(route):
            add(route.get("model"))
    extra = cfg.get("local_model", {}).get("extra_agent_models", []) or []
    if isinstance(extra, list):
        for name in extra:
            add(name)
    return ids


def is_cloud_model(cfg: dict, model: str) -> bool:
    """NET-5：model 是否属于云端路由/兜底 provider（不该走本地加载）。"""
    name = str(model or "").strip()
    if not name:
        return False
    for route in cfg.get("routes", []) or []:
        if isinstance(route, dict) and is_cloud_route(route):
            if str(route.get("model") or "").strip() == name:
                return True
    agent = cfg.get("agent") or {}
    provider = str(agent.get("research_fallback_provider") or "").strip().casefold()
    if provider and provider != "local":
        return True
    base = str(agent.get("research_fallback_base_url") or "").strip()
    return bool(base) and not is_local_endpoint(base)


def local_provider(cfg: dict) -> str:
    """本地端点下返回 local_model.provider；云端端点返回空串。

    供 providers.chat 翻译思考开关用：Ollama 兼容端点不认 enable_thinking，
    必须换成 reasoning_effort；云端路由则由 route.provider 显式声明。
    """
    provider = str(cfg.get("local_model", {}).get("provider") or "").strip().casefold()
    if not provider:
        return ""
    base = str(cfg.get("llm", {}).get("base_url") or "")
    return provider if is_local_endpoint(base) else ""


def _match_agent_model(identifier: str, agent_ids: list[str]) -> str:
    """返回 exact / partial / ''；partial 要求完整 segment 且名字至少 6 字符。"""
    if identifier in agent_ids:
        return "exact"
    for name in agent_ids:
        if len(name) < 6:
            continue
        pattern = r"(?:^|[/:\-])" + re.escape(name) + r"(?:$|[/:\-])"
        if re.search(pattern, identifier, re.I):
            return "partial"
    return ""
