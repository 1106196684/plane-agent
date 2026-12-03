"""SM-5 回归：领取前能力边界检查，超出工具集的外部动作移交不执行。

E1：GROWTH-24 原样工单（联网下载手册贴附件）→ capability_out_of_scope，不执行、不标完成、回可领取态。
E2：普通文本任务（含"查一下"）不被误拦。
E3：SkipIssue reason 在日志/store 可追溯。

跑法：python -m unittest tests.test_capability_boundary -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1])) if False else None

from plane_agent.core.capability import capability_gap  # noqa: E402
from plane_agent.core.state import StateStore  # noqa: E402
from tests.eval_agent import (  # noqa: E402
    EvalPlane, FakeExecutor, make_worker, stop_patchers,
)

GROWTH24 = "请联网下载产品手册 PDF 文件，然后把手册内容贴到工单评论区作为附件交付。"
# 不含时效词，避免命中 research 兜底路由触发真模型调用（本测试不 patch providers.chat）
NORMAL = "请整理项目流程的五条要点，每条一句话说明，内容要完整详实。"
# 「只看内容 + 原文链接」路径的推荐描述：否定式排除附件形态，不是能力缺口。
RECOMMENDED = (
    "联网检索《对象名称》的核心要点，整理成结构化摘要，\n"
    "每条要点后标注来源链接。把结果以纯文本贴到本工单评论正文。\n"
    "不要下载文件，不要作为附件交付。"
)


def make_issue(desc: str) -> dict:
    return {
        "id": "issue-sm5-1", "name": "能力边界测试",
        "description": desc, "description_html": f"<p>{desc}</p>",
        "description_stripped": desc, "sequence_id": 11,
        "state": "st-ready", "assignees": ["bot-1"],
        "updated_at": "2026-12-03T04:00:00+00:00",
    }


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


class TestCapabilityBoundary(unittest.TestCase):
    def test_pure_function_patterns(self):
        self.assertTrue(capability_gap(GROWTH24))
        self.assertFalse(capability_gap(NORMAL))
        self.assertFalse(capability_gap("下载量同比增长 20%，请分析趋势。"))
        self.assertFalse(capability_gap("查一下这个文档，把要点贴到评论里。"))

    def test_negated_external_actions_not_blocked(self):
        self.assertEqual(capability_gap(RECOMMENDED), "")
        self.assertEqual(capability_gap("不要把文件贴到附件里，直接贴评论正文。"), "")
        self.assertEqual(capability_gap("请勿上传附件，不要保存到本地磁盘。"), "")

    def test_positive_request_after_negation_still_blocked(self):
        self.assertTrue(capability_gap("不要下载文件，改成上传附件交付。"))
        self.assertTrue(capability_gap("不得不下载文件并作为附件交付。"))
        self.assertTrue(capability_gap("不要下载文件；但请把手册作为附件交付。"))

    def test_E1_growth24_not_executed_and_back_to_ready(self):
        issue = make_issue(GROWTH24)
        plane = EvalPlane(issue)
        store = new_store()
        ex = FakeExecutor("这是一段不该被执行的超长正文内容用于确认能力检查确实在路由之前生效。")
        worker = make_worker(plane, store, ex)
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(ex.calls, 0, "能力不足工单仍被领取执行")
        self.assertEqual(issue["state"], "st-ready", "未退回可领取态")
        row = store.get_issue(issue["id"])
        self.assertEqual(row["skipped"], "capability_out_of_scope")
        self.assertTrue(any("超出当前能力" in c for c in plane.comments_added))
        self.assertFalse(any("已完成" in c for c in plane.comments_added))

    def test_E2_normal_task_not_blocked(self):
        issue = make_issue(NORMAL)
        plane = EvalPlane(issue)
        store = new_store()
        ex = FakeExecutor(
            "- 第一条：申请环节由发起人填写事由与预算。\n"
            "- 第二条：复核环节由部门负责人确认必要性。\n"
            "- 第三条：审批环节由分管领导签字生效。\n"
            "- 第四条：执行环节由项目组按计划推进。\n"
            "- 第五条：归档环节由管理员留存全部记录。"
        )
        worker = make_worker(plane, store, ex)
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(ex.calls, 1, "普通任务被误拦")
        self.assertEqual(issue["state"], "st-review")

    def test_E4_recommended_link_path_not_blocked(self):
        """「要点 + 来源链接 + 贴评论正文」口径可直接执行，不触发能力移交。"""
        issue = make_issue(RECOMMENDED)
        plane = EvalPlane(issue)
        store = new_store()
        ex = FakeExecutor(
            "**核心结论**：该对象有三项公开要点。\n"
            "- 要点一：来源 https://example.org/a\n"
            "- 要点二：来源 https://example.org/b\n"
            "- 要点三：来源 https://example.org/c\n"
            "**风险与不确定性**：以上仅基于检索摘要。"
        )
        worker = make_worker(plane, store, ex)
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(ex.calls, 1, "推荐口径被能力边界误拦")
        self.assertNotEqual(
            store.get_issue(issue["id"])["skipped"], "capability_out_of_scope"
        )
        self.assertEqual(issue["state"], "st-review")

    def test_E3_skip_reason_traceable(self):
        issue = make_issue("请把文件保存到本地磁盘目录后上传附件。")
        plane = EvalPlane(issue)
        store = new_store()
        ex = FakeExecutor("不该执行")
        worker = make_worker(plane, store, ex)
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(store.get_issue(issue["id"])["skipped"], "capability_out_of_scope")


if __name__ == "__main__":
    unittest.main()
