"""演示执行器：验证「领取 → 改状态 → 回填 → 关单」整条链路。"""

from __future__ import annotations

from .base import ExecutionContext, Executor


class DemoExecutor(Executor):
    name = "demo"

    def run(self, issue: dict, ctx: ExecutionContext) -> str:
        return (
            "## 执行结果（演示模式）\n\n"
            f"任务：**{issue['name']}**\n\n"
            "这条结果由 `demo` 执行器生成，用来验证整条链路。\n\n"
            "- 链路验证：通过\n"
            "- 真实执行：把 `executor` 改成 `llm` 或 `command` 后即可接手真实任务\n"
        )
