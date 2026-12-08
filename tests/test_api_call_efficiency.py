"""API-1/2/3：减少无效 Plane API 调用的一致性测试。

覆盖三条收口：
- API-1a 回复循环跳过终态工单（Done 无新评论不再每轮 comments()）
- API-1b 人工在终态工单追评（updated_at 漂移）时仍拉评论
- API-1c 429 全局冷却：冷却期 comments() 不发请求、指数退避、到期恢复
- API-2  labels() 类级 TTL 缓存跨轮生效，states() 不缓存
- API-3  空闲期拉长轮询间隔，webhook 令牌/有活立即恢复
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from plane_agent.adapter.plane import (
    PlaneClient,
    _LABEL_CACHE,
    clear_label_cache,
    LABEL_TTL_SEC,
)
from plane_agent.core.config import _default_cfg
from plane_agent.core.state import StateStore
from plane_agent.core.worker import Worker


class _FakePlane:
    def __init__(self):
        self._projects = []
        self._states = {}
        self._issues = {}
        self.comment_calls = []

    def projects(self, ids=None):
        return self._projects

    def states(self, pid):
        return self._states.get(pid, [])

    def issues(self, pid):
        return self._issues.get(pid, [])

    def labels(self, pid):
        return []

    def comments(self, pid, iid):
        self.comment_calls.append(iid)
        return []

    def add_comment(self, *a, **k):
        return "c1"

    def patch_issue(self, *a, **k):
        return {}

    def edit_comment(self, *a, **k):
        return None

    def delete_comment(self, *a, **k):
        return None

    def me(self):
        return {}


def _make_worker():
    cfg = _default_cfg()
    cfg.setdefault("plane", {})["agent_user_id"] = "bot-1"
    cfg["agent"]["resource_gate"]["enabled"] = False
    plane = _FakePlane()
    store = StateStore(Path(tempfile.mkdtemp()) / "agent.db")
    worker = Worker(cfg, plane, store)
    worker.gateway = MagicMock()
    worker.gateway.loaded_agent_vram_mb.return_value = 0
    return worker, plane, store


class TestReplyTerminalFilter(unittest.TestCase):
    """API-1a/b：_terminal_for_reply 判据。"""

    def setUp(self):
        self.worker, self.plane, self.store = _make_worker()
        self.groups = {"s-ready": "unstarted", "s-done": "completed", "s-cancel": "cancelled"}

    def tearDown(self):
        self.store.close()

    def test_active_issue_not_skipped(self):
        issue = {"id": "i1", "state": "s-ready", "updated_at": "2026-12-08T00:00:00Z"}
        self.assertFalse(self.worker._terminal_for_reply(issue, self.groups))

    def test_done_issue_without_user_change_is_skipped(self):
        issue = {"id": "i2", "state": "s-done", "updated_at": "2026-12-08T00:00:00Z"}
        # 无本地水位 → 视为用户没动过 → 跳过
        self.assertTrue(self.worker._terminal_for_reply(issue, self.groups))

    def test_done_issue_with_updated_at_drift_is_not_skipped(self):
        issue = {"id": "i3", "state": "s-done", "updated_at": "2026-12-08T01:00:00Z"}
        self.store.set_issue(issue_id="i3", project_id="p1", seq="X-1", done=1,
                             seen_updated_at="2026-12-08T00:00:00Z")
        # 人工在 Done 工单追评会刷新 updated_at → 漂移 → 不跳过
        self.assertFalse(self.worker._terminal_for_reply(issue, self.groups))

    def test_cancelled_issue_also_skipped(self):
        issue = {"id": "i4", "state": "s-cancel", "updated_at": "2026-12-08T00:00:00Z"}
        self.assertTrue(self.worker._terminal_for_reply(issue, self.groups))

    def test_unknown_state_not_skipped(self):
        issue = {"id": "i5", "state": "s-unknown", "updated_at": "2026-12-08T00:00:00Z"}
        self.assertFalse(self.worker._terminal_for_reply(issue, self.groups))

    def test_mutation_removing_terminal_check_would_fail(self):
        """变异体对照：去掉终态早返回后，活跃工单会被误判为终态跳过。

        实测：把 `if state_group not in {...}: return False` 改成 `if False`，
        test_active_issue_not_skipped 立即变红（活跃工单无 seen_updated_at →
        落到漂移判据返回 True）。此用例固化正确口径，防补丁式退化。
        """
        active = {"id": "i6", "state": "s-ready", "updated_at": "2026-12-08T00:00:00Z"}
        self.assertFalse(self.worker._terminal_for_reply(active, self.groups))
        done = {"id": "i7", "state": "s-done", "updated_at": "2026-12-08T00:00:00Z"}
        self.assertTrue(self.worker._terminal_for_reply(done, self.groups))
        self.assertNotEqual(
            self.worker._terminal_for_reply(active, self.groups),
            self.worker._terminal_for_reply(done, self.groups),
        )


class TestRateLimitCooldown(unittest.TestCase):
    """API-1c：429 全局冷却。"""

    def setUp(self):
        PlaneClient.reset_rate_limit()

    def tearDown(self):
        PlaneClient.reset_rate_limit()

    def _client(self):
        return PlaneClient("http://localhost:8080", "ws", "fake-token-not-real")

    def test_cooling_comments_returns_empty_without_http(self):
        PlaneClient._rate_limit_until = __import__("time").monotonic() + 60
        c = self._client()
        with patch.object(c, "_call") as call:
            self.assertEqual(c.comments("p1", "i1"), [])
            call.assert_not_called()
        self.assertEqual(PlaneClient.rate_limit_status()["skips"], 1)

    def test_429_without_retry_after_enters_cooldown(self):
        import urllib.error
        from plane_agent.adapter.plane import PlaneError

        c = self._client()
        resp = MagicMock()
        resp.code = 429
        resp.headers = None
        resp.read.return_value = b""
        with patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(
                "http://x", 429, "too many", None, None)):
            with self.assertRaises(PlaneError) as ctx:
                c._call("GET", "/api/v1/x/")
        self.assertEqual(ctx.exception.status, 429)
        self.assertTrue(PlaneClient.rate_limit_status()["cooling"])
        self.assertGreaterEqual(PlaneClient.rate_limit_status()["remaining_sec"], 29)

    def test_exponential_backoff_grows_and_caps(self):
        import time
        base = time.monotonic()
        for i in range(1, 7):
            PlaneClient._enter_rate_limit()
            self.assertEqual(PlaneClient._rate_limit_streak, i)
            remaining = PlaneClient.rate_limit_status()["remaining_sec"]
            # 30/60/120/240/300/300，允许 1s 误差
            expected = min(30 * (2 ** min(i - 1, 4)), 300)
            self.assertLessEqual(abs(remaining - expected), 1,
                                 f"第 {i} 次退避应约 {expected}s，实际 {remaining}s")

    def test_reset_clears_all_state(self):
        PlaneClient._enter_rate_limit()
        PlaneClient.reset_rate_limit()
        s = PlaneClient.rate_limit_status()
        self.assertFalse(s["cooling"])
        self.assertEqual(s["streak"], 0)
        self.assertEqual(s["skips"], 0)


class TestLabelCache(unittest.TestCase):
    """API-2：labels TTL 缓存。"""

    def setUp(self):
        clear_label_cache()

    def tearDown(self):
        clear_label_cache()

    def _client(self):
        return PlaneClient("http://localhost:8080", "ws", "fake-token-not-real")

    def test_labels_cached_across_instances(self):
        c1 = self._client()
        c2 = self._client()
        with patch.object(c1, "_call", return_value={"results": [{"id": "l1", "name": "代码"}]}) as call:
            self.assertEqual(c1.labels("p1")[0]["name"], "代码")
            self.assertEqual(c2.labels("p1")[0]["name"], "代码")
            self.assertEqual(call.call_count, 1)

    def test_expired_cache_refetches(self):
        c = self._client()
        import time
        _LABEL_CACHE["p1"] = (time.monotonic() - LABEL_TTL_SEC - 1, [{"id": "old"}])
        with patch.object(c, "_call", return_value={"results": [{"id": "new"}]}) as call:
            self.assertEqual(c.labels("p1")[0]["id"], "new")
            call.assert_called_once()

    def test_clear_cache_forces_refetch(self):
        c = self._client()
        with patch.object(c, "_call", return_value={"results": [{"id": "a"}]}) as call:
            c.labels("p1")
            clear_label_cache()
            c.labels("p1")
            self.assertEqual(call.call_count, 2)


class TestIdlePollInterval(unittest.TestCase):
    """API-3：空闲期拉长间隔。"""

    class _StopWatch(BaseException):
        """BaseException 子类：穿透 run_watch 的 except Exception，跳出无限循环。"""

    def _run_watch_one_cycle(self, cfg, results, got_token=False):
        from plane_agent import cli

        calls = {"timeouts": []}
        sem = MagicMock()
        sem.acquire.side_effect = lambda timeout: (calls["timeouts"].append(timeout), got_token)[1]
        lock = MagicMock()
        counter = {"n": 0}

        def acquire_lock():
            if counter["n"] >= len(results):
                raise self._StopWatch
            return True

        lock.acquire.side_effect = acquire_lock

        def run(cfg_arg):
            value = results[counter["n"]]
            counter["n"] += 1
            return value

        with patch.object(cli.time, "sleep"), self.assertRaises(self._StopWatch):
            cli.run_watch(cfg, 15, wakeup_sem=sem, lock=lock, runner=run)
        return calls["timeouts"]

    def test_idle_interval_engages_after_threshold(self):
        cfg = _default_cfg()
        cfg["agent"]["idle_poll_seconds"] = 60
        cfg["agent"]["idle_poll_after_rounds"] = 2
        timeouts = self._run_watch_one_cycle(cfg, [0, 0, 0])
        # 第 1、2 轮仍基础间隔；第 2 轮结束 idle_streak=2 达到阈值，第 3 轮起空闲间隔
        self.assertEqual(timeouts[:2], [15, 15])
        self.assertEqual(timeouts[2:], [60, 60])

    def test_work_resets_idle_interval(self):
        cfg = _default_cfg()
        cfg["agent"]["idle_poll_seconds"] = 60
        cfg["agent"]["idle_poll_after_rounds"] = 1
        timeouts = self._run_watch_one_cycle(cfg, [0, 1, 0])
        self.assertEqual(timeouts[0], 15)   # base
        self.assertEqual(timeouts[1], 60)   # 1 轮无活后空闲
        self.assertEqual(timeouts[2], 15)   # 有活立即恢复基础

    def test_webhook_token_resets_idle(self):
        cfg = _default_cfg()
        cfg["agent"]["idle_poll_seconds"] = 60
        cfg["agent"]["idle_poll_after_rounds"] = 1
        # got_token=True 场景只需验证一次：acquire 拿到令牌立即用基础间隔
        timeouts = self._run_watch_one_cycle(cfg, [0], got_token=True)
        self.assertEqual(timeouts[0], 15)


if __name__ == "__main__":
    unittest.main()
