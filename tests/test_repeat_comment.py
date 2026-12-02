"""G21-4 回归测试：跨 run 重复结论评论抑制。

锁定：同指纹跨 run 被抑制、不同文本不被抑制、窗口 0 关闭、
FIX-G18 的 conclusion_marker/conclusion_fingerprint 被复用而非另造轮子。

跑法：python -m unittest tests.test_repeat_comment -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.core.worker import (  # noqa: E402
    SkipIssue,
    conclusion_fingerprint,
    conclusion_marker,
    conclusion_text_fingerprint,
)
from tests.eval_agent import (  # noqa: E402
    EvalPlane, FakeExecutor, PROJECT, STATES, make_worker, stop_patchers,
)

SHORT_A = "好的"
SHORT_B = "收到，会处理"


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


def make_issue() -> dict:
    desc = "请交付一段足够长的说明用于验证跨轮重复评论抑制逻辑是否正常工作。"
    return {
        "id": "issue-repeat-1", "name": "泛化标题",
        "description": desc,
        "description_html": f"<p>{desc}</p>",
        "description_stripped": desc,
        "sequence_id": 1,
        "state": "st-ready", "assignees": ["bot-1"],
        "updated_at": "2026-12-01T00:00:00+00:00",
    }


def run_once(plane: EvalPlane, store: StateStore, output: str, repeat_window: int = 3) -> None:
    issue = make_issue()
    ex = FakeExecutor(output)
    worker = make_worker(plane, store, ex)
    if repeat_window is not None:
        worker.agent_cfg["repeat_comment_window"] = repeat_window
    try:
        worker.handle_issue(PROJECT, issue, STATES)
        worker.flush_outbox()
    except SkipIssue:
        pass  # 短产出走 low_quality 移交，SkipIssue 是预期信号
    finally:
        stop_patchers(worker)


class TestFingerprintReuse(unittest.TestCase):
    def test_text_fingerprint_matches_conclusion_marker_roundtrip(self):
        html = "<p>需要你确认几点</p>"
        fp = conclusion_text_fingerprint(html)
        tagged = conclusion_marker(fp) + html
        self.assertEqual(conclusion_fingerprint(tagged), fp)

    def test_non_conclusion_html_has_no_fingerprint(self):
        self.assertIsNone(conclusion_fingerprint("<!--plane-agent-progress--><p>x</p>"))


class TestCrossRunSuppression(unittest.TestCase):
    def test_same_fingerprint_across_runs_is_suppressed(self):
        store = new_store()
        plane = EvalPlane(make_issue())
        try:
            run_once(plane, store, SHORT_A)  # too_short → 进度评论 + 结论评论
            first = len(plane.comments_added)
            run_once(plane, store, SHORT_A)  # 同产出 → 只新增进度评论，结论被抑制
            second = len(plane.comments_added)
            self.assertEqual(second - first, 1)
            evs = store.events_by_kinds(("repeat_comment",))
            self.assertEqual(len(evs), 1)
            self.assertTrue(json.loads(evs[0]["payload"]).get("suppressed"))
        finally:
            store.close()

    def test_different_text_is_not_suppressed(self):
        store = new_store()
        plane = EvalPlane(make_issue())
        try:
            run_once(plane, store, SHORT_A)
            first = len(plane.comments_added)
            run_once(plane, store, SHORT_B)
            second = len(plane.comments_added)
            self.assertEqual(second - first, 2)
            self.assertEqual(store.events_by_kinds(("repeat_comment",)), [])
        finally:
            store.close()

    def test_window_zero_disables_suppression(self):
        store = new_store()
        plane = EvalPlane(make_issue())
        try:
            run_once(plane, store, SHORT_A, repeat_window=0)
            first = len(plane.comments_added)
            run_once(plane, store, SHORT_A, repeat_window=0)
            second = len(plane.comments_added)
            self.assertEqual(second - first, 2)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
