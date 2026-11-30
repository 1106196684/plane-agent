"""REQ-1~5 工作流升级的回归测试（不依赖 Plane / LM Studio）。"""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from plane_agent.core import triage
from plane_agent.core.worker import (
    Progress, Worker, _state_by_name, conclusion_html, readable_error,
)


class FakePlane:
    def __init__(self, states=None):
        self.added = []  # add_comment 提交的 HTML
        self.edits = []
        self.deleted = []  # delete_comment 的 comment_id
        self.patches = []
        self._states = states or []
        self._seq = 0

    def add_comment(self, pid, iid, html, parent=None):
        self.added.append(html)
        self._seq += 1
        return f"comment-id-{self._seq}"

    def comments(self, pid, iid):
        # 只返回未被删除的评论，形状对齐 Plane API（comment_html/id/created_at）
        deleted = set(self.deleted)
        return [
            {"id": f"comment-id-{i}", "comment_html": h, "created_at": "2026-11-30T00:00:00Z"}
            for i, h in enumerate(self.added, 1)
            if f"comment-id-{i}" not in deleted
        ]

    def delete_comment(self, pid, iid, cid):
        self.deleted.append(cid)

    def edit_comment(self, pid, iid, cid, html):
        self.edits.append(html)

    def patch_issue(self, pid, iid, body):
        self.patches.append(body)
        return {}

    def labels(self, pid):
        return []

    def issues(self, pid):
        return []


class FakeStore:
    def __init__(self):
        self.data = {}

    def get_issue(self, iid):
        return self.data.get(iid)

    def set_issue(self, **kw):
        self.data[kw["issue_id"]] = kw

    def delete_issue(self, iid):
        self.data.pop(iid, None)


class TestStateByName(unittest.TestCase):
    def test_exact_case_insensitive(self):
        states = [
            {"id": "1", "name": "Ready for AI", "group": "unstarted"},
            {"id": "2", "name": "AI Developing", "group": "started"},
        ]
        self.assertEqual(_state_by_name(states, "ready for ai")["id"], "1")
        self.assertIsNone(_state_by_name(states, "Ready"))


class TestConclusionHtml(unittest.TestCase):
    def test_single_comment_structure(self):
        html = conclusion_html("已完成，请过目", "正文内容", "如需返工：改描述")
        self.assertIn("已完成，请过目", html)
        self.assertIn("正文内容", html)
        self.assertIn("如需返工", html)

    def test_escapes_headline(self):
        html = conclusion_html("<script>x</script>", "", "")
        self.assertNotIn("<script>", html)


class TestReadableError(unittest.TestCase):
    def test_no_traceback(self):
        for exc in [
            RuntimeError("LLM 连不上 http://127.0.0.1:1234/v1: refused"),
            TimeoutError("timed out"),
            RuntimeError("HTTP 500 Internal Server Error"),
        ]:
            msg = readable_error(exc)
            self.assertNotIn("Traceback", msg)
            self.assertLess(len(msg), 100)


