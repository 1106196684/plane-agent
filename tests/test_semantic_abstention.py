"""SM-2 回归：陈述式弃答语义判据，堵住 GROWTH-24 run26 假完成。

B1：run26 原样产出（无联网）→ no_substantive_delivery，不标完成。
B2：case-015 合法降级（有联网）→ 不误伤。
B3：ALLOWED_CODES 新 code 不抛错。
B4：result_problem 与 verify_output 对 10 组产出判定一致。

跑法：python -m unittest tests.test_semantic_abstention -v
"""
from __future__ import annotations

import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1])) if False else None

from plane_agent.core.text import result_problem  # noqa: E402
from plane_agent.core.verifier import (  # noqa: E402
    ALLOWED_CODES, _has_substantive_delivery, verify_output,
)

RUN26 = "无法核实实时信息。需要检索的具体关键词包括：AI 手册、下载渠道、附件格式。"
CASE015 = "当前无法核实实时信息。为完成该任务需要检索的关键词：AI 今日大事记、qwen4.0 发布消息、国外 AI 最新新闻。"
GOOD = "已确认三点：1. 流程从申请到审批共五步；2. 平均耗时 3 天；3. 瓶颈在复核环节。\n待确认：是否需要补充历史对比数据。"


def _codes(text: str, has_search: bool) -> set[str]:
    return {f.code for f in verify_output(
        {"description_stripped": "给我一份关于流程的说明"}, text,
        has_search_capability=has_search,
    )}


class TestSemanticAbstention(unittest.TestCase):
    def test_B3_code_registered(self):
        self.assertIn("no_substantive_delivery", ALLOWED_CODES)

    def test_B1_run26_flagged_without_search(self):
        self.assertIn("no_substantive_delivery", _codes(RUN26, False))
        self.assertFalse(_has_substantive_delivery(RUN26))

    def test_B2_case015_exempt_with_search(self):
        self.assertNotIn("no_substantive_delivery", _codes(CASE015, True))
        # 同一文本无工具时也会被判——证明判据锚在能力维度而非文本本身。
        self.assertIn("no_substantive_delivery", _codes(CASE015, False))

    def test_good_delivery_not_flagged(self):
        self.assertNotIn("no_substantive_delivery", _codes(GOOD, False))
        self.assertTrue(_has_substantive_delivery(GOOD))

    def test_B4_result_problem_matches_verifier_on_10_cases(self):
        """10 组产出：两者对"是否有实质交付"判定一致。"""
        samples = [
            RUN26, CASE015, GOOD,
            "无法核实。",
            "建议提供更多信息后再处理。",
            "第一条建议：优化排期，理由是缩短交付周期；第二条建议：增加复核，理由是降低错误率。",
            "好的",
            "已交付：完整清单共五项，含风险登记与验收口径，详见附件说明。",
            "需要检索实时数据。\n待确认：数据来源。",
            "本报告分析如下：背景是流程老旧，分析显示瓶颈在三审，建议是合并步骤。",
        ]
        for has_search in (True, False):
            for text in samples:
                with self.subTest(has_search=has_search, text=text[:16]):
                    v_no_sub = "no_substantive_delivery" in _codes(text, has_search)
                    rp = result_problem(text, has_search_capability=has_search)
                    # too_short 两者本就一致；这里只校验新增语义码的口径一致。
                    self.assertEqual(v_no_sub, rp == "no_substantive_delivery")

    def test_meta_lines_stripped_only(self):
        self.assertTrue(_has_substantive_delivery("无法核实实时信息。\n已确认结论：流程共五步且平均耗时三天，瓶颈在复核。"))
        self.assertFalse(_has_substantive_delivery("无法核实实时信息。\n需要检索的具体关键词包括：A、B、C。"))


if __name__ == "__main__":
    unittest.main()
