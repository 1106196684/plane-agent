"""DATE-3 回归：报告开头日期与系统日期不符 → advisory 留痕，不判失败。"""
from __future__ import annotations

import unittest

from plane_agent.core.verifier import (
    ALLOWED_CODES,
    stale_report_date,
    verify_output,
)


class TestStaleReportDate(unittest.TestCase):
    def test_stale_date_is_flagged(self):
        """GROWTH-21 run 21 原样：报告开头写 12-02，系统 12-03。"""
        finding = stale_report_date(
            "调研对象为2026年12月2日当天的人工智能领域重大事件。\n核心结论：…",
            "2026-12-03",
        )
        self.assertIsNotNone(finding)
        self.assertEqual(finding["code"], "stale_report_date")
        self.assertIn("2026年12月2日", finding["evidence"])
        self.assertIn("2026年12月3日", finding["evidence"])

    def test_iso_format_is_flagged(self):
        finding = stale_report_date("调研日期：2026-12-01 …", "2026-12-03")
        self.assertIsNotNone(finding)

    def test_today_date_is_not_flagged(self):
        finding = stale_report_date(
            "调研对象为2026年12月3日当天的人工智能大事记。", "2026-12-03"
        )
        self.assertIsNone(finding)

    def test_no_date_in_head_is_not_flagged(self):
        finding = stale_report_date("本报告梳理当日AI大事记，详见下文。", "2026-12-03")
        self.assertIsNone(finding)

    def test_history_date_in_body_not_scanned(self):
        """只扫开头 240 字：正文依据段引用历史新闻日期是合法的。"""
        prefix = "本报告基于权威来源梳理当日大事。" * 20  # >240 字
        finding = stale_report_date(prefix + "\n依据：2026年12月2日搜狐报道…", "2026-12-03")
        self.assertIsNone(finding)

    def test_missing_today_is_not_flagged(self):
        self.assertIsNone(stale_report_date("调研对象为2026年12月2日", ""))

    def test_not_in_main_verifier_path(self):
        """独立 finding 不进主判定（ALLOWED_CODES 不含它，避免污染 6 类 finding）。"""
        out = "调研对象为2026年12月2日 " * 30
        codes = {f.code for f in verify_output({"description_stripped": "查今天新闻"}, out)}
        self.assertNotIn("stale_report_date", codes)
        self.assertNotIn("stale_report_date", ALLOWED_CODES)


if __name__ == "__main__":
    unittest.main()
