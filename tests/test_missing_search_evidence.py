"""SEQ-4 回归：0 次 web_search 却写来源引用 → 只留痕不判失败。"""
from __future__ import annotations

import unittest

from plane_agent.core.verifier import (
    ALLOWED_CODES,
    missing_search_evidence,
    verify_output,
)


class TestMissingSearchEvidence(unittest.TestCase):
    def test_fake_source_without_tool_call_is_flagged(self):
        finding = missing_search_evidence(
            "今日大事：…\n来源：[web_search(qwen4.0)]", []
        )
        self.assertIsNotNone(finding)
        self.assertEqual(finding.code, "missing_search_evidence")

    def test_real_tool_call_is_not_flagged(self):
        finding = missing_search_evidence(
            "来源：[web_search(qwen4.0)]", {"web_search"}
        )
        self.assertIsNone(finding)

    def test_no_source_reference_is_not_flagged(self):
        self.assertIsNone(missing_search_evidence("今日大事：…", []))

    def test_not_in_main_verifier_path(self):
        """独立 finding 不进 verify_output 主判定，避免触发修正轮改写行为。"""
        out = "来源：[web_search(x)] " * 30
        codes = {f.code for f in verify_output({"description_stripped": "查资料"}, out)}
        self.assertNotIn("missing_search_evidence", codes)
        self.assertIn("missing_search_evidence", ALLOWED_CODES)

    def test_src1_coexists_without_mixing_codes(self):
        """SRC-1 新码与 SEQ-4 advisory 并存：没搜就不判 missing_source_link。"""
        self.assertIn("missing_source_link", ALLOWED_CODES)
        out = "来源：[web_search(x)] " * 30
        codes = {f.code for f in verify_output(
            {"description_stripped": "查资料"}, out,
            source_urls=["https://a.com/x"], tool_calls_done=[],
        )}
        self.assertNotIn("missing_source_link", codes)
        self.assertIsNotNone(missing_search_evidence(out, []))


if __name__ == "__main__":
    unittest.main()
