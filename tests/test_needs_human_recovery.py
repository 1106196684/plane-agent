"""SM-4 回归：needs_human 进得去出得来——人工介入自动清标记重跑。

D1：转 needs_human 后人工改工单 → 下一轮自动清除标记并执行。
D2：未人工介入仍跳过（不误清）。
D3：clear_needs_human 在 worker 有实际调用点（此处通过行为验证）。
覆盖语义熔断与 fail_count 熔断两个来源。

跑法：python -m unittest tests.test_needs_human_recovery -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1])) if False else None

from plane_agent.core.state import StateStore  # noqa: E402
from tests.eval_agent import (  # noqa: E402
    EvalPlane, FakeExecutor, make_worker, stop_patchers,
)

DESC = "请交付一段足够长的说明，用于验证 needs_human 的人工介入恢复路径是否正确。"


def make_issue(updated="2026-12-03T04:00:00+00:00") -> dict:
    return {
        "id": "issue-sm4-1", "name": "人工恢复测试",
        "description": DESC, "description_html": f"<p>{DESC}</p>",
        "description_stripped": DESC, "sequence_id": 9,
        "state": "st-ready", "assignees": ["bot-1"], "updated_at": updated,
    }


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


def mark_needs_human(store, issue, *, baseline="2026-12-03T04:00:00+00:00", fail_count=3):
    store.set_issue(
        issue_id=issue["id"], project_id="proj-1", seq="TEST-9",
        done=1, failed=1, fail_count=fail_count, needs_human=1,
        state_mismatch_count=2, seen_updated_at=baseline,
    )


class TestNeedsHumanRecovery(unittest.TestCase):
    def test_D2_no_human_edit_still_skipped(self):
        issue = make_issue()
        plane = EvalPlane(issue)
        store = new_store()
        mark_needs_human(store, issue)
        ex = FakeExecutor("不该被执行")
        worker = make_worker(plane, store, ex)
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(ex.calls, 0)
        self.assertTrue(store.get_issue(issue["id"])["needs_human"])

    def test_D1_fail_count_source_human_edit_recovers(self):
        """fail_count 熔断来源：人工改 updated_at → 清标记、重跑、成功清零。"""
        issue = make_issue()
        plane = EvalPlane(issue)
        store = new_store()
        mark_needs_human(store, issue)
        issue["updated_at"] = "2026-12-03T05:00:00+00:00"  # 人工介入
        ex = FakeExecutor(DESC)
        worker = make_worker(plane, store, ex)
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(ex.calls, 1, "人工介入后未重新领取")
        row = store.get_issue(issue["id"])
        self.assertEqual(row["needs_human"], 0)
        self.assertEqual(row["fail_count"], 0)
        self.assertEqual(row["done"], 1)

    def test_D1_semantic_source_baseline_then_recovers(self):
        """语义熔断来源（无水位线）：首轮回填基线，人工改动后第二轮恢复。"""
        issue = make_issue()
        plane = EvalPlane(issue)
        store = new_store()
        mark_needs_human(store, issue, baseline="")  # 语义熔断未记水位线
        # 第一轮：补基线但仍跳过
        ex0 = FakeExecutor("不该被执行")
        w0 = make_worker(plane, store, ex0)
        try:
            w0.run_once()
        finally:
            stop_patchers(w0)
        self.assertEqual(ex0.calls, 0)
        self.assertEqual(store.get_issue(issue["id"])["seen_updated_at"], issue["updated_at"])
        # 人工改动
        issue["updated_at"] = "2026-12-03T06:00:00+00:00"
        ex1 = FakeExecutor(DESC)
        w1 = make_worker(plane, store, ex1)
        try:
            w1.run_once()
        finally:
            stop_patchers(w1)
        self.assertEqual(ex1.calls, 1)
        self.assertEqual(store.get_issue(issue["id"])["needs_human"], 0)

    def test_clear_resets_both_counters(self):
        store = new_store()
        mark_needs_human(store, {"id": "x"})
        store.clear_needs_human("x")
        row = store.get_issue("x")
        self.assertEqual(row["state_mismatch_count"], 0)
        self.assertEqual(row["fail_count"], 0)
        self.assertEqual(row["needs_human"], 0)


if __name__ == "__main__":
    unittest.main()
