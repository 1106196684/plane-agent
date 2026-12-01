"""TRUST-3 回归测试：动作可撤销分级。

断言分级表、独立查询函数、tool_defs 的 OpenAI schema 未被污染、
工具调用记录进入 runtime、结论评论按实际调用追加可撤销性提示。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.core.worker import Worker  # noqa: E402
from plane_agent.executors.llm import LLMExecutor  # noqa: E402
from plane_agent.tools.registry import REVERSIBILITY, reversibility_of, tool_defs  # noqa: E402
from tests.eval_agent import EvalPlane, PROJECT, STATES, make_worker, stop_patchers  # noqa: E402

OUTPUT = "第一条建议及其理由说明。第二条建议及其理由说明。第三条建议及其理由说明。"
CFG = {
    "llm": {
        "base_url": "http://127.0.0.1:1234/v1",
        "api_key": "lm-studio",
        "default_model": "local-model",
        "max_tokens": 400,
    },
    "agent": {},
}


def _issue() -> dict:
    return {
        "id": "issue-rev-1",
        "name": "泛化标题：整理三条建议",
        "description_html": "<p>请给出三条建议，每条注明理由。</p>",
        "description_stripped": "请给出三条建议，每条注明理由。",
        "sequence_id": 1,
        "state": "st-ready",
        "assignees": ["bot-1"],
        "updated_at": "2026-12-01T00:00:00+00:00",
    }


class RecordingExecutor:
    def __init__(self, tools: list[str] | None = None) -> None:
        self.tools = tools or []
        self.calls = 0

    def run(self, issue, ctx) -> str:
        self.calls += 1
        if self.tools:
            ctx.runtime.setdefault("tool_calls_done", []).extend(self.tools)
        return OUTPUT


def _run_and_collect_comments(tools: list[str] | None) -> str:
    issue = _issue()
    plane = EvalPlane(issue)
    store = StateStore(Path(tempfile.mkdtemp()) / "agent.db")
    worker = make_worker(plane, store, RecordingExecutor(tools))
    try:
        worker.handle_issue(PROJECT, issue, STATES)
        worker.flush_outbox()
    finally:
        stop_patchers(worker)
    return "\n".join(plane.comments_added)


class TestReversibilityTable(unittest.TestCase):
    def test_four_tools_have_expected_levels(self):
        self.assertEqual(REVERSIBILITY, {
            "web_search": "read_only",
            "read_issue": "read_only",
            "set_state": "reversible",
            "add_comment": "irreversible",
        })

    def test_reversibility_of_known_and_unknown(self):
        self.assertEqual(reversibility_of("add_comment"), "irreversible")
        self.assertEqual(reversibility_of("web_search"), "read_only")
        self.assertEqual(reversibility_of("set_state"), "reversible")
        self.assertEqual(reversibility_of("not_a_tool"), "unknown")

    def test_tool_defs_schema_not_polluted(self):
        defs = tool_defs({})
        self.assertEqual(len(defs), 4)
        for d in defs:
            self.assertNotIn("reversibility", d["function"])

    def test_note_empty_without_calls_and_both_hints_with_calls(self):
        cfg = {"plane": {"agent_user_id": "bot-1"}, "agent": {"ready_state": "Ready for AI"}}
        worker = Worker(cfg, mock.Mock(), mock.Mock())
        self.assertEqual(worker._reversibility_note(None), "")
        self.assertEqual(worker._reversibility_note({"tool_calls_done": []}), "")
        note = worker._reversibility_note({"tool_calls_done": ["set_state", "add_comment"]})
        self.assertIn("本次状态变更可改回：把工单拖回 Ready for AI", note)
        self.assertIn("本次评论已发出，无法撤回", note)


class TestToolCallRecording(unittest.TestCase):
    def test_dispatched_tool_name_is_written_to_runtime(self):
        runtime: dict = {}
        tool_resp = {
            "choices": [{
                "message": {
                    "tool_calls": [{
                        "id": "call-1",
                        "function": {"name": "web_search", "arguments": '{"query":"topic"}'},
                    }]
                },
                "finish_reason": "tool_calls",
            }]
        }
        final = {"choices": [{"message": {"content": OUTPUT}, "finish_reason": "stop"}]}
        captured: list[list[dict]] = []

        def fake_chat(*args, **kwargs):
            captured.append(args[3])
            return tool_resp if len(captured) == 1 else final

        with mock.patch("plane_agent.models.providers.chat", side_effect=fake_chat), \
             mock.patch("plane_agent.tools.registry.dispatch", return_value="搜索结果"):
            LLMExecutor(CFG)._chat_with_tools(
                "base", "key", "model", [{"role": "user", "content": "任务"}],
                400, 0.3, False, True, runtime,
            )
        self.assertEqual(runtime.get("tool_calls_done"), ["web_search"])


class TestConclusionHints(unittest.TestCase):
    def test_both_write_tools_produce_two_hints(self):
        text = _run_and_collect_comments(["set_state", "add_comment"])
        self.assertIn("本次状态变更可改回：把工单拖回 Ready for AI", text)
        self.assertIn("本次评论已发出，无法撤回；如需更正请追加评论说明", text)

    def test_no_write_tools_produces_no_hint(self):
        text = _run_and_collect_comments([])
        self.assertNotIn("本次状态变更可改回", text)
        self.assertNotIn("无法撤回", text)
        self.assertIn("已完成，请过目", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
