"""ADV-3 回归测试：ACI 工具注册表 + 参数校验 + 定向重试 + fail loud。

跑法：python -m unittest tests/test_tool_registry.py -v
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.executors.base import ExecutionContext  # noqa: E402
from plane_agent.executors.llm import LLMExecutor  # noqa: E402
from plane_agent.models import providers  # noqa: E402
from plane_agent.tools import registry  # noqa: E402
from plane_agent.tools import web_search as web_search_backend  # noqa: E402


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


class TestToolDefs(unittest.TestCase):
    def test_all_tools_registered_with_enum_and_small_params(self):
        runtime = {"states": [{"id": "s1", "name": "Ready for AI"}, {"id": "s2", "name": "Done"}]}
        defs = registry.tool_defs(runtime)
        names = [d["function"]["name"] for d in defs]
        self.assertEqual(set(names), {"web_search", "read_issue", "set_state", "add_comment"})
        for d in defs:
            params = d["function"]["parameters"]
            self.assertLessEqual(len(params.get("required", [])), 3)
        # set_state 的 state 用 enum 且来自运行时状态
        set_state = next(d for d in defs if d["function"]["name"] == "set_state")
        self.assertEqual(
            set(set_state["function"]["parameters"]["properties"]["state"]["enum"]),
            {"Ready for AI", "Done"},
        )
        read_issue = next(d for d in defs if d["function"]["name"] == "read_issue")
        self.assertTrue(
            read_issue["function"]["parameters"]["properties"]["fields"]["items"]["enum"]
        )

    def test_validate_state_enum(self):
        runtime = {"states": [{"id": "s1", "name": "Ready for AI"}]}
        self.assertIsNone(registry.validate("set_state", {"issue_id": "i", "state": "Ready for AI"}, runtime))
        err = registry.validate("set_state", {"issue_id": "i", "state": "瞎编的状态"}, runtime)
        self.assertIsNotNone(err)
        self.assertIn("必须是以下之一", err)


class TestWebSearchNoRegression(unittest.TestCase):
    def test_no_key_returns_degrade_text_not_exception(self):
        result = web_search_backend.web_search("泛化查询", {"web_search": {"api_key": ""}})
        self.assertIn("未配置", result)
        self.assertIn("不要编造", result)

    def test_configured_key_dispatch_through_registry(self):
        fake_resp = mock.MagicMock()
        fake_resp.__enter__ = mock.Mock(return_value=fake_resp)
        fake_resp.__exit__ = mock.Mock(return_value=False)
        fake_resp.read.return_value = json.dumps({
            "answer": "摘要", "results": [{"title": "标题", "url": "https://example.com", "content": "正文"}]
        }).encode()
        cfg = {"web_search": {"api_key": "fake-key", "max_chars": 4000}}
        with mock.patch("plane_agent.tools.web_search.urllib.request.urlopen", return_value=fake_resp):
            out = registry.dispatch("web_search", {"query": "泛化查询"}, cfg, None)
        self.assertIn("泛化查询", out)
        self.assertIn("标题", out)


class TestToolLoop(unittest.TestCase):
    def setUp(self):
        self.executor = LLMExecutor({"llm": {"base_url": "http://x", "api_key": "k", "model": "m"}})
        self.runtime = {"states": [{"id": "s1", "name": "Ready for AI"}]}

    def _run_chat(self, choices):
        with mock.patch("plane_agent.executors.llm.providers.chat", side_effect=choices) as chat:
            return self.executor._chat_with_tools(
                "http://x", "k", "m", [], 100, 0.3, False, True, self.runtime
            ), chat

    def test_bad_args_get_one_retry_then_succeed(self):
        # 第一次参数非法 → 第二次模型改正 → 收敛
        choices = [
            {"choices": [choice([tool_call("set_state", {"issue_id": "i", "state": "瞎编"})])]},
            {"choices": [choice([], content="已完成")]},
        ]
        (final, rounds), chat = self._run_chat(choices)
        self.assertEqual(rounds, 1)
        self.assertIn("已完成", final["message"]["content"])
        self.assertEqual(chat.call_count, 2)
        # 回填给模型的第一条 tool 消息里必须带明确错误
        second_messages = chat.call_args_list[1].kwargs.get("messages") or chat.call_args_list[1][0][3]
        tool_msgs = [m for m in second_messages if m.get("role") == "tool"]
        self.assertTrue(any("参数错误" in m["content"] for m in tool_msgs))

    def test_bad_args_twice_fails_loud(self):
        choices = [
            {"choices": [choice([tool_call("set_state", {"issue_id": "i"})])]},
            {"choices": [choice([tool_call("set_state", {"issue_id": "i"})])]},
        ]
        with self.assertRaises(providers.LLMError) as ctx:
            self._run_chat(choices)
        self.assertIn("连续两次不合法", str(ctx.exception))

    def test_round_limit_prompts_convergence(self):
        # 每轮都调工具，超过 MAX_TOOL_ROUNDS 后应提示收敛并给出结论
        from plane_agent.executors.llm import MAX_TOOL_ROUNDS
        calls = [
            {"choices": [choice([tool_call("web_search", {"query": f"q{i}"}, call_id=f"c{i}")])]}
            for i in range(MAX_TOOL_ROUNDS + 1)
        ]
        calls.append({"choices": [choice([], content="基于已有信息 conclude")]})
        (final, rounds), chat = self._run_chat(calls)
        self.assertEqual(rounds, MAX_TOOL_ROUNDS)
        self.assertIn("conclude", final["message"]["content"])
        # 倒数第二次请求里应含收敛提示
        last_kwargs = chat.call_args_list[-1]
        msgs = last_kwargs.kwargs.get("messages") or last_kwargs[0][3]
        self.assertTrue(any("轮次上限" in str(m.get("content", "")) for m in msgs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
