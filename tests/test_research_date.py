"""SEQ-2 回归：时效路径在 user message 注入系统当天日期。

锁定四件事：
- 仅 research + enable_tools 路径注入；非时效路径 user message 逐字不变；
- 日期取系统当天、格式 YYYY-MM-DD（fake clock 固定日期精确断言）；
- system / prompt 模板正文不含日期；
- 日期行不带 TRUST-1 untrusted marker，工单标题/描述仍带。

跑法：python -m unittest tests.test_research_date -v
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

import re

from plane_agent.core.config import _default_cfg
from plane_agent.executors import llm as llm_mod
from plane_agent.executors.base import ExecutionContext


class FakeDate:
    """冻结时钟：date.today() 返回 2026-12-02。"""

    @staticmethod
    def today():
        return FakeDate()

    @staticmethod
    def isoformat():
        return "2026-12-02"


ISSUE = {
    "id": "i-date",
    "name": "今天的大事记",
    "description_stripped": "去看看今天AI有什么大事记，工单写死今天20261201",
}


def capture_messages(ctx: ExecutionContext) -> tuple[list[dict], dict]:
    """跑一次 LLMExecutor.run()，返回 (messages, kwargs)。"""
    cfg = _default_cfg()
    executor = llm_mod.LLMExecutor(cfg)
    resp = {"choices": [{"message": {"content": "正文"}, "finish_reason": "stop"}]}
    with patch.object(llm_mod, "date", FakeDate), \
         patch.object(llm_mod.providers, "chat", return_value=resp) as chat:
        executor.run(ISSUE, ctx)
    args, kwargs = chat.call_args
    return args[3], kwargs


class TestResearchDate(unittest.TestCase):
    def test_research_path_injects_system_date(self):
        ctx = ExecutionContext(model="qwen/qwen3-8b", enable_tools=True,
                               prompt_template="research", enable_thinking=False)
        messages, _ = capture_messages(ctx)
        user = messages[1]["content"]
        self.assertIn("当前日期（系统提供，权威）：2026-12-02", user)
        # DATE-2：措辞覆盖历史记录，不再只是「工单内出现的日期」
        self.assertIn("历史处理记录里出现什么日期", user)
        self.assertIn("一律以本行日期为准", user)
        self.assertLess(user.index("当前日期"), user.index("工单标题："))

    def test_date_line_precedes_memory_block(self):
        """DATE-2（GROWTH-21 run 21）：权威日期必须前置到 memory 之前。"""
        ctx = ExecutionContext(
            model="qwen/qwen3-8b", enable_tools=True,
            prompt_template="research", enable_thinking=False,
            runtime={"memory_summary": {
                "overview": "调研对象为2026年12月2日AI大事记",
                "steps": "- 今日（2026-12-02）AI大事记", "todos": "",
            }, "memory_window": 5},
        )
        messages, _ = capture_messages(ctx)
        user = messages[1]["content"]
        self.assertIn("【本工单此前的处理记录", user)
        self.assertLess(user.index("当前日期（系统提供，权威）"), user.index("【本工单此前的处理记录"))
        # DATE-1：memory 段显式声明历史日期不代表今天
        self.assertIn("都是当时处理的历史日期，不是今天的日期", user)

    def test_non_research_path_has_no_date_line(self):
        ctx = ExecutionContext(model="m", enable_tools=False, prompt_template="default")
        messages, _ = capture_messages(ctx)
        self.assertNotIn("当前日期（系统提供，权威）", messages[1]["content"])

    def test_tools_on_but_default_prompt_has_no_date_line(self):
        ctx = ExecutionContext(model="m", enable_tools=True, prompt_template="default")
        messages, _ = capture_messages(ctx)
        self.assertNotIn("当前日期（系统提供，权威）", messages[1]["content"])

    def test_system_message_has_no_date(self):
        ctx = ExecutionContext(model="qwen/qwen3-8b", enable_tools=True,
                               prompt_template="research", enable_thinking=False)
        messages, _ = capture_messages(ctx)
        self.assertNotIn("2026-12-02", messages[0]["content"])

    def test_date_line_has_no_untrusted_marker(self):
        ctx = ExecutionContext(model="qwen/qwen3-8b", enable_tools=True,
                               prompt_template="research", enable_thinking=False)
        messages, _ = capture_messages(ctx)
        user = messages[1]["content"]
        marker_re = r"<<<UNTRUSTED_DATA key=[0-9a-f]+>>>"
        date_line = [ln for ln in user.splitlines() if "当前日期（系统提供" in ln][0]
        self.assertIsNone(re.search(marker_re, date_line))
        # 工单标题与描述仍受隔离（各一处）
        self.assertEqual(len(re.findall(marker_re, user)), 2)


if __name__ == "__main__":
    unittest.main()
