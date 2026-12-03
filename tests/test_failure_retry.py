"""RT-3 回归：失败回退到可重试态 + 本地 failed 标记允许下一轮自动重领。

B1 取证结论：(c) 精确版——run 22 失败评论与回退 patch 均发出、failed=1 写入，
但回退目标是 Backlog，而 require_ready_gate=True 只领 Ready for AI，
导致自动重试永不发生；13:03 靠人工改 updated_at 才重跑。

跑法：python -m unittest tests.test_failure_retry -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.core.worker import Worker  # noqa: E402
from tests.eval_agent import (  # noqa: E402
    EvalPlane, FakeExecutor, PROJECT, STATES, make_worker, stop_patchers,
)

DESC = "请交付一段足够长的说明用于验证失败后自动重试的状态流转与本地去重边界是否正常。"


def make_issue() -> dict:
    return {
        "id": "issue-rt3-1", "name": "会失败的任务",
        "description": DESC, "description_html": f"<p>{DESC}</p>",
        "description_stripped": DESC, "sequence_id": 7,
        "state": "st-ready", "assignees": ["bot-1"],
        "updated_at": "2026-12-03T04:00:00+00:00",
    }


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


class TestFailureRetry(unittest.TestCase):
    def _run_once(self, plane, store, error, max_retries=3):
        ex = FakeExecutor("", error=error)
        worker = make_worker(plane, store, ex)
        worker.agent_cfg["max_fail_retries"] = max_retries
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        return worker, ex

    def test_B2_failure_back_to_ready_and_local_failed(self):
        """失败后 Plane 状态回 Ready for AI（可领取），本地 failed=1/done=0。"""
        issue = make_issue()
        plane = EvalPlane(issue)
        store = new_store()
        self._run_once(plane, store, "connection failed")
        self.assertEqual(issue["state"], "st-ready")
        row = store.get_issue(issue["id"])
        self.assertEqual(row["failed"], 1)
        self.assertEqual(row["done"], 0)
        self.assertEqual(row["fail_count"], 1)

    def test_B3_next_round_repicks_without_human_edit(self):
        """同一 updated_at、人工不介入，下一轮仍能重新领取执行。"""
        issue = make_issue()
        plane = EvalPlane(issue)
        store = new_store()
        _, ex1 = self._run_once(plane, store, "boom-1")
        self.assertEqual(ex1.calls, 1)

        # 第二轮成功：同一 issue dict、updated_at 未变
        ex2 = FakeExecutor("这是一段足够长且完整的交付正文，用于验证下一轮自动重领确实发生。")
        worker = make_worker(plane, store, ex2)
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(ex2.calls, 1, "失败工单下一轮未被重新领取")
        row = store.get_issue(issue["id"])
        self.assertEqual(row["done"], 1)
        self.assertEqual(row["failed"], 0)
        self.assertEqual(row["fail_count"], 0)

    def test_B4_retry_cap_turns_needs_human(self):
        """连续失败达上限转 needs_human，停止自动重跑。"""
        issue = make_issue()
        plane = EvalPlane(issue)
        store = new_store()
        self._run_once(plane, store, "boom-1", max_retries=2)
        self._run_once(plane, store, "boom-2", max_retries=2)
        row = store.get_issue(issue["id"])
        self.assertEqual(row["fail_count"], 2)
        self.assertEqual(row["needs_human"], 1)
        self.assertEqual(row["done"], 1)

        # 第三轮：needs_human 工单不再被领取
        ex3 = FakeExecutor("不该被调用")
        worker = make_worker(plane, store, ex3)
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(ex3.calls, 0)

    def test_B5_failure_comment_kept(self):
        """失败评论仍发出，含既有「没能完成」标题。"""
        issue = make_issue()
        plane = EvalPlane(issue)
        store = new_store()
        self._run_once(plane, store, "boom")
        self.assertTrue(any("没能完成" in c for c in plane.comments_added))

    def test_no_ready_gate_falls_back_to_backlog(self):
        """require_ready_gate=False 时回退目标仍是 backlog（旧行为）。"""
        issue = make_issue()
        plane = EvalPlane(issue)
        store = new_store()
        ex = FakeExecutor("", error="boom")
        worker = make_worker(plane, store, ex)
        worker.agent_cfg["require_ready_gate"] = False
        worker.require_ready_gate = False
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(issue["state"], "st-backlog")

    def test_state_schema_has_fail_count_on_old_db(self):
        """老库缺 fail_count 列时由迁移补上。"""
        p = Path(tempfile.mkdtemp()) / "old.db"
        import sqlite3
        conn = sqlite3.connect(p)
        conn.execute(
            "CREATE TABLE issues (issue_id TEXT PRIMARY KEY, project_id TEXT, seq TEXT, "
            "done INTEGER DEFAULT 0, skipped TEXT, failed INTEGER DEFAULT 0, "
            "seen_updated_at TEXT, updated_at TEXT)"
        )
        conn.commit()
        conn.close()
        store = StateStore(p)
        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(issues)").fetchall()}
        self.assertIn("fail_count", cols)


if __name__ == "__main__":
    unittest.main()
