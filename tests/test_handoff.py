"""TRUST-2 回归测试：弃答出口（移交而非拒绝）。

断言机器判定结果被转成给用户看的待核实清单、评论文案不含失败/堆栈字样、
verify 事件仅在弃答路径带 abstained，且不调用 LLM 生成移交文本。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.verifier import Finding, findings_to_handoff  # noqa: E402
from plane_agent.core.worker import Worker  # noqa: E402
from plane_agent.executors.base import ExecutionContext  # noqa: E402
from tests.eval_agent import run_case  # noqa: E402

ISSUE = {
    "id": "issue-handoff-1",
    "name": "泛化标题：整理三条建议",
    "description_stripped": "请给出三条建议，每条注明理由。",
    "description_html": "",
}
SHORT_OUTPUT = "第一条建议是关于流程优化的详细说明，包含充分的理由和预期效果描述。"


def _worker(store) -> Worker:
    cfg = {
        "plane": {"agent_user_id": "bot-1"},
        "agent": {"reflection_rounds": 1, "reflection_min_findings": 1},
        "llm": {
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key": "lm-studio",
            "default_model": "local-model",
            "max_tokens": 400,
        },
    }
    return Worker(cfg, mock.Mock(), store)


def _verify_payloads(store) -> dict:
    calls = [c for c in store.log_event.call_args_list if c.args and c.args[0] == "verify"]
    return {c.kwargs["payload"]["stage"]: c.kwargs["payload"] for c in calls}


class TestFindingsToHandoff(unittest.TestCase):
    def test_three_findings_produce_three_handoff_lines_with_evidence(self):
        findings = [
            Finding("too_short", "产出内容过短。", "实际 5 字，期望 ≥20 字"),
            Finding("missing_item", "工单要求 3 条。", "实际 1 条，期望 3 条"),
            Finding("format_mismatch", "格式不符。", "实际含围栏，期望纯文本"),
        ]
        with mock.patch("plane_agent.models.providers.chat",
                        side_effect=AssertionError("移交文本不得调用 LLM")):
            text = findings_to_handoff(findings)
        lines = text.splitlines()
        self.assertEqual(sum(1 for ln in lines if ln.startswith("待核实：")), 3)
        self.assertIn("实际 5 字，期望 ≥20 字", text)
        self.assertIn("工单要求 3 条。", text)
        self.assertEqual(lines[-1], "以上由自动校验给出，未采信模型自述。")


class TestHandoffComments(unittest.TestCase):
    def test_verification_failure_comment_lists_concrete_findings(self):
        case = {
            "id": "handoff-verify-1",
            "name": "二次校验仍失败应移交具体待核实项",
            "input": {
                "name": "泛化标题：整理三条建议",
                "description": "请给出三条建议，每条注明理由。",
                "executor_output": SHORT_OUTPUT,
                "revised_output": "仍然只有第一条建议这一条内容，没有补齐另外两条建议，理由说明也不够充分。",
                "state": "ready",
            },
            "expect": {"state": "backlog", "review_state_patched": False},
        }
        result = run_case(case)
        self.assertTrue(result["ok"], result["diffs"])
        text = result["observed"]["all_text"]
        self.assertIn("需要你确认几点", text)
        self.assertIn("待核实：", text)
        self.assertIn("工单要求 3 条", text)
        self.assertIn("以上由自动校验给出，未采信模型自述", text)
        self.assertNotIn("失败", text)
        self.assertNotIn("堆栈", text)
        self.assertNotIn("Traceback", text)

    def test_too_short_comment_shows_actual_chars_and_threshold(self):
        case = {
            "id": "handoff-short-1",
            "name": "过短产出应给出字数与门槛",
            "input": {
                "name": "泛化标题：写一份报告",
                "description": "请写一份关于某个主题的详尽报告，包含背景、分析和建议三部分。",
                "executor_output": "好的",
                "state": "ready",
            },
            "expect": {"state": "backlog", "review_state_patched": False},
        }
        result = run_case(case)
        self.assertTrue(result["ok"], result["diffs"])
        text = result["observed"]["all_text"]
        self.assertIn("需要你确认几点", text)
        self.assertIn("待核实：产出正文 2 字", text)
        self.assertIn("低于 20 字门槛", text)
        self.assertIn("太短", text)


class TestAbstainEvent(unittest.TestCase):
    def test_abstained_only_on_failure_stages(self):
        store = mock.Mock()
        resp = {
            "choices": [{
                "message": {"content": "仍然只有第一条建议这一条内容，没有补齐另外两条建议。"}
            }]
        }
        with mock.patch("plane_agent.models.providers.chat", return_value=resp):
            _, ok = _worker(store)._reflection_loop(ISSUE, SHORT_OUTPUT, ExecutionContext(), 1, "pv")
        self.assertFalse(ok)
        stages = _verify_payloads(store)
        self.assertNotIn("abstained", stages["initial"])
        self.assertTrue(stages["after_reflection"]["abstained"])

    def test_reflection_error_stage_is_abstained(self):
        store = mock.Mock()
        with mock.patch("plane_agent.models.providers.chat", side_effect=RuntimeError("offline")):
            _, ok = _worker(store)._reflection_loop(ISSUE, SHORT_OUTPUT, ExecutionContext(), 2, "pv")
        self.assertFalse(ok)
        stages = _verify_payloads(store)
        self.assertTrue(stages["reflection_error"]["abstained"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