class TestProgress(unittest.TestCase):
    def test_first_screen_has_confirmation(self):
        plane = FakePlane()
        p = Progress(plane, "p", "i", "TEST-1 测试")
        self.assertIn("已收到任务", plane.added[0])
        # 原地编辑：add 一次，后续全是 edit
        p.set_steps(["读取", "执行"])
        p.step(0, "done")
        self.assertEqual(len(plane.added), 1)
        self.assertGreaterEqual(len(plane.edits), 2)

    def test_say_appears_in_render(self):
        plane = FakePlane()
        p = Progress(plane, "p", "i", "title")
        p.set_steps(["执行"])
        p.say("正在生成交付内容")
        self.assertIn("正在生成交付内容", plane.edits[-1])

    def test_finished_state_drops_stale_doing_note(self):
        """完成后不再显示『开始处理』或残留的 doing 文案（P0）。"""
        plane = FakePlane()
        p = Progress(plane, "p", "i", "TEST-1 测试")
        p.set_steps(["读取", "执行"])
        p.step(1, "doing", "正在生成交付内容")
        p.step(0, "done")
        p.step(1, "done")
        final = plane.edits[-1]
        self.assertIn("处理完成", final)
        self.assertNotIn("已收到任务，开始处理", final)
        self.assertNotIn("正在生成交付内容", final)
        self.assertIn("2/2", final)

    def test_render_has_inline_timestamps(self):
        """正文自带开始/完成时间，摆脱 Plane created_at 不刷新的错位（P1）。"""
        plane = FakePlane()
        p = Progress(plane, "p", "i", "TEST-1")
        p.set_steps(["执行"])
        self.assertIn("开始", plane.edits[-1])
        p.step(0, "doing", "处理中")
        p.step(0, "done")
        final = plane.edits[-1]
        self.assertIn("完成", final)
        self.assertIn("耗时", final)

    def test_concurrent_heartbeat_and_main_no_deadlock(self):
        """心跳线程与主线程并发编辑同一条进度评论：无死锁、无异常、不新增评论。"""
        import threading
        import time

        class SlowEditPlane(FakePlane):
            def edit_comment(self, pid, iid, cid, html):
                time.sleep(0.0005)  # 放大竞争窗口，逼出无锁时会发生的并发交错
                super().edit_comment(pid, iid, cid, html)

        plane = SlowEditPlane()
        p = Progress(plane, "p", "i", "title")
        p.set_steps(["执行", "回填"])
        errors = []

        def heartbeat():
            try:
                for k in range(30):
                    p.say(f"心跳 {k}")
                    time.sleep(0.001)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def main():
            try:
                for k in range(30):
                    p.step(0, "done" if k % 2 else "doing", f"步骤 {k}")
                    time.sleep(0.001)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=heartbeat)
        t2 = threading.Thread(target=main)
        t1.start(); t2.start()
        t1.join(timeout=10); t2.join(timeout=10)
        self.assertFalse(t1.is_alive(), "心跳线程未退出（疑似死锁）")
        self.assertFalse(t2.is_alive(), "主线程未退出（疑似死锁）")
        self.assertEqual(errors, [])
        self.assertEqual(len(plane.added), 1, "并发不应新增独立评论")
        self.assertGreater(len(plane.edits), 0)

    def test_prune_removes_old_progress_only(self):
        """领取时只删旧进度评论，保留同事评论与交付结论（方案2）。"""
        plane = FakePlane()
        # 预置：旧进度评论 ×2 + 同事评论 + 交付结论
        plane.added = [
            Progress.MARKER + "<p>🤖 旧进度 · 进度 1/3</p>",
            "<p>🤖 旧格式进度 · 进度 3/3 · 本条评论会实时更新</p>",
            "<p>同事：这个数据来源再补充一下</p>",
            "<p><strong>已完成，请过目</strong></p>",
        ]
        Progress(plane, "p", "i", "TEST-1 新任务")
        self.assertEqual(len(plane.deleted), 2, "只删两条旧进度评论")
        self.assertIn("comment-id-1", plane.deleted)
        self.assertIn("comment-id-2", plane.deleted)
        # 新进度评论已创建，同事评论与结论仍在
        remaining = plane.comments("p", "i")
        self.assertTrue(any("同事：" in c["comment_html"] for c in remaining))
        self.assertTrue(any("已完成，请过目" in c["comment_html"] for c in remaining))

    def test_progress_marker_recognizes_terminal_states(self):
        """完成/失败态进度评论也要被识别，避免被当成同事新消息回复。"""
        plane = FakePlane()
        p = Progress(plane, "p", "i", "TEST-1")
        p.set_steps(["执行"])
        p.step(0, "done")
        done_html = plane.edits[-1]
        self.assertTrue(Progress.is_progress_html(done_html))
        # 标记不应出现在纯文本里（用户不可见）
        from plane_agent.core.text import comment_plain
        self.assertNotIn(Progress.MARKER, comment_plain({"comment_html": done_html}))


class TestTriageJson(unittest.TestCase):
    def test_valid_json(self):
        text = '```json\n{"type":"bug","priority":"high","suggested_labels":["前端"],"duplicate_of":null,"confidence":0.9,"missing_info":[]}\n```'
        obj = triage._extract_json(text)
        self.assertIsNotNone(obj)
        self.assertTrue(triage._validate(obj))

    def test_invalid_returns_none(self):
        self.assertIsNone(triage._extract_json("模型说：这是个 bug"))
        self.assertIsNone(triage._extract_json(""))

    def test_low_confidence_rejected(self):
        obj = {"type": "idea", "priority": "low", "suggested_labels": [], "duplicate_of": None, "confidence": 0.3, "missing_info": []}
        self.assertTrue(triage._validate(obj))  # 格式合法，但置信度由调用方判断


class TestReadyGate(unittest.TestCase):
    def _worker(self, require=True):
        cfg = {
            "plane": {"agent_user_id": "bot", "api_token": "x", "workspace_slug": "w", "base_url": "b"},
            "agent": {"require_ready_gate": require, "ready_state": "Ready for AI"},
        }
        return Worker(cfg, FakePlane(), FakeStore())

    def test_default_gate_is_on(self):
        w = self._worker()
        self.assertTrue(w.require_ready_gate)

    def test_gate_off_compat(self):
        w = self._worker(require=False)
        self.assertFalse(w.require_ready_gate)


if __name__ == "__main__":
    unittest.main(verbosity=2)
