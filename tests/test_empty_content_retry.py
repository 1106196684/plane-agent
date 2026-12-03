"""RT-1 回归：概率性空正文用一次整段重试兜住，第 2 次仍空才 fail-loud。

跑法：python -m unittest tests.test_empty_content_retry -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.executors.base import ExecutionContext  # noqa: E402
from plane_agent.executors.llm import LLMExecutor  # noqa: E402
from plane_agent.models import providers  # noqa: E402

ISSUE = {"id": "i-empty", "name": "写五条大事记", "description": "写五条大事记"}
CFG = {"llm": {"base_url": "x"}, "agent": {}}


def choice(content: str, reasoning: str = "", finish: str = "stop") -> tuple:
    """模拟 _chat_with_tools 的返回 (单个 choice, tool_rounds)。"""
    return ({
        "message": {"content": content, "reasoning_content": reasoning},
        "finish_reason": finish,
    }, 0)


def run_with(choices: list[dict]):
    """返回 (mock 句柄容器, run 闭包)；patch 留在闭包内，避免 with 退出后失效。"""
    ex = LLMExecutor(CFG)
    box: dict = {}

    def run():
        it = iter(choices)

        def take(*_args, **_kwargs):
            return next(it)

        with mock.patch.object(ex, "_chat_with_tools", side_effect=take) as m:
            box["m"] = m
            return ex.run(ISSUE, ExecutionContext(model="m", max_tokens=6000))

    return box, run


class TestEmptyContentRetry(unittest.TestCase):
    def test_A1_empty_then_content_returns_second_and_calls_twice(self):
        box, run = run_with([
            choice("", reasoning="想了很久但没写出正文"),
            choice("第一条\n第二条"),
        ])
        self.assertEqual(run(), "第一条\n第二条")
        self.assertEqual(box["m"].call_count, 2)

    def test_A2_both_empty_raises_same_message_and_calls_twice(self):
        box, run = run_with([choice("", reasoning="思考中"), choice("", reasoning="又思考")])
        with self.assertRaises(providers.LLMError) as ctx:
            run()
        self.assertEqual(box["m"].call_count, 2)
        msg = str(ctx.exception)
        self.assertIn("模型把 token 全用在思考上了", msg)
        self.assertIn("换非思考模型、调大 max_tokens，或在路由里设 enable_thinking=false", msg)

    def test_A3_pure_empty_without_reasoning_also_retries(self):
        box, run = run_with([choice(""), choice("正文在此")])
        self.assertEqual(run(), "正文在此")
        self.assertEqual(box["m"].call_count, 2)

    def test_A3_pure_empty_twice_raises_model_empty_message(self):
        box, run = run_with([choice(""), choice("")])
        with self.assertRaises(providers.LLMError) as ctx:
            run()
        self.assertEqual(box["m"].call_count, 2)
        self.assertIn("模型返回了空内容", str(ctx.exception))

    def test_A4_nonempty_and_truncated_unchanged(self):
        # 非空正文不触发重试
        box, run = run_with([choice("一次到位")])
        self.assertEqual(run(), "一次到位")
        self.assertEqual(box["m"].call_count, 1)
        # truncated 且预算 6000：保持原 fail-loud 文案 + 1 次调用（不走旧 budget<4000 分支）
        box2, run2 = run_with([choice("被截断的内容", finish="length")])
        self.assertIn("结果达到长度上限被截断", run2())
        self.assertEqual(box2["m"].call_count, 1)

    def test_A5_retry_log_is_searchable(self):
        _, run = run_with([choice("", reasoning="r"), choice("ok")])
        with self.assertLogs("plane-agent", level="INFO") as cap:
            run()
        hits = [m for m in cap.output if "空正文" in m and "attempt=0" in m]
        self.assertTrue(hits, f"未找到空正文重试日志: {cap.output}")
        self.assertIn("reasoning=非空", hits[0])


if __name__ == "__main__":
    unittest.main()
