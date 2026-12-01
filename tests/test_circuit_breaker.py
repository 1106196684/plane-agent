"""OPT-3 回归测试：三级熔断（步骤级 / 预算级 / 语义级）。

跑法：python -m unittest tests/test_circuit_breaker.py -v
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
from plane_agent.executors.llm import LLMExecutor  # noqa: E402
from plane_agent.models import providers  # noqa: E402


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


def tool_call(name: str, args: dict | str, call_id: str = "call_1") -> dict:
    raw = args if isinstance(args, str) else json.dumps(args)
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": raw},
    }


def choice(tool_calls=None, content="") -> dict:
    return {
        "message": {"content": content, "tool_calls": tool_calls or []},
        "finish_reason": "stop" if not tool_calls else "tool_calls",
    }


class TestStepCircuit(unittest.TestCase):
    """步骤级：同一工具连续 2 次执行失败 → 收敛，不再调工具。"""

    def test_two_consecutive_exec_failures_converge(self):
        ex = LLMExecutor({"llm": {"base_url": "x"}, "agent": {}})
        runtime = {"states": [], "issue": {"id": "i", "name": "n", "description": "d"}}
        # dispatch 恒返回"工具执行失败..."，模型两轮都调同一工具，第三次应给结论
        choices = [
            {"choices": [choice([tool_call("read_issue", {"issue_id": "i", "fields": ["title"]}, "c1")])]},
            {"choices": [choice([tool_call("read_issue", {"issue_id": "i", "fields": ["title"]}, "c2")])]},
            {"choices": [choice([], content="基于已有信息给结论")]},
        ]
        with mock.patch("plane_agent.executors.llm.providers.chat", side_effect=choices) as chat, \
             mock.patch("plane_agent.executors.llm.tool_registry.dispatch",
                        return_value="工具执行失败：后端异常"):
            final, rounds = ex._chat_with_tools(
                "x", "k", "m", [], 100, 0.3, False, True, runtime
            )
        self.assertIn("结论", final["message"]["content"])
        # 收敛提示出现在最后一次请求里
        msgs = chat.call_args_list[-1][0][3]
        self.assertTrue(any("连续" in str(m.get("content", "")) for m in msgs))
        self.assertEqual(chat.call_count, 3)  # 两次失败 + 一次收敛，没有第 3 次工具调用


class TestBudgetCircuit(unittest.TestCase):
    """预算级：调用次数 + 墙钟时间双上限。"""

    def test_max_tool_calls_converges(self):
        cfg = {"llm": {"base_url": "x"}, "agent": {"max_tool_calls": 2}}
        ex = LLMExecutor(cfg)
        # max_tool_calls=2：两次工具调用后收敛，第 3 次 ask 必须返回结论
        choices = [
            {"choices": [choice([tool_call("web_search", {"query": "q"}, "c1")])]},
            {"choices": [choice([tool_call("web_search", {"query": "q"}, "c2")])]},
            {"choices": [choice([], content="已达上限后的结论")]},
        ]
        with mock.patch("plane_agent.executors.llm.providers.chat", side_effect=choices) as chat, \
             mock.patch("plane_agent.executors.llm.tool_registry.dispatch",
                        return_value="搜索结果：无"):
            final, rounds = ex._chat_with_tools(
                "x", "k", "m", [], 100, 0.3, False, True, {"states": []}
            )
        self.assertIn("结论", final["message"]["content"])
        # 达次数上限后收敛，不会再调工具
        self.assertLessEqual(chat.call_count, 4)

    def test_max_run_seconds_converges(self):
        cfg = {"llm": {"base_url": "x"}, "agent": {"max_run_seconds": 1}}
        ex = LLMExecutor(cfg)
        choices = [{"choices": [choice([], content="超时后结论")]}]
        ticks = [0.0, 5.0, 5.0]  # 第一次循环前就超 1s
        with mock.patch("plane_agent.executors.llm.providers.chat", side_effect=choices) as chat, \
             mock.patch("plane_agent.executors.llm.time.monotonic", side_effect=ticks):
            final, rounds = ex._chat_with_tools(
                "x", "k", "m", [], 100, 0.3, False, True, {"states": []}
            )
        self.assertIn("超时后结论", final["message"]["content"])

    def test_defaults_do_not_break_old_config(self):
        ex = LLMExecutor({"llm": {"base_url": "x"}})  # 无 agent 段
        choices = [{"choices": [choice([], content="ok")]}]
        with mock.patch("plane_agent.executors.llm.providers.chat", side_effect=choices):
            final, _ = ex._chat_with_tools(
                "x", "k", "m", [], 100, 0.3, False, True, {"states": []}
            )
        self.assertEqual(final["message"]["content"], "ok")


class TestSemanticCircuit(unittest.TestCase):
    """语义级：状态回读不符累计 2 次 → needs_human。"""

    def test_mismatch_threshold_marks_needs_human(self):
        store = new_store()
        self.assertFalse(store.record_state_mismatch("i-1", 2))
        newly = store.record_state_mismatch("i-1", 2)
        self.assertTrue(newly)  # 刚跨阈值
        self.assertTrue(store.is_needs_human("i-1"))
        # 已达人工态后不再重复累计
        self.assertFalse(store.record_state_mismatch("i-1", 2))

    def test_clear_needs_human_allows_retry(self):
        store = new_store()
        store.record_state_mismatch("i-1", 1)
        self.assertTrue(store.is_needs_human("i-1"))
        store.clear_needs_human("i-1")
        self.assertFalse(store.is_needs_human("i-1"))
        self.assertEqual(store.get_issue("i-1")["state_mismatch_count"], 0)

    def test_old_db_gets_columns(self):
        import sqlite3
        db = Path(tempfile.mkdtemp()) / "old.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE issues (issue_id TEXT PRIMARY KEY, project_id TEXT, "
                     "seq TEXT, done INTEGER DEFAULT 0, skipped TEXT, failed INTEGER DEFAULT 0, "
                     "seen_updated_at TEXT, updated_at TEXT)")
        conn.commit(); conn.close()
        store = StateStore(db)
        cols = [r[1] for r in store._conn.execute("PRAGMA table_info(issues)")]
        self.assertIn("needs_human", cols)
        self.assertIn("state_mismatch_count", cols)
        self.assertFalse(store.is_needs_human("any"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
