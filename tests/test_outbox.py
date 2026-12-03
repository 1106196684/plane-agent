"""ADV-1 回归测试：SQLite 四件套 + outbox 幂等 + 429 Retry-After。

跑法：python -m unittest tests/test_outbox.py -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.adapter.plane import PlaneClient, PlaneError  # noqa: E402
from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.core.worker import Worker, conclusion_marker, error_kind_of  # noqa: E402
from plane_agent.core.worker import SkipIssue  # noqa: E402


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


class FakePlane:
    """记录写调用；可注入异常模拟崩溃/限流。"""

    def __init__(self) -> None:
        self.comments_added: list[str] = []
        self.patched: list[dict] = []
        self.fail_add_comment = False
        self.fail_comments_scan = False
        self.issue_state = "st-backlog"
        self.verify_issue = True  # OPT-2：patch 后回读是否反映新状态

    def add_comment(self, project_id, issue_id, html, parent=None):
        if self.fail_add_comment:
            raise PlaneError("HTTP 503 服务不可用", status=503)
        self.comments_added.append(html)
        return "c-1"

    def patch_issue(self, project_id, issue_id, body):
        self.patched.append(body)
        if self.verify_issue and "state" in body:
            self.issue_state = body["state"]  # 模拟 Plane 真的改了状态
        return {}

    def issue(self, project_id, issue_id):
        return {"state": self.issue_state, "id": issue_id}

    def comments(self, project_id, issue_id):
        if self.fail_comments_scan:
            raise PlaneError("HTTP 503 服务不可用", status=503)
        return [
            {"id": f"c-{i}", "comment_html": h}
            for i, h in enumerate(self.comments_added, 1)
        ]


def make_worker(store: StateStore, plane: FakePlane) -> Worker:
    cfg = {
        "plane": {"agent_user_id": "bot-1"},
        "agent": {},
    }
    return Worker(cfg, plane, store)  # type: ignore[arg-type]


class TestSQLitePragmas(unittest.TestCase):
    def test_wal_and_busy_timeout(self):
        store = new_store()
        self.assertEqual(str(store.pragma("journal_mode")).lower(), "wal")
        self.assertEqual(store.pragma("busy_timeout"), 5000)
        self.assertEqual(store.pragma("foreign_keys"), 1)

    def test_outbox_table_exists(self):
        store = new_store()
        names = {r[0] for r in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        self.assertIn("outbox", names)


class TestOutboxIdempotency(unittest.TestCase):
    def test_same_key_insert_twice_keeps_one_row(self):
        store = new_store()
        args = ("i-1", "add_comment", {"html": "x"}, "i-1:add_comment:abc")
        self.assertTrue(store.enqueue(*args))
        self.assertFalse(store.enqueue(*args))
        self.assertEqual(len(store.pending_ops()), 1)

    def test_enqueue_many_is_atomic_on_conflict(self):
        store = new_store()
        store.enqueue("i-1", "add_comment", {"html": "x"}, "k1")
        added = store.enqueue_many([
            ("i-1", "add_comment", {"html": "x"}, "k1"),  # 重复
            ("i-1", "patch_issue", {"body": {"state": "s"}}, "k2"),  # 新
        ])
        self.assertEqual(added, 1)
        self.assertEqual(len(store.pending_ops()), 2)

    def test_enqueue_many_keys_reports_exact_dropped_op(self):
        """G21R-1：总数无法定位是哪条被吞，key 集合可精确判断 patch 是否被跳。"""
        store = new_store()
        store.enqueue("i-1", "patch_issue", {"body": {}}, "i-1:patch_issue:review:run:19")
        added, keys = store.enqueue_many_keys([
            # 评论被 G21-4 抑制的模拟：这个 key 是新入队的
            ("i-1", "add_comment", {"html": "x"}, "i-1:add_comment:fp"),
            # patch 撞旧键（无 run 粒度）→ 应被吞
            ("i-1", "patch_issue", {"body": {}}, "i-1:patch_issue:review:run:19"),
        ])
        self.assertEqual(added, 1)
        self.assertIn("i-1:add_comment:fp", keys)
        self.assertNotIn("i-1:patch_issue:review:run:19", keys)
        store.close()

    def test_same_issue_different_runs_each_get_patch(self):
        """G21R-1 B1：同一 issue 不同 run_id 两次完成 → 两条 patch 均入队。"""
        store = new_store()
        run19 = "i-1:patch_issue:human review:run:19"
        run21 = "i-1:patch_issue:human review:run:21"
        _, first = store.enqueue_many_keys([
            ("i-1", "patch_issue", {"body": {"state": "review"}}, run19)
        ])
        _, second = store.enqueue_many_keys([
            ("i-1", "patch_issue", {"body": {"state": "review"}}, run21)
        ])
        self.assertIn(run19, first)
        self.assertIn(run21, second)
        patch_ops = [o for o in store.pending_ops() if o["op"] == "patch_issue"]
        self.assertEqual(len(patch_ops), 2)
        store.close()

    def test_same_run_repeat_is_still_idempotent(self):
        """G21R-1 B2：同 run 重复 → 只一条（幂等仍生效）。"""
        store = new_store()
        key = "i-1:patch_issue:human review:run:21"
        first_added, first_keys = store.enqueue_many_keys([
            ("i-1", "patch_issue", {"body": {}}, key)
        ])
        second_added, second_keys = store.enqueue_many_keys([
            ("i-1", "patch_issue", {"body": {}}, key)
        ])
        self.assertEqual(first_added, 1)
        self.assertEqual(second_added, 0)
        self.assertIn(key, first_keys)
        self.assertNotIn(key, second_keys)
        self.assertEqual(len([o for o in store.pending_ops() if o["op"] == "patch_issue"]), 1)
        store.close()

    def test_crash_before_flush_then_restart_sends_exactly_once(self):
        """模拟结论评论已入队、发送前崩溃：重建 worker 后 flush 补发，评论恰好一条。"""
        store = new_store()
        plane = FakePlane()
        ops = [
            ("i-1", "add_comment", {"project_id": "p", "issue_id": "i-1", "html": "<p>结论</p>"}, "i-1:add_comment:fp"),
            ("i-1", "patch_issue", {"project_id": "p", "issue_id": "i-1", "body": {"state": "review"}}, "i-1:patch_issue:review"),
        ]
        store.enqueue_many(ops)
        # 崩溃：此刻 Plane 上什么都没有
        self.assertEqual(len(plane.comments_added), 0)
        # 重启：新 worker 首轮 flush 补发
        worker = make_worker(store, plane)
        worker.flush_outbox()
        self.assertEqual(len(plane.comments_added), 1)
        self.assertEqual(len(plane.patched), 1)
        self.assertEqual(store.outbox_counts().get("sent"), 2)
        # 再次 flush 不重复发送
        worker.flush_outbox()
        self.assertEqual(len(plane.comments_added), 1)

    def test_send_then_crash_window_dedupes(self):
        """P2-1：Plane 已收到结论评论、本地 mark_sent 前崩溃 → 重启 flush 不重复发。"""
        store = new_store()
        plane = FakePlane()
        fp = "abc123deadbeef00"
        tagged = conclusion_marker(fp) + "<p>结论</p>"
        # 崩溃前：Plane 已收到这条评论，但本地 outbox 仍是 pending
        plane.comments_added.append(tagged)
        store.enqueue(
            "i-1", "add_comment",
            {"project_id": "p", "issue_id": "i-1", "html": tagged},
            f"i-1:add_comment:{fp}",
        )
        self.assertEqual(len(plane.comments_added), 1)
        worker = make_worker(store, plane)
        worker.flush_outbox()
        # 不重复发送，但本地标记为已送达
        self.assertEqual(len(plane.comments_added), 1)
        self.assertEqual(store.outbox_counts().get("sent"), 1)

    def test_different_fingerprint_comment_not_skipped(self):
        """不同指纹的评论不能被误判为已送达（避免误吞别的结论）。"""
        store = new_store()
        plane = FakePlane()
        plane.comments_added.append(conclusion_marker("otherfp") + "<p>别人的结论</p>")
        tagged = conclusion_marker("minefp") + "<p>我的结论</p>"
        store.enqueue(
            "i-1", "add_comment",
            {"project_id": "p", "issue_id": "i-1", "html": tagged},
            "i-1:add_comment:minefp",
        )
        make_worker(store, plane).flush_outbox()
        self.assertEqual(len(plane.comments_added), 2)  # 新评论照常发出

    def test_scan_failure_fails_open_to_send(self):
        """去重扫描失败时照常发送，避免漏发结论评论。"""
        store = new_store()
        plane = FakePlane()
        plane.fail_comments_scan = True
        tagged = conclusion_marker("fp") + "<p>结论</p>"
        store.enqueue(
            "i-1", "add_comment",
            {"project_id": "p", "issue_id": "i-1", "html": tagged},
            "i-1:add_comment:fp",
        )
        make_worker(store, plane).flush_outbox()
        self.assertEqual(len(plane.comments_added), 1)
        self.assertEqual(store.outbox_counts().get("sent"), 1)

    def test_fail_twice_marks_dead(self):
        store = new_store()
        plane = FakePlane()
        plane.fail_add_comment = True
        store.enqueue("i-1", "add_comment", {"project_id": "p", "issue_id": "i-1", "html": "x"}, "k")
        worker = make_worker(store, plane)
        worker.flush_outbox()  # attempt 1 -> pending
        worker.flush_outbox()  # attempt 2 -> dead
        counts = store.outbox_counts()
        self.assertEqual(counts.get("dead"), 1)
        self.assertEqual(len(plane.comments_added), 0)


class TestStateVerification(unittest.TestCase):
    """OPT-2：写入后回读 Plane 真实状态，不采信 API 200。"""

    def _enqueue_patch(self, store):
        store.enqueue(
            "i-1", "patch_issue",
            {"project_id": "p", "issue_id": "i-1", "body": {"state": "st-review"}},
            "i-1:patch_issue:review",
        )

    def test_readback_match_marks_sent(self):
        store = new_store()
        plane = FakePlane()
        self._enqueue_patch(store)
        make_worker(store, plane).flush_outbox()
        self.assertEqual(store.outbox_counts().get("sent"), 1)

    def test_readback_mismatch_does_not_mark_sent(self):
        """Plane 返回 200 但回读状态没变 → 不能标 sent，交回下轮重试。"""
        store = new_store()
        plane = FakePlane()
        plane.verify_issue = False  # 模拟 API 说成功、实际状态没变
        self._enqueue_patch(store)
        make_worker(store, plane).flush_outbox()
        counts = store.outbox_counts()
        self.assertNotIn("sent", counts)  # 没有 sent（返回 None 表示 0）
        self.assertIsNone(counts.get("dead"))
        # 下一轮恢复后能成功补发
        plane.verify_issue = True
        make_worker(store, plane).flush_outbox()
        self.assertEqual(store.outbox_counts().get("sent"), 1)

    def test_readback_error_goes_through_fail_path(self):
        """回读抛网络异常 → 走既有失败路径，不抛出未捕获异常。"""
        store = new_store()
        plane = FakePlane()
        plane.verify_issue = False
        # 让 issue() 抛异常
        plane.issue = lambda *a, **k: (_ for _ in ()).throw(PlaneError("HTTP 503"))
        self._enqueue_patch(store)
        worker = make_worker(store, plane)
        worker.flush_outbox()  # 不应抛出
        self.assertNotIn("sent", store.outbox_counts())

    def test_switch_off_skips_readback(self):
        """verify_state_after_write=false 时退回旧行为（只信返回码）。"""
        store = new_store()
        plane = FakePlane()
        plane.verify_issue = False
        self._enqueue_patch(store)
        worker = make_worker(store, plane)
        worker.verify_state_after_write = False
        worker.flush_outbox()
        self.assertEqual(store.outbox_counts().get("sent"), 1)

    def test_switch_defaults_to_true(self):
        worker = make_worker(new_store(), FakePlane())
        self.assertTrue(worker.verify_state_after_write)


class TestErrorKind(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(error_kind_of(SkipIssue("low_quality")), "skip")
        self.assertEqual(error_kind_of(PlaneError("HTTP 500", status=500)), "plane")
        self.assertEqual(error_kind_of(RuntimeError("boom")), "other")

    def test_old_runs_table_gets_error_kind_column(self):
        import sqlite3
        db = Path(tempfile.mkdtemp()) / "old.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, issue_id TEXT, "
            "model TEXT, prompt TEXT, status TEXT, output_len INTEGER, "
            "elapsed_ms INTEGER, created_at TEXT)"
        )
        conn.commit(); conn.close()
        store = StateStore(db)
        cols = [r[1] for r in store._conn.execute("PRAGMA table_info(runs)")]
        self.assertIn("error_kind", cols)
        store.log_run("i-1", "m", "p", "error", 0, 100, error_kind="plane")
        self.assertEqual(store.recent_runs()[0]["error_kind"], "plane")


class TestRetryAfter(unittest.TestCase):
    def _http_error(self, code: int, headers=None) -> Exception:
        import io
        resp = mock.MagicMock()
        resp.code = code
        resp.read.return_value = b'{"error":"rate limit"}'
        resp.headers = headers or {}
        return __import__("urllib.error", fromlist=["HTTPError"]).HTTPError(
            "http://x", code, "err", resp.headers, io.BytesIO(b"")
        )

    def test_429_with_retry_after_retries_once(self):
        client = PlaneClient("http://x", "ws", "tok")
        from urllib.error import HTTPError
        err = HTTPError("http://x", 429, "err", {"Retry-After": "1"}, None)

        responses = [err, mock.MagicMock()]
        responses[1].__enter__ = mock.Mock(return_value=responses[1])
        responses[1].__exit__ = mock.Mock(return_value=False)
        responses[1].read.return_value = b'{"id":"ok"}'

        with mock.patch("plane_agent.adapter.plane.urllib.request.urlopen", side_effect=responses) as urlopen, \
             mock.patch("plane_agent.adapter.plane.time.sleep") as sleep:
            result = client._call("GET", "/ping")
        self.assertEqual(result, {"id": "ok"})
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_429_without_retry_after_does_not_retry(self):
        client = PlaneClient("http://x", "ws", "tok")
        from urllib.error import HTTPError
        err = HTTPError("http://x", 429, "err", {}, None)

        with mock.patch("plane_agent.adapter.plane.urllib.request.urlopen", side_effect=err) as urlopen, \
             mock.patch("plane_agent.adapter.plane.time.sleep") as sleep:
            with self.assertRaises(PlaneError) as ctx:
                client._call("GET", "/ping")
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()
        self.assertIn("Retry-After", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
