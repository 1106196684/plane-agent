"""Executor 抽象基类 —— 插件接口。

加一种任务能力 = 继承 `Executor`、实现 `run()`，然后在 routes 里声明
「标签 X → 这个 executor + 模型 + prompt」。主程序零改动。

一个 Executor 接收一条工单，返回一段 Markdown 文本作为交付物。
失败时抛异常，worker 会按状态流转真值表退回可重试态（闸门下为 Ready for AI）并留注释。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional


@dataclass
class ExecutionContext:
    """executor 需要的运行时上下文。"""

    model: Optional[str] = None          # 覆盖后的模型名
    max_tokens: int = 1600
    temperature: float = 0.3
    prompt_template: Optional[str] = None  # prompts/*.md 的路径（相对 prompts 目录）
    enable_thinking: bool = False
    enable_tools: bool = False              # 是否允许 agentic 工具调用（如联网搜索）
    # SRC-3：工具白名单；None = 全部工具，["web_search"] = 回复路径只读搜索。
    # 在 registry 的 defs/validate/dispatch 三处同时生效，防止模型绕过定义直调副作用工具。
    tool_allowlist: Optional[list[str]] = None
    runtime: Optional[dict] = None          # ADV-3 工具运行时：plane/issue/project/states，由 worker 注入
    # NET-1：路由级 provider 端点；None = 用全局 llm.base_url / llm.api_key。
    # provider 为显式字符串（如 "deepseek"）时 providers.chat 按其协议翻译思考开关，
    # 缺省/未知一律按本地 OpenAI 兼容端点处理，避免误伤既有本地路径。
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    provider: Optional[str] = None


class Executor(ABC):
    """所有执行器的基类。子类必须提供 `name` 和 `run()`。"""

    name: str = "base"

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg

    @abstractmethod
    def run(self, issue: dict, ctx: ExecutionContext) -> str:
        """执行工单，返回交付物（Markdown）。失败抛异常。"""
        raise NotImplementedError
