"""A3 前置：provider usage 采集。

- prompt_tokens 取各轮峰值（messages 逐轮累积），completion_tokens 累加；
- 写入 ctx.runtime 供 run 结束后带 run_id 落事件；
- 工具循环内 emit 的 llm_usage 事件 payload 不得被 _safe_payload 脱敏成 <hidden>。

跑法：python -m unittest tests.test_llm_usage -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.executors.llm import LLMExecutor, _collect_usage  # noqa: E402


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


def resp(prompt: int, completion: int, content: str = "done", tool=False) -> dict:
    msg = {"content": content, "tool_calls": []}
    if tool:
        msg["tool_calls"] = [{
            "id": "call_1", "type": "function",
            "function": {"name": "read_issue", "arguments": json.dumps({"issue_id": "i", "fields": ["title"]})},
        }]
    return {
        "choices": [{"message": msg, "finish_reason": "tool_calls" if tool else "stop"}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
    }


class TestCollectUsage(unittest.TestCase):
    def test_prompt_peak_takes_max_not_last(self):
        runtime: dict = {}
        _collect_usage(resp(500, 100), runtime)
        _collect_usage(resp(1200, 200), runtime)
        _collect_usage(resp(900, 50), runtime)  # 末轮变小，峰值仍是 1200
        self.assertEqual(runtime["prompt_tokens_peak"], 1200)
        self.assertEqual(runtime["completion_tokens_total"], 350)

    def test_payload_keys_survive_safe_payload(self):
        payload = _collect_usage(resp(640, 128), {})
        self.assertEqual(payload["prompt"], 640)
        self.assertEqual(payload["completion"], 128)
        self.assertEqual(payload["peak_prompt"], 640)
        # 事件 payload 过 _safe_payload 后必须还能读到数字
        # _safe_payload 会把值统一转成字符串，A3 读事件时需 int() 还原
        clean = json.loads(StateStore._safe_payload(payload))
        self.assertEqual(clean["prompt"], "640")
        self.assertEqual(int(clean["prompt"]), 640)
        self.assertNotIn("<hidden>", clean.values())

    def test_missing_or_malformed_usage_is_noop(self):
        runtime: dict = {}
        self.assertEqual(_collect_usage({}, runtime), {})
        self.assertEqual(_collect_usage({"usage": {"prompt_tokens": "x"}}, runtime), {})
        self.assertEqual(_collect_usage({"usage": "bad"}, runtime), {})
        self.assertEqual(runtime, {})

    def test_runtime_none_still_returns_payload(self):
        payload = _collect_usage(resp(300, 30), None)
        self.assertEqual(payload["prompt"], 300)
        self.assertEqual(payload["peak_prompt"], 300)


class TestUsageEventInLoop(unittest.TestCase):
    def test_each_round_emits_llm_usage_with_peak(self):
        store = new_store()
        runtime = {
            "store": store,
            "issue": {"id": "i-usage", "name": "n"},
        }
        ex = LLMExecutor({"llm": {"base_url": "x"}, "agent": {}})
        # 前两轮带 tool_calls 驱动循环，第三轮收尾；每轮 usage 不同。
        choices = [resp(500, 60, tool=True), resp(1300, 70, tool=True), resp(800, 10)]
        with mock.patch("plane_agent.executors.llm.providers.chat", side_effect=choices), \
             mock.patch("plane_agent.executors.llm.tool_registry.dispatch", return_value="ok"):
            ex._chat_with_tools("x", "k", "m", [], 100, 0.3, False, True, runtime)
        events = store.events_by_kinds(("llm_usage",))
        self.assertEqual(len(events), 3)
        payloads = [json.loads(e["payload"]) for e in events]
        # 事件 payload 经 _safe_payload 后数字转为字符串，A3 读取时按 int() 还原
        self.assertEqual([int(p["prompt"]) for p in payloads], [500, 1300, 800])
        self.assertEqual(runtime["prompt_tokens_peak"], 1300)
        self.assertEqual(runtime["completion_tokens_total"], 140)
        self.assertEqual(int(payloads[-1]["peak_prompt"]), 1300)
        store.close()

    def test_no_store_still_writes_runtime_peak(self):
        runtime: dict = {}
        ex = LLMExecutor({"llm": {"base_url": "x"}, "agent": {}})
        with mock.patch("plane_agent.executors.llm.providers.chat", return_value=resp(700, 20)):
            ex._chat_with_tools("x", "k", "m", [], 100, 0.3, False, False, runtime)
        self.assertEqual(runtime["prompt_tokens_peak"], 700)


if __name__ == "__main__":
    unittest.main(verbosity=2)
