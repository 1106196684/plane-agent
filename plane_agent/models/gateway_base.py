"""模型网关抽象：本地模型生命周期的唯一接口。

聊天协议（OpenAI 兼容 /chat/completions）已在 providers.py 收口；
模型加载 / 卸载 / 存活观测在这里收口。新增 provider 只加实现类，
worker / cli 不感知具体厂商。
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class ModelGateway(ABC):
    """本地模型服务网关。所有方法显式接收 cfg，便于调用方只持有工厂产物。"""

    @abstractmethod
    def is_available(self, cfg: dict) -> bool:
        """服务/CLI 是否可用。"""

    @abstractmethod
    def ensure_model(self, cfg: dict, model: str) -> bool:
        """确保模型已加载（幂等，必要时续租）。"""

    @abstractmethod
    def loaded_agent_models(self, cfg: dict) -> list[str]:
        """当前已加载、且属于 agent-owned 集合的模型。"""

    @abstractmethod
    def unload_agent_models(self, cfg: dict, keep: str | None = None) -> list[str]:
        """定向卸载 agent-owned 模型，返回实际尝试卸载的标识。"""

    @abstractmethod
    def unload_all(self, cfg: dict) -> list[str]:
        """全量卸载（CLI --all --yes 专用，危险操作）。"""

    @abstractmethod
    def model_ids(self, cfg: dict) -> list[str]:
        """agent 可能加载的本地模型 ID 集合。"""

    @abstractmethod
    def local_endpoint(self, cfg: dict) -> bool:
        """llm.base_url 是否指向本地端点。"""
