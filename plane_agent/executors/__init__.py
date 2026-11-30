"""Executor 注册表：把内置执行器登记起来，供路由查找。

外部贡献者加新执行器 = 在这里 import 并登记，或者（后续）通过入口点自动发现。
"""

from __future__ import annotations

from .base import Executor
from .command import CommandExecutor
from .demo import DemoExecutor
from .llm import LLMExecutor

_REGISTRY: dict[str, type[Executor]] = {
    LLMExecutor.name: LLMExecutor,
    CommandExecutor.name: CommandExecutor,
    DemoExecutor.name: DemoExecutor,
}


def get_executor(name: str, cfg: dict) -> Executor:
    cls = _REGISTRY.get(name)
    if cls is None:
        raise KeyError(f"unknown executor {name!r}; available: {sorted(_REGISTRY)}")
    return cls(cfg)


def available() -> list[str]:
    return sorted(_REGISTRY)
