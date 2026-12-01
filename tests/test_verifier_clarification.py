"""FIX-G18-2 / FIX-G18-6 回归测试：显式授权下的弃答 finding。

GROWTH-18：工单写「ppt就行不限制风格」，模型却回「请确认格式细节」。
verify_output 必须给出 forbidden_clarification，且只在该特定组合下给出，
不能误伤普通缺信息工单或"完整正文 + 待确认附注"。

跑法：python -m unittest tests.test_verifier_clarification -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.verifier import (  # noqa: E402
    ALLOWED_CODES,
    _NO_FORMAT_LIMIT_RE,
    findings_to_feedback,
    issue_allows_free_format,
    verify_output,
    Finding,
)

G18_DESC = "你诞生以来到现在的工作做一个述职，ppt形式。要求有总结有规划。ppt就行不限制风格，但是要务实要落地。"
G18_ABSTENTION = (
    "待确认：工单描述中提到「ppt形式」，但未提供具体的内容或格式要求。"
    "请确认是否需要包含特定的幻灯片内容、设计风格或其他细节。"
)
FULL_OUTLINE = (
    "第1页 述职总览：过去阶段聚焦本地项目管理、自动化执行与知识沉淀。"
    "第2页 工作总结：完成工单自动化、本地模型执行链路、可靠性治理与多轮验收。"
    "第3页 后续规划：补齐显式授权识别、弃答修正路径、评测集回归。"
    "第4页 落地指标：首次通过率、返工率、人工介入率、误弃答率。"
)


def issue(desc: str) -> dict:
    return {
        "id": "i-g18", "name": "述职",
        "description": desc, "description_stripped": desc,
        "description_html": f"<p>{desc}</p>",
    }


class TestForbiddenClarification(unittest.TestCase):
    def test_code_is_registered_and_regex_covers_phrasings(self):
        self.assertIn("forbidden_clarification", ALLOWED_CODES)
        for phrasing in ("不限制格式", "格式不限", "不限制风格", "风格不限",
                         "就行", "自行决定", "你定", "按你习惯", "随便"):
            self.assertTrue(_NO_FORMAT_LIMIT_RE.search(phrasing), phrasing)

    def test_g18_original_abstention_triggers_finding(self):
        codes = [f.code for f in verify_output(issue(G18_DESC), G18_ABSTENTION)]
        self.assertIn("forbidden_clarification", codes)
        self.assertIn("too_short", codes)  # 过短守卫仍然生效

    def test_free_format_helper_requires_description_hit(self):
        self.assertTrue(issue_allows_free_format(issue(G18_DESC)))
        self.assertFalse(issue_allows_free_format(issue("请写一份关于某主题的报告，包含背景与建议。")))

    def test_no_authorization_pure_abstention_stays_too_short_only(self):
        """工单没有授权时，纯弃答仍按 too_short 处理，不新增弃答 finding。"""
        codes = [f.code for f in verify_output(issue("请写一份关于某个主题的详尽报告。"), G18_ABSTENTION)]
        self.assertIn("too_short", codes)
        self.assertNotIn("forbidden_clarification", codes)

    def test_full_body_with_nonempty_pending_note_is_not_abstention(self):
        """正文完整、末尾有非空「待确认：」附注 → 不得判成弃答。"""
        out = FULL_OUTLINE + "\n待确认：本提纲按季度口径统计，如需调整请另行说明。"
        codes = [f.code for f in verify_output(issue(G18_DESC), out)]
        self.assertNotIn("forbidden_clarification", codes)
        self.assertNotIn("too_short", codes)

    def test_clarification_sentences_only_are_abstention(self):
        """不待「待确认」开头但通篇在要信息，也算纯弃答。"""
        out = "请确认是否需要包含特定的幻灯片内容。请提供素材范围与页数要求。"
        codes = [f.code for f in verify_output(issue(G18_DESC), out)]
        self.assertIn("forbidden_clarification", codes)

    def test_feedback_contains_explicit_delivery_instruction(self):
        fs = [Finding(
            "forbidden_clarification",
            "工单已明确不限制格式/风格，但产出仍在要求补充格式或风格细节。",
            "应按合理假设直接产出完整成品，不得用待确认替代正文",
        )]
        text = findings_to_feedback(fs)
        self.assertIn("forbidden_clarification", text)
        self.assertIn("禁止再要求补充", text)
        self.assertIn("直接写出完整成品正文", text)

    def test_feedback_without_clarification_has_no_extra_instruction(self):
        fs = [Finding("missing_item", "要求 3 条只给 2 条", "实际 2，期望 3")]
        self.assertNotIn("禁止再要求补充", findings_to_feedback(fs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
