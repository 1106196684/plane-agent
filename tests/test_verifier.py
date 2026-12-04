"""OPT-6 回归测试：verifier-grounded reflection（确定性校验 + 定向修正）。

跑法：python -m unittest tests/test_verifier.py -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.core.verifier import (  # noqa: E402
    Finding, findings_to_feedback, verify_output,
)
from tests.test_outbox import FakePlane  # noqa: E402


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


def issue_with(desc: str) -> dict:
    return {
        "id": "i-1", "name": "泛化标题",
        "description": desc, "description_stripped": desc,
        "description_html": f"<p>{desc}</p>",
    }


class TestVerifierRules(unittest.TestCase):
    def test_too_short(self):
        fs = verify_output(issue_with("给一段说明"), "太短")
        self.assertIn("too_short", [f.code for f in fs])

    def test_missing_item(self):
        issue = issue_with("请给出三条可执行建议，每条注明理由。")
        out = "第一条建议及其理由。第二条建议及其理由。"
        fs = verify_output(issue, out)
        self.assertIn("missing_item", [f.code for f in fs])
        self.assertTrue(any("3" in f.evidence for f in fs))

    def test_format_mismatch_fence(self):
        issue = issue_with("输出纯文本，不要代码块，不要 markdown 代码块。")
        fs = verify_output(issue, "```json\n{\"a\": 1}\n```")
        self.assertIn("format_mismatch", [f.code for f in fs])

    def test_format_mismatch_english(self):
        issue = issue_with("请用英文输出一份简短说明。")
        fs = verify_output(issue, "这是一段完全中文的说明内容，没有任何英文单词出现在这里。")
        self.assertIn("format_mismatch", [f.code for f in fs])

    def test_forbidden_meta(self):
        fs = verify_output(issue_with("给一段说明"), "可以这样整理：首先列出三点……")
        self.assertIn("forbidden_meta", [f.code for f in fs])

    def test_unresolved_placeholder(self):
        fs = verify_output(issue_with("给一段说明"), "这是正文内容，足够长。\n待确认：")
        self.assertIn("unresolved_placeholder", [f.code for f in fs])

    def test_clean_output_passes(self):
        issue = issue_with("请给出三条建议，每条注明理由。")
        out = "第一条建议及其理由说明。第二条建议及其理由说明。第三条建议及其理由说明。"
        self.assertEqual(verify_output(issue, out), [])

    # SRC-1：搜到 URL 却没写进正文 = 硬失败；与 SEQ-4 advisory 方向相反、不混码。
    def test_missing_source_link_when_search_urls_absent(self):
        issue = issue_with("联网查证 X 并把原文链接贴到评论。")
        out = "第一条结论说明流程与依据。第二条结论说明风险与边界。第三条结论说明建议。"
        codes = [f.code for f in verify_output(
            issue, out,
            source_urls=["https://a.com/x", "http://www.b.org/y"],
            tool_calls_done=["web_search"],
        )]
        self.assertIn("missing_source_link", codes)

    def test_source_link_present_no_finding(self):
        issue = issue_with("联网查证 X 并把原文链接贴到评论。")
        out = (
            "第一条结论说明流程与依据，见 https://a.com/x。\n"
            "第二条结论说明风险与边界。\n"
            "第三条结论说明建议。"
        )
        codes = [f.code for f in verify_output(
            issue, out,
            source_urls=["https://a.com/x"],
            tool_calls_done=["web_search"],
        )]
        self.assertNotIn("missing_source_link", codes)

    def test_no_search_tool_does_not_emit_missing_source_link(self):
        issue = issue_with("整理三条要点，附来源链接。")
        out = (
            "第一条要点参考 https://a.com/x，内容完整。\n"
            "第二条要点参考 https://b.org/y，内容完整。\n"
            "第三条要点参考 https://c.com/z，内容完整。"
        )
        codes = [f.code for f in verify_output(
            issue, out, source_urls=["https://a.com/x"], tool_calls_done=[]
        )]
        self.assertNotIn("missing_source_link", codes)

    def test_finding_rejects_unknown_code(self):
        with self.assertRaises(ValueError):
            Finding("random_code", "x", "y")

    def test_feedback_is_specific(self):
        fs = [Finding("missing_item", "要求 3 条只给 2 条", "实际 2，期望 3")]
        text = findings_to_feedback(fs)
        self.assertIn("missing_item", text)
        self.assertIn("要求 3 条只给 2 条", text)
        self.assertIn("只针对以下具体问题", text)


class TestReflectionLoop(unittest.TestCase):
    def test_rounds_zero_returns_original(self):
        from plane_agent.executors.base import ExecutionContext

        store = new_store()
        cfg = {"plane": {"agent_user_id": "bot"}, "agent": {"reflection_rounds": 0}}
        from plane_agent.core.worker import Worker

        w = Worker(cfg, FakePlane(), store)  # type: ignore[arg-type]
        out, ok = w._reflection_loop(
            issue_with("请给出三条建议"), "太短", ExecutionContext(), None, "pv"
        )
        self.assertEqual(out, "太短")
        self.assertTrue(ok)

    def test_targeted_revision_passes_second_check(self):
        from plane_agent.executors.base import ExecutionContext
        from plane_agent.core.worker import Worker

        cfg = {
            "plane": {"agent_user_id": "bot"},
            "agent": {"reflection_rounds": 1},
            "llm": {"base_url": "http://x", "api_key": "k", "default_model": "m"},
        }
        w = Worker(cfg, FakePlane(), new_store())  # type: ignore[arg-type]
        issue = issue_with("请给出三条建议，每条注明理由。")
        bad = "第一条建议。"  # 缺条数
        good = "第一条建议及其理由说明。第二条建议及其理由说明。第三条建议及其理由说明。"
        resp = {"choices": [{"message": {"content": good}, "finish_reason": "stop"}]}
        with mock.patch("plane_agent.models.providers.chat", return_value=resp) as chat:
            out, ok = w._reflection_loop(issue, bad, ExecutionContext(), None, "pv")
        self.assertTrue(ok)
        self.assertEqual(out, good)
        # 回填给模型的必须是具体差异，不是笼统"请改进"
        sent = chat.call_args[0][3][1]["content"]
        self.assertIn("missing_item", sent)
        self.assertIn("3", sent)

    def test_second_check_fails_returns_false(self):
        from plane_agent.executors.base import ExecutionContext
        from plane_agent.core.worker import Worker

        cfg = {
            "plane": {"agent_user_id": "bot"},
            "agent": {"reflection_rounds": 1},
            "llm": {"base_url": "http://x", "api_key": "k", "default_model": "m"},
        }
        w = Worker(cfg, FakePlane(), new_store())  # type: ignore[arg-type]
        issue = issue_with("请给出三条建议，每条注明理由。")
        bad = "第一条建议。"
        resp = {"choices": [{"message": {"content": bad}, "finish_reason": "stop"}]}
        with mock.patch("plane_agent.models.providers.chat", return_value=resp):
            out, ok = w._reflection_loop(issue, bad, ExecutionContext(), None, "pv")
        self.assertFalse(ok)  # 二次仍失败 → 交回人类，不采信自称完成


if __name__ == "__main__":
    unittest.main(verbosity=2)
