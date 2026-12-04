"""SRC 批回归：来源 URL 落盘、校验硬失败、生成侧锚定、回复路径继承与只读工具。

跑法：python -m unittest tests.test_source_links -v
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from plane_agent.core.config import _default_cfg
from plane_agent.core.state import StateStore
from plane_agent.core.verifier import extract_source_urls
from plane_agent.core.worker import Worker
from plane_agent.executors.llm import LLMExecutor
from plane_agent.tools import registry as tool_registry
from tests.eval_agent import PROJECT, STATES, EvalPlane, make_issue

CFG = {"llm": {"base_url": "http://x/v1"}, "agent": {}}

# run 27 场景的等价 fixture：搜索结果正文里有真实 URL，正文截断后也能抽到。
SEARCH_RESULT = (
    "标题：《Qwen4落地百问手册》内容摘录\n"
    "1. 搜狐报道：https://www.sohu.com/a/123456\n"
    "2. 牛学整理：http://www.niuxue.com/qwen4\n"
    "3. 微信公号：https://mp.weixin.qq.com/s/abc123\n"
    "（更多正文此处省略）"
)
URLS = extract_source_urls(SEARCH_RESULT)


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


def chat_response(content: str, tool_calls: list[dict] | None = None) -> dict:
    return {
        "choices": [{
            "message": {"content": content, "tool_calls": tool_calls or []},
            "finish_reason": "stop",
        }]
    }


def web_search_call(call_id: str = "c1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "web_search", "arguments": '{"query":"Qwen4 落地百问手册"}'},
    }


class TestSourceUrlGroundwork(unittest.TestCase):
    def test_extract_dedupes_and_keeps_order(self):
        self.assertEqual(URLS, [
            "https://www.sohu.com/a/123456",
            "http://www.niuxue.com/qwen4",
            "https://mp.weixin.qq.com/s/abc123",
        ])
        again = extract_source_urls(URLS + ["https://www.sohu.com/a/123456/"])
        self.assertEqual(again, URLS)  # 规范化后同一 URL 只保留一次

    def test_reply_sources_survive_restart(self):
        path = Path(tempfile.mkdtemp()) / "agent.db"
        store = StateStore(path)
        store.set_reply("i-1", "2026-12-03T00:00:00Z", "now")
        store.set_reply_sources("i-1", URLS)
        store.close()

        reopened = StateStore(path)
        row = reopened.get_reply("i-1")
        self.assertEqual(row["source_urls"], URLS)
        # 水位线刷新不能把来源链接冲掉
        reopened.set_reply("i-1", "2026-12-04T00:00:00Z", "later")
        self.assertEqual(reopened.get_reply("i-1")["source_urls"], URLS)


class TestSourceAnchor(unittest.TestCase):
    def _run_chat(self, runtime: dict | None, responses: list[dict], messages: list[dict],
                  *, use_tools: bool = False, times: int = 1):
        seen: list[dict] = []

        def fake_chat(*args, **kwargs):
            seen.append({
                "messages": [dict(m) for m in args[3]],
                "kwargs": kwargs,
            })
            return responses.pop(0)

        ex = LLMExecutor(CFG)
        with mock.patch("plane_agent.models.providers.chat", side_effect=fake_chat):
            for _ in range(times):
                ex._chat_with_tools(
                    "http://x/v1", "k", "m", messages, 100, 0.3,
                    False, use_tools, runtime,
                )
        return seen

    def test_anchor_injected_once_and_updated_in_place(self):
        rt = {"source_urls": ["https://a.com/x"]}
        messages = [
            {"role": "system", "content": "S"},
            {"role": "user", "content": "Q"},
        ]
        seen = self._run_chat(rt, [chat_response("ok"), chat_response("ok")], messages, times=2)
        anchors = [
            m for m in messages
            if m["role"] == "user" and m["content"].startswith("【交付前核对】")
        ]
        self.assertEqual(len(anchors), 1, "二次调用重复追加了锚定消息")
        self.assertIn("https://a.com/x", anchors[0]["content"])
        self.assertIs(messages[-1], anchors[0])  # 锚定消息位于 messages 末尾
        self.assertTrue(rt["_source_anchor_done"])

    def test_no_urls_or_no_runtime_does_not_inject(self):
        messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "Q"}]
        self._run_chat({}, [chat_response("ok")], messages)
        self.assertEqual(len(messages), 2)

        messages2 = [{"role": "system", "content": "S"}, {"role": "user", "content": "Q"}]
        self._run_chat(None, [chat_response("ok")], messages2)
        self.assertEqual(len(messages2), 2)

    def test_search_result_urls_land_in_runtime_and_anchor(self):
        rt: dict = {}
        messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "Q"}]

        def fake_dispatch(name, args, cfg, runtime, *, allowed=None):
            return SEARCH_RESULT

        with mock.patch.object(tool_registry, "dispatch", side_effect=fake_dispatch):
            seen = self._run_chat(
                rt,
                [chat_response("", [web_search_call()]), chat_response("正文见 https://a.com/x")],
                messages, use_tools=True,
            )

        self.assertEqual(rt["source_urls"], URLS)
        self.assertIn("web_search", rt["tool_calls_done"])
        final_messages = seen[-1]["messages"]
        user_texts = [
            str(m.get("content") or "") for m in final_messages if m.get("role") == "user"
        ]
        self.assertTrue(any("【交付前核对】" in t for t in user_texts))
        self.assertTrue(any(URLS[0] in t for t in user_texts))


class ReplyPlane:
    """可控评论列表的 Plane fake，只为回复路径测试服务。"""

    def __init__(self, comments: list[dict]) -> None:
        self.comments_list = comments
        self.added: list[str] = []

    def comments(self, project_id, issue_id):
        return list(self.comments_list)

    def add_comment(self, project_id, issue_id, html, parent=None):
        self.added.append(html)
        return f"c-{len(self.added)}"


class TestReplyPath(unittest.TestCase):
    def _comments(self) -> list[dict]:
        return [
            {
                "created_at": "2026-12-02T00:00:00Z",
                "comment_html": (
                    "<p>上次交付：第一条结论说明流程与依据，详见来源链接。"
                    "第二条结论说明风险与边界。第三条结论说明下一步建议。</p>"
                ),
            },
            {
                "created_at": "2026-12-04T00:00:00Z",
                "comment_html": "<p>链接呢？</p>",
            },
        ]

    def test_reply_inherits_sources_and_uses_read_only_tool_loop(self):
        store = new_store()
        store.set_reply("i-1", "2026-12-03T00:00:00Z", "now")
        store.set_reply_sources("i-1", URLS)
        plane = ReplyPlane(self._comments())
        cfg = _default_cfg()
        cfg["plane"]["agent_user_id"] = "bot-1"
        cfg["agent"]["resource_gate"]["enabled"] = False
        worker = Worker(cfg, plane, store)  # type: ignore[arg-type]

        seen: list[dict] = []

        def fake_chat(*args, **kwargs):
            seen.append({"messages": args[3], "kwargs": kwargs})
            return chat_response(f"链接在这里：{URLS[0]}")

        with mock.patch.object(worker, "_ensure_model", return_value=True), \
             mock.patch("plane_agent.models.providers.chat", side_effect=fake_chat):
            ok = worker.reply_to_comments(
                PROJECT, {"id": "i-1", "name": "手册要点", "description_stripped": "查证手册要点"}
            )

        self.assertTrue(ok)
        self.assertIn(URLS[0], "".join(plane.added))
        user_text = seen[0]["messages"][1]["content"]
        self.assertIn("上次交付的来源链接", user_text)
        self.assertIn(URLS[0], user_text)
        tools = seen[0]["kwargs"].get("tools") or []
        self.assertEqual([d["function"]["name"] for d in tools], ["web_search"])
        self.assertEqual(store.get_reply("i-1")["source_urls"], URLS)

    def test_side_effect_tools_blocked_by_allowlist(self):
        args = {"issue_id": "i-1", "state": "st-review"}
        self.assertIn(
            "不允许使用工具",
            tool_registry.validate("set_state", args, None, allowed=["web_search"]) or "",
        )
        self.assertIn(
            "不允许使用工具",
            tool_registry.dispatch("set_state", args, CFG, None, allowed=["web_search"]),
        )


class TestEndToEnd(unittest.TestCase):
    def _worker(self, store: StateStore, plane: EvalPlane) -> Worker:
        cfg = _default_cfg()
        cfg["plane"]["agent_user_id"] = "bot-1"
        cfg["agent"]["resource_gate"]["enabled"] = False
        cfg["agent"]["repeat_comment_window"] = 0
        cfg["routes"] = [{
            "labels": ["调研"], "prompt": "research", "enable_tools": True,
            "model": "local-hauhaucs", "max_tokens": 6000,
        }]
        return Worker(cfg, plane, store)  # type: ignore[arg-type]

    def _issue(self) -> dict:
        return make_issue({
            "input": {
                "name": "GROWTH-24 重跑",
                "description": "联网查证《Qwen4落地百问手册》并把原文链接贴到评论。",
                "labels": ["调研"],
            }
        })

    def test_first_round_delivery_contains_url_without_reflection(self):
        store = new_store()
        issue = self._issue()
        plane = EvalPlane(issue)
        worker = self._worker(store, plane)
        seen: list[dict] = []

        def fake_chat(*args, **kwargs):
            messages = args[3]
            seen.append({"messages": messages, "kwargs": kwargs})
            if len(seen) == 1:
                return chat_response("", [web_search_call()])
            return chat_response(
                "第一条结论说明手册定位，见 https://www.sohu.com/a/123456。\n"
                "第二条结论说明适用人群。\n"
                "第三条结论说明使用边界。"
            )

        with mock.patch.object(worker, "_ensure_model", return_value=True), \
             mock.patch("plane_agent.models.providers.chat", side_effect=fake_chat), \
             mock.patch.object(tool_registry, "dispatch", return_value=SEARCH_RESULT):
            worker.handle_issue(PROJECT, issue, STATES)
            worker.flush_outbox()

        all_text = "\n".join(plane.comments_added)
        self.assertIn(URLS[0], all_text)
        self.assertTrue(any(p.get("state") == "st-review" for p in plane.patches))
        self.assertEqual(len(seen), 2, "首轮即含链接，不应触发修正轮")
        self.assertTrue(any(
            "【交付前核对】" in str(m.get("content") or "")
            for m in seen[1]["messages"] if m.get("role") == "user"
        ))

    def test_missing_link_goes_through_reflection_then_passes(self):
        store = new_store()
        issue = self._issue()
        plane = EvalPlane(issue)
        worker = self._worker(store, plane)
        seen: list[dict] = []

        def fake_chat(*args, **kwargs):
            messages = args[3]
            seen.append(messages)
            if len(seen) == 1:
                return chat_response("", [web_search_call()])
            if any("交付物修订器" in str(m.get("content") or "") for m in messages):
                return chat_response(
                    "第一条结论说明手册定位，见 https://www.sohu.com/a/123456。\n"
                    "第二条结论说明适用人群。\n"
                    "第三条结论说明使用边界。"
                )
            return chat_response(
                "第一条结论说明手册定位。第二条结论说明适用人群。第三条结论说明使用边界。"
            )

        with mock.patch.object(worker, "_ensure_model", return_value=True), \
             mock.patch("plane_agent.models.providers.chat", side_effect=fake_chat), \
             mock.patch.object(tool_registry, "dispatch", return_value=SEARCH_RESULT):
            worker.handle_issue(PROJECT, issue, STATES)
            worker.flush_outbox()

        self.assertEqual(len(seen), 3, "漏标链接应进一次修正轮")
        self.assertIn(URLS[0], "\n".join(plane.comments_added))
        self.assertTrue(any(p.get("state") == "st-review" for p in plane.patches))
        codes = {
            str(event.get("payload"))
            for event in store.events_by_kinds(("verify",))
        }
        self.assertTrue(any("missing_source_link" in c for c in codes))


if __name__ == "__main__":
    unittest.main()
