"""第三轮收尾验收回归：FIX-2 prompt 对齐 / FIX-3 步骤级熔断 / FIX-4 配置默认值。

跑法：python -m unittest tests.test_final_fixes -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.config import load_config  # noqa: E402
from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.executors.llm import DEFAULT_SYSTEM, LLMExecutor  # noqa: E402
from plane_agent.models import providers  # noqa: E402

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "plane_agent" / "prompts"


def tool_call(name: str, args: dict, call_id: str = "call_1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def choice(tool_calls=None, content: str = "") -> dict:
    return {
        "message": {"content": content, "tool_calls": tool_calls or []},
        "finish_reason": "stop" if not tool_calls else "tool_calls",
    }


class TestFix2PromptAlignment(unittest.TestCase):
    def test_default_system_exactly_matches_default_md(self):
        """严格逐行比对（含空行）——hygiene 测试用的是过滤空行的归一化版本。"""
        md = (PROMPTS_DIR / "default.md").read_text(encoding="utf-8").strip()
        self.assertEqual(DEFAULT_SYSTEM.strip().splitlines(), md.splitlines())

    def test_no_fences_in_both_system_prompts(self):
        from plane_agent.core.triage import TRIAGE_SYSTEM

        for text in (DEFAULT_SYSTEM, TRIAGE_SYSTEM):
            self.assertNotIn("```", text)


class TestFix3ArgsStepBreaker(unittest.TestCase):
    def _runtime_with_store(self):
        store = StateStore(Path(tempfile.mkdtemp()) / "events.db")
        return store, {
            "states": [{"id": "s1", "name": "Ready for AI"}],
            "store": store,
            "run_id": 1,
            "issue": {"id": "issue-1"},
            "prompt_ver": "abc12345",
        }

    def test_two_consecutive_arg_errors_log_and_emit(self):
        """连续 2 次参数错误：熔断日志 + error 事件(error_kind=args) + 保持 fail loud。"""
        store, runtime = self._runtime_with_store()
        ex = LLMExecutor({
            "llm": {"base_url": "http://x", "api_key": "k", "model": "m"},
            "agent": {},
        })
        # set_state 缺 state 必填参数 → 参数错误
        illegal = {"choices": [choice([tool_call("set_state", {"issue_id": "i"})])]}
        with mock.patch(
            "plane_agent.executors.llm.providers.chat", side_effect=[illegal, illegal]
        ):
            with self.assertLogs("plane-agent", level="ERROR") as logs:
                with self.assertRaises(providers.LLMError):
                    ex._chat_with_tools("http://x", "k", "m", [], 100, 0.3, False, True, runtime)

        self.assertTrue(
            any("熔断[步骤级]" in line for line in logs.output),
            f"未见步骤级熔断日志: {logs.output}",
        )
        err_events = [e for e in store.events() if e["kind"] == "error"]
        payloads = [json.loads(e["payload"]) for e in err_events]
        self.assertTrue(
            any(p.get("error_kind") == "args" for p in payloads),
            f"未见 error_kind=args 的事件: {payloads}",
        )

    def test_exec_failure_still_converges(self):
        """执行失败仍走原有收敛路径，error_kind 标为 exec，语义不回退。"""
        store, runtime = self._runtime_with_store()
        ex = LLMExecutor({"llm": {"base_url": "http://x", "api_key": "k"}, "agent": {}})
        calls = [
            {"choices": [choice([tool_call("read_issue", {"issue_id": "i", "fields": ["title"]}, "c1")])]},
            {"choices": [choice([tool_call("read_issue", {"issue_id": "i", "fields": ["title"]}, "c2")])]},
            {"choices": [choice([], content="基于已有信息的结论")]},
        ]
        with mock.patch("plane_agent.executors.llm.providers.chat", side_effect=calls), mock.patch(
            "plane_agent.executors.llm.tool_registry.dispatch",
            return_value="工具执行失败：后端不可用，请如实说明，不要编造结果",
        ):
            final, _rounds = ex._chat_with_tools(
                "http://x", "k", "m", [], 100, 0.3, False, True, runtime
            )
        self.assertIn("结论", final["message"]["content"])
        payloads = [json.loads(e["payload"]) for e in store.events() if e["kind"] == "error"]
        self.assertTrue(any(p.get("error_kind") == "exec" for p in payloads))


class TestFix4ConfigDefaults(unittest.TestCase):
    EXPECTED = {
        "verify_state_after_write": True,
        "max_tool_calls": 4,  # MAX-1：工具回填控峰值，6→4
        "max_run_seconds": 900,
        "max_state_mismatches": 2,
        "memory_window": 5,
        "reflection_rounds": 1,
        "reflection_min_findings": 1,
    }

    def test_old_config_inherits_all_defaults(self):
        p = Path(tempfile.mkdtemp()) / "old.json"
        p.write_text(json.dumps({
            "plane": {
                "base_url": "http://x", "workspace_slug": "w",
                "agent_user_id": "b", "api_token": "t",
            },
            "agent": {"poll_seconds": 15},
        }), encoding="utf-8")
        cfg = load_config(p)
        for key, val in self.EXPECTED.items():
            self.assertEqual(cfg["agent"].get(key, "<缺失>"), val, f"{key} 缺默认值")
        self.assertEqual(cfg["agent"]["poll_seconds"], 15, "用户显式值应保留")

    def test_explicit_override_wins(self):
        p = Path(tempfile.mkdtemp()) / "over.json"
        p.write_text(json.dumps({"agent": {"reflection_rounds": 0, "max_tool_calls": 3}}), encoding="utf-8")
        cfg = load_config(p)
        self.assertEqual(cfg["agent"]["reflection_rounds"], 0)
        self.assertEqual(cfg["agent"]["max_tool_calls"], 3)
        self.assertEqual(cfg["agent"]["memory_window"], 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
