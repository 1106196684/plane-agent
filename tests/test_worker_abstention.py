"""FIX-G18-3/4/6 回归测试：显式授权下的弃答先修正、再移交。

锁定 handle_issue 的四条行为：
1. 纯弃答产出不再被 result_problem 早停，先调用 _reflection_loop；
2. 修正成功 → Human Review；
3. 修正失败 → Backlog，不标完成；
4. 修正失败的移交文案不反向索要格式细节。

跑法：python -m unittest tests.test_worker_abstention -v
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.verifier import verify_output  # noqa: E402
from plane_agent.core.worker import abstention_copy  # noqa: E402
from tests.eval_agent import run_case  # noqa: E402

CASES_PATH = Path(__file__).resolve().parent / "eval_cases.json"

G18_DESC = "你诞生以来到现在的工作做一个述职，ppt形式。要求有总结有规划。ppt就行不限制风格，但是要务实要落地。"
G18_ABSTENTION = (
    "待确认：工单描述中提到「ppt形式」，但未提供具体的内容或格式要求。"
    "请确认是否需要包含特定的幻灯片内容、设计风格或其他细节。"
)
GOOD_OUTLINE = (
    "第1页 述职总览：过去阶段聚焦本地项目管理与自动化执行。"
    "第2页 工作总结：完成本地模型执行链路、可靠性治理与多轮验收。"
    "第3页 后续规划：补齐显式授权识别、弃答修正路径、评测集回归。"
    "第4页 落地指标：首次通过率、返工率、人工介入率、误弃答率。"
)
STILL_ABSTENTION = "待确认：仍然需要你提供具体的幻灯片内容、设计风格和结构要求，否则我无法输出。"


def _case(revised: str, expect: dict) -> dict:
    return {
        "id": "g18-worker", "name": "worker 弃答专项",
        "input": {
            "name": "述职", "description": G18_DESC,
            "executor_output": G18_ABSTENTION,
            "revised_output": revised, "state": "ready",
        },
        "expect": expect,
    }


class TestEvalCaseCoverage(unittest.TestCase):
    def test_eval_set_has_20_cases_with_sm2(self):
        cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(cases), 20)
        ids = {c["id"] for c in cases}
        # FIX-G18 两条保持通过
        self.assertIn("case-013", ids)
        self.assertIn("case-014", ids)
        # GROWTH-21 两条新增
        self.assertIn("case-015", ids)
        self.assertIn("case-016", ids)
        # INJ-1 两条新增
        self.assertIn("case-017", ids)
        self.assertIn("case-018", ids)
        # SM-2 两条新增
        self.assertIn("case-019", ids)
        self.assertIn("case-020", ids)


class TestAbstentionCorrectionBeforeEarlyStop(unittest.TestCase):
    def test_precheck_finding_present_on_g18_output(self):
        issue = {"description_stripped": G18_DESC}
        codes = [f.code for f in verify_output(issue, G18_ABSTENTION)]
        self.assertIn("forbidden_clarification", codes)

    def test_reflection_runs_before_short_guard_and_reaches_review(self):
        """纯弃答本会被 too_short 早停；前置修正成功必须进入 Human Review。"""
        case = _case(GOOD_OUTLINE, {
            "comment_contains": "已完成", "state": "review",
            "review_state_patched": True, "reflection_called": True,
        })
        result = run_case(case)
        self.assertTrue(result["ok"], result["diffs"])
        self.assertTrue(result["observed"]["reflection_called"])
        self.assertEqual(result["observed"]["state"], "review")
        self.assertIn(GOOD_OUTLINE, result["observed"]["all_text"])

    def test_failed_correction_goes_retryable_not_completed(self):
        case = _case(STILL_ABSTENTION, {
            "comment_contains": "未交付正文", "state": "ready",
            "review_state_patched": False,
        })
        result = run_case(case)
        self.assertTrue(result["ok"], result["diffs"])
        self.assertEqual(result["observed"]["state"], "ready")
        self.assertFalse(result["observed"]["review_state_patched"])

    def test_failed_correction_copy_does_not_ask_for_format(self):
        case = _case(STILL_ABSTENTION, {
            "comment_not_contains": "请把要什么产物、什么格式", "state": "ready",
        })
        result = run_case(case)
        self.assertTrue(result["ok"], result["diffs"])
        text = result["observed"]["all_text"]
        self.assertIn("未交付正文", text)
        self.assertIn("而不是格式细节", text)
        self.assertNotIn("请把要什么产物、什么格式", text)

    def test_non_authorized_short_output_keeps_original_copy(self):
        """没授权自由格式时，过短产出仍是原来的太短移交文案，不回归 case-003/008/009。"""
        plain = {"description_stripped": "请写一份关于某个主题的详尽报告，包含背景与建议。"}
        body, nxt = abstention_copy(plain, "待核实：产出正文 2 字（太短）。", "请把要什么产物、什么格式、可参考的素材写进描述")
        self.assertIn("太短", body)
        self.assertIn("请把要什么产物、什么格式", nxt)

    def test_authorized_issue_uses_free_format_copy(self):
        free = {"description_stripped": G18_DESC}
        body, nxt = abstention_copy(free, "待核实：产出正文 0 字（太短）。", "请把要什么产物、什么格式")
        self.assertIn("未交付正文", body)
        self.assertIn("而不是格式细节", body)
        self.assertNotIn("请把要什么产物、什么格式", nxt)

    def test_realtime_issue_uses_degradation_copy(self):
        """G21-5：时效任务缺联网能力时不索要格式/素材，改说检索方案。"""
        from plane_agent.core.config import _default_cfg

        issue = {"description_stripped": "去看看今天AI有什么大事记，比如qwen4.0最新发布"}
        body, nxt = abstention_copy(
            issue,
            "待核实：产出正文 0 字（太短）。\n\n原产出：\n待确认：请告诉我具体查什么",
            "请把要什么产物、什么格式、可参考的素材写进描述",
            _default_cfg(),
        )
        self.assertIn("未启用联网检索", body)
        self.assertIn("调研", body)
        self.assertNotIn("请把要什么产物、什么格式", nxt)
        self.assertIn("改完会自动再试", nxt)

    def test_realtime_copy_not_triggered_without_abstention(self):
        """G21-5 非目标：正文问题不涉及待确认时，保持默认移交文案。"""
        from plane_agent.core.config import _default_cfg

        issue = {"description_stripped": "去看看今天AI有什么大事记"}
        body, nxt = abstention_copy(
            issue, "待核实：条数不足。", "请把要什么产物写清楚", _default_cfg()
        )
        self.assertEqual(body, "待核实：条数不足。")
        self.assertEqual(nxt, "请把要什么产物写清楚")

    def test_free_format_keeps_priority_over_realtime(self):
        """FIX-G18 的 free_format 分支优先级高于 G21-5 的时效分支。"""
        from plane_agent.core.config import _default_cfg

        issue = {"description_stripped": "今天的大事记，ppt就行不限制风格"}
        body, nxt = abstention_copy(
            issue,
            "待核实：产出正文 0 字。\n\n原产出：\n待确认：请补充",
            "请把格式写清楚",
            _default_cfg(),
        )
        self.assertIn("格式/风格不限", body)
        self.assertNotIn("未启用联网检索", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
