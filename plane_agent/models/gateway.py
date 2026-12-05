"""模型网关工厂：按 local_model.provider 选实现，调用方只依赖 ModelGateway。

聊天协议在 providers.py 收口；模型生命周期在本模块收口：
- lmstudio → LmsGateway（原 gateway.py 逻辑）
- ollama   → OllamaGateway（/api/ps + /api/chat keep_alive）
"""

from __future__ import annotations

import logging

from .gateway_base import ModelGateway
from .gateway_common import (
    _match_agent_model,
    agent_model_ids,
    is_cloud_model,
    is_cloud_route,
    is_local_endpoint,
    local_provider,
    normalize_model_id,
    same_model_id,
)
from .gateway_lms import LmsGateway
from .gateway_ollama import OllamaGateway

log = logging.getLogger("plane-agent")

_PROVIDERS: dict[str, type[ModelGateway]] = {
    "lmstudio": LmsGateway,
    "ollama": OllamaGateway,
}


def get_gateway(cfg: dict) -> ModelGateway:
    provider = str(cfg.get("local_model", {}).get("provider") or "lmstudio").strip().casefold()
    cls = _PROVIDERS.get(provider)
    if cls is None:
        log.warning("未知 local_model.provider=%s，回退 lmstudio", provider)
        cls = LmsGateway
    return cls()

__all__ = [
    "ModelGateway",
    "get_gateway",
    "LmsGateway",
    "OllamaGateway",
    "_match_agent_model",
    "agent_model_ids",
    "is_cloud_model",
    "is_cloud_route",
    "is_local_endpoint",
    "local_provider",
    "normalize_model_id",
    "same_model_id",
]
