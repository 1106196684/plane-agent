"""TRUST-4 回归测试：通知分级。

断言分类映射为纯函数、预算判定符合分级策略、needs_human 分支写 alert 事件、
心跳文案为静默层短文案；本轮不产生任何外部通知。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core import notify  # noqa: E402
from plane_agent.core.state import StateStore  # noqa: E402
from tests.eval_agent import EvalPlane, FakeExecutor, make_worker, stop_patchers  # noqa: E402


def _issue() -> dict:
    return {
        "id": "issue-notify-1",
        "name": "泛化标题：等待人工介入的工单",
        "description_html": "<p>请给出三条建议，每条注明理由。</p>",
        "description_stripped": "请给出三条建议，每条注明理由。",
        "sequence_id": 1,
        "state": "st-ready",
        "assignees": ["bot-1"],
        "updated_at": "2026-12-01T00:00:00+00:00",
    }


class TestClassify(unittest.TestCase):
    def test_documented_kinds_map_to_expected_levels(self):
        self.assertEqual(notify.classify("progress_heartbeat"), "silent")
        self.assertEqual(notify.classify("conclusion"), "summary")
        self.assertEqual(notify.classify("needs_human"), "alert")
        self.assertEqual(notify.classify("state_mismatch"), "alert")
        self.assertEqual(notify.classify("plane_unreachable"), "urgent")

    def test_unknown_kind_is_silent_and_pure(self):
        self.assertEqual(notify.classify("unlisted_event"), "silent")
        self.assertEqual(notify.classify("needs_human"), "alert")

    def test_notice_fields(self):
        n = notify.notice("needs_human", "标题", "详情")
        self.assertEqual(n.level, "alert")
        self.assertEqual(n.title, "标题")
        self.assertEqual(n.detail, "详情")


class TestShouldSurface(unittest.TestCase):
    def test_only_alert_and_urgent_surface(self):
        self.assertFalse(notify.should_surface("silent", 3))
        self.assertFalse(notify.should_surface("summary", 3))
        self.assertTrue(notify.should_surface("alert", 3))
        self.assertFalse(notify.should_surface("alert", 0))

    def test_urgent_bypasses_budget(self):
        self.assertTrue(notify.should_surface("urgent", 0))
        self.assertTrue(notify.should_surface("urgent", 3))


class TestNeedsHumanEvent(unittest.TestCase):
    def test_needs_human_branch_writes_alert_notice(self):
        issue = _issue()
        plane = EvalPlane(issue)
        store = StateStore(Path(tempfile.mkdtemp()) / "agent.db")
        # 阈值设为 1：一次状态不符即置 needs_human。
        self.assertTrue(store.record_state_mismatch(issue["id"], 1))
        worker = make_worker(plane, store, FakeExecutor("不会被调用"))
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)

        notices = [e for e in store.events() if e["kind"] == "notice"]
        self.assertEqual(len(notices), 1)
        payload = json.loads(notices[0]["payload"])
        self.assertEqual(payload["level"], "alert")
        self.assertIn("needs_human", payload["detail"])
        self.assertEqual(payload["surface"], "True")
        self.assertEqual(plane.comments_added, [], "notice 只写事件，不新增评论")


class TestHeartbeatWording(unittest.TestCase):
    def test_heartbeat_uses_short_silent_note(self):
        source = (
            Path(__file__).resolve().parents[1] / "plane_agent" / "core" / "worker.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("仍在处理，已运行", source)
        self.assertIn('progress.say("处理中")', source)
        self.assertEqual(notify.classify("progress_heartbeat"), "silent")


if __name__ == "__main__":
    unittest.main(verbosity=2)
