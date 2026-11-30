"""租约自愈回归测试：崩在处理中的工单能被下一轮捡起。

跑法：python -m unittest tests/test_lease_recovery.py -v
"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.core.worker import Worker, _parse_iso  # noqa: E402


STARTED = {
    "id": "issue-1",
    "name": "崩掉的任务",
    "assignees": ["bot-1"],
    "state": "state-started",
    "updated_at": "2026-11-30T14:00:00+00:00",
}
STATES = [
    {"id": "state-started", "group": "started", "name": "In Progress"},
    {"id": "state-backlog", "group": "backlog", "name": "Todo"},
]


class FakePlane:
    def __init__(self) -> None:
        self.patched: list[tuple[str, str, dict]] = []
        self.comments_added: list[str] = []

    def add_comment(self, project_id: str, issue_id: str, html: str, parent=None) -> str:
        self.comments_added.append(html)
        return "comment-1"

    def patch_issue(self, project_id: str, issue_id: str, body: dict) -> dict:
        self.patched.append((project_id, issue_id, body))
        return {}

    def comments(self, project_id: str, issue_id: str) -> list[dict]:
        return []

    def issue(self, project_id: str, issue_id: str) -> dict:
        return STARTED


def make_worker(now: datetime, timeout_min: int = 30) -> tuple[Worker, FakePlane, StateStore]:
    import tempfile

    plane = FakePlane()
    store = StateStore(Path(tempfile.mkdtemp()) / "agent.db")
    cfg = {
        "plane": {"agent_user_id": "bot-1"},
        "agent": {"lease_timeout_minutes": timeout_min},
    }
    return Worker(cfg, plane, store), plane, store  # type: ignore[arg-type]


class LeaseTest(unittest.TestCase):
    def test_parse_iso_variants(self) -> None:
        self.assertIsNotNone(_parse_iso("2026-11-30T14:00:00Z"))
        self.assertIsNotNone(_parse_iso("2026-11-30T14:00:00"))
        self.assertIsNone(_parse_iso(""))
        self.assertIsNone(_parse_iso("not-a-date"))

    def test_not_expired_when_recent(self) -> None:
        worker, _, _ = make_worker(datetime.now(timezone.utc))
        # NOW = 领取后 5 分钟，未超时
        issue = dict(STARTED, updated_at=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat())
        self.assertFalse(worker.lease_expired(issue))

    def test_expired_when_stale(self) -> None:
        worker, _, _ = make_worker(datetime.now(timezone.utc))
        issue = dict(STARTED, updated_at=(datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat())
        self.assertTrue(worker.lease_expired(issue))

    def test_no_timestamp_is_conservative(self) -> None:
        worker, _, _ = make_worker(datetime.now(timezone.utc))
        self.assertFalse(worker.lease_expired(dict(STARTED, updated_at="")))

    def test_recover_patches_backlog_and_clears_local_state(self) -> None:
        worker, plane, store = make_worker(datetime.now(timezone.utc))
        store.set_issue(issue_id="issue-1", done=1, seen_updated_at="old")
        worker.recover_lease({"id": "proj-1", "identifier": "EXAMPLE"}, STARTED, STATES)

        # 退回 Todo
        self.assertEqual(len(plane.patched), 1)
        self.assertEqual(plane.patched[0][2]["state"], "state-backlog")
        # 留了说明评论（REQ-5 改为结论式文案）
        self.assertTrue(any("退回重排" in c or "自动重新排队" in c for c in plane.comments_added))
        # 本地 done 标记被清掉 → 下一轮能重新领取
        self.assertIsNone(store.get_issue("issue-1"))

    def test_local_done_does_not_block_expired_lease(self) -> None:
        """"done=1 但状态=started 且超时" 必须走自愈，不能被本地标记卡住。"""
        worker, plane, store = make_worker(datetime.now(timezone.utc))
        store.set_issue(issue_id="issue-1", done=1, seen_updated_at="2026-11-30T14:00:00+00:00")
        stale = dict(STARTED, updated_at=(datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat())

        # 模拟 run_once 里对 started 工单的处理分支
        if worker.lease_expired(stale):
            worker.recover_lease({"id": "proj-1", "identifier": "EXAMPLE"}, stale, STATES)

        self.assertEqual(plane.patched[0][2]["state"], "state-backlog")
        self.assertIsNone(store.get_issue("issue-1"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
