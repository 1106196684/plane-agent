"""WH-1~4 webhook 接收器与令牌唤醒链路测试。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from plane_agent.adapter.webhook import (
    EventDedupe,
    WebhookReceiver,
    extract_actor,
    extract_signal_fields,
)
from plane_agent.cli import _release_token, run_watch

SECRET = "test-webhook-secret"
SSE_TOKEN = "test-sse-token"
ORIGIN = "http://localhost:8080"


def _cfg(**overrides):
    cfg = {
        "plane": {"base_url": ORIGIN},
        "webhook": {
            "enabled": True,
            "port": 0,
            "bind": "127.0.0.1",
            "secret_env": "TEST_WEBHOOK_SECRET",
            "sse_token_env": "TEST_SSE_TOKEN",
            "allowed_origins": [],
        },
    }
    cfg["webhook"].update(overrides)
    return cfg


def _signed(payload: dict, *, secret: str = SECRET) -> tuple[bytes, dict]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Plane-Signature": sig, "Content-Type": "application/json"}


def _event(event_id="evt-1", **extra):
    return {"event": "workitem.updated", "event_id": event_id, **extra}


class _Env:
    def __enter__(self):
        self.old = (os.environ.get("TEST_WEBHOOK_SECRET"), os.environ.get("TEST_SSE_TOKEN"))
        os.environ["TEST_WEBHOOK_SECRET"] = SECRET
        os.environ["TEST_SSE_TOKEN"] = SSE_TOKEN
        return self

    def __exit__(self, *args):
        for key, val in zip(("TEST_WEBHOOK_SECRET", "TEST_SSE_TOKEN"), self.old):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


def _post(base: str, raw: bytes, headers: dict):
    req = Request(base + "/webhook", data=raw, headers=headers, method="POST")
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status
    except HTTPError as exc:
        return exc.code


class ActorExtractionTests(unittest.TestCase):
    """P0 真机确认过的字段：activity.actor / data.updated_by / data.created_by。"""

    def test_activity_actor_object_wins(self):
        payload = {
            "event": "issue", "action": "updated",
            "activity": {"actor": {"id": "actor-1", "first_name": "AI"}},
            "data": {"id": "i-1", "project": "p-1", "updated_by": "fallback"},
        }
        self.assertEqual(extract_actor(payload), "actor-1")
        sig = extract_signal_fields(payload)
        self.assertEqual(sig["actor"], "actor-1")
        self.assertEqual(sig["entity"], "i-1")
        self.assertEqual(sig["project"], "p-1")
        self.assertEqual(sig["action"], "updated")

    def test_data_updated_by_fallback(self):
        self.assertEqual(extract_actor({"data": {"updated_by": "u-1"}}), "u-1")
        self.assertEqual(extract_actor({"data": {"created_by": "c-1"}}), "c-1")

    def test_comment_actor_fallback(self):
        self.assertEqual(
            extract_actor({"data": {"comment": {"actor_id": "a-1"}}}), "a-1"
        )

    def test_missing_actor_returns_none(self):
        self.assertIsNone(extract_actor({}))
        self.assertIsNone(extract_actor({"data": {"updated_by": None}}))

    def test_real_plane_v1_shape(self):
        """按 webhook_logs 真实形态构造，确认不依赖 updated_by_id。"""
        payload = {
            "event": "issue_comment", "action": "created", "webhook_id": "w-1",
            "activity": {"field": "comment", "actor": {"id": "d1be38a0", "first_name": "AI"}},
            "data": {"id": "c-1", "project": "40ba822f", "updated_by": None,
                     "created_by": "d1be38a0", "comment": {"id": "c-1"}},
        }
        self.assertEqual(extract_actor(payload), "d1be38a0")
        sig = extract_signal_fields(payload)
        self.assertEqual(sig["entity"], "c-1")
        self.assertEqual(sig["project"], "40ba822f")


class WebhookDedupeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "webhook.db"

    def tearDown(self):
        self._tmp.cleanup()

    def test_ttl_prune_removes_old_rows(self):
        dedupe = EventDedupe(self.db)
        self.assertTrue(dedupe.is_new("fresh"))
        old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        with dedupe._lock:
            dedupe._conn.execute(
                "INSERT INTO webhook_events (event_id, created_at) VALUES (?, ?)", ("old", old)
            )
            dedupe._conn.commit()
        self.assertEqual(dedupe.count(), 2)
        # is_new 顺手清理：新事件触发清理，旧行被删
        self.assertTrue(dedupe.is_new("fresh2"))
        self.assertEqual(dedupe.count(), 2)
        self.assertEqual(dedupe.prune(), 0)
        dedupe.close()

    def test_concurrent_dedupe_no_lock_error(self):
        dedupe = EventDedupe(self.db)
        errors = []
        seen = set()
        guard = threading.Lock()

        def worker(n):
            try:
                for i in range(20):
                    eid = f"e-{n}-{i}"
                    if dedupe.is_new(eid):
                        with guard:
                            seen.add(eid)
                    dedupe.prune()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual(errors, [], f"并发去重报错: {errors}")
        self.assertEqual(len(seen), 120)
        dedupe.close()


class WebhookReceiverTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._env = _Env().__enter__()
        self.wakes = []
        self.receiver = WebhookReceiver(
            _cfg(), lambda: self.wakes.append(time.monotonic()),
            Path(self._tmp.name) / "webhook.db",
        )
        self.server = self.receiver.start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def tearDown(self):
        self.receiver.stop()
        self._env.__exit__(None, None, None)
        self._tmp.cleanup()

    def test_healthz(self):
        with urlopen(self.base + "/healthz", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

    def test_no_signature_returns_401_and_no_wakeup(self):
        raw, _ = _signed(_event())
        self.assertEqual(_post(self.base, raw, {"Content-Type": "application/json"}), 401)
        self.assertEqual(self.wakes, [])
        self.assertEqual(self.receiver.dedupe.count(), 0)

    def test_bad_signature_returns_401(self):
        raw, _ = _signed(_event(), secret="wrong-secret")
        self.assertEqual(_post(self.base, raw, {"X-Plane-Signature": "deadbeef"}), 401)
        self.assertEqual(self.wakes, [])

    def test_valid_signature_wakes_once_and_idempotent(self):
        raw, headers = _signed(_event("evt-same"))
        self.assertEqual(_post(self.base, raw, headers), 200)
        self.assertEqual(len(self.wakes), 1)
        # delivery 变化但 event_id 相同 → 仍只唤醒一次
        raw2, headers2 = _signed(_event("evt-same"))
        headers2["X-Plane-Delivery"] = "another-delivery-id"
        self.assertEqual(_post(self.base, raw2, headers2), 200)
        self.assertEqual(len(self.wakes), 1, "必须用 event_id 而非 X-Plane-Delivery 去重")
        self.assertEqual(self.receiver.dedupe.count(), 1)

    def test_different_event_ids_wake_each_time(self):
        for i in range(3):
            raw, headers = _signed(_event(f"evt-{i}"))
            self.assertEqual(_post(self.base, raw, headers), 200)
        self.assertEqual(len(self.wakes), 3)

    def test_plane_v1_payload_without_event_id_is_accepted(self):
        """Plane v1.5.1 真实 payload 无 event_id；用 payload hash 去重，不得 400。"""
        p1 = {
            "event": "issue", "action": "update", "webhook_id": "w-1",
            "workspace_id": "ws-1", "workspace_slug": "demo",
            "data": {"id": "issue-1", "name": "中文对象"},
            "activity": {"field": "state", "new_value": "Ready for AI"},
        }
        raw, headers = _signed(p1)
        self.assertEqual(_post(self.base, raw, headers), 200)
        self.assertEqual(len(self.wakes), 1)
        # 重试：payload 完全一致，delivery 变化 → 只唤醒一次
        headers2 = dict(headers, **{"X-Plane-Delivery": "retry-2"})
        self.assertEqual(_post(self.base, raw, headers2), 200)
        self.assertEqual(len(self.wakes), 1)
        # 不同事件（字段变化）→ 新唤醒
        p2 = dict(p1, activity={"field": "state", "new_value": "Human Review"})
        raw2, headers3 = _signed(p2)
        self.assertEqual(_post(self.base, raw2, headers3), 200)
        self.assertEqual(len(self.wakes), 2)

    def test_empty_payload_still_rejected(self):
        raw, headers = _signed({})
        self.assertEqual(_post(self.base, raw, headers), 400)
        self.assertEqual(self.wakes, [])

    def test_start_without_secret_refuses(self):
        with mock.patch.dict(os.environ, {"TEST_WEBHOOK_SECRET": ""}):
            r = WebhookReceiver(
                _cfg(), lambda: None, Path(self._tmp.name) / "no-secret.db"
            )
            try:
                with self.assertRaises(RuntimeError):
                    r.start()
            finally:
                r.dedupe.close()

    def test_sse_auth_rejects_bad_token_and_origin(self):
        url = f"{self.base}/events"
        with self.assertRaises(HTTPError) as ctx:
            urlopen(Request(url, headers={"X-SSE-Token": "wrong", "Origin": ORIGIN}), timeout=5)
        self.assertEqual(ctx.exception.code, 403)

        with self.assertRaises(HTTPError) as ctx:
            urlopen(Request(url, headers={"X-SSE-Token": SSE_TOKEN, "Origin": "http://evil.example"}), timeout=5)
        self.assertEqual(ctx.exception.code, 403)

    def test_sse_rejects_token_in_query(self):
        """token 只能走 header，URL query 传 token 一律拒绝。"""
        url = f"{self.base}/events?token={SSE_TOKEN}"
        with self.assertRaises(HTTPError) as ctx:
            urlopen(Request(url, headers={"Origin": ORIGIN}), timeout=5)
        self.assertEqual(ctx.exception.code, 403)

    def test_sse_options_preflight(self):
        """自定义 header 触发的 CORS 预检：合法 Origin 放行、非法 Origin 拒绝。"""
        url = f"{self.base}/events"
        req = Request(url, method="OPTIONS", headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-sse-token",
        })
        with urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 204)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), ORIGIN)
            self.assertEqual(resp.headers.get("Access-Control-Allow-Headers"), "X-SSE-Token")
        bad = Request(url, method="OPTIONS", headers={"Origin": "http://evil.example"})
        with self.assertRaises(HTTPError) as ctx:
            urlopen(bad, timeout=5)
        self.assertEqual(ctx.exception.code, 403)

    def test_sse_broadcast_delivers_signal(self):
        url = f"{self.base}/events"
        headers = {"X-SSE-Token": SSE_TOKEN, "Origin": ORIGIN}
        with urlopen(Request(url, headers=headers), timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.readline().strip(), b": connected")
            raw, headers = _signed(_event("evt-sse"))
            self.assertEqual(_post(self.base, raw, headers), 200)
            # 广播行在 keepalive 之前到达；最多读 3 行避免卡在 : keepalive
            lines = [resp.readline().strip() for _ in range(3)]
            self.assertIn(b"data: changed", lines)
        self.assertEqual(len(self.wakes), 1)

    def test_sse_broadcast_carries_structured_json(self):
        """主路径 SSE 带 actor/entity/project；wakeup 不受影响。"""
        url = f"{self.base}/events"
        headers = {"X-SSE-Token": SSE_TOKEN, "Origin": ORIGIN}
        payload = {
            "event": "issue", "action": "updated",
            "activity": {"actor": {"id": "agent-1", "first_name": "AI"}},
            "data": {"id": "issue-1", "project": "proj-1", "updated_by": "agent-1"},
        }
        with urlopen(Request(url, headers=headers), timeout=10) as resp:
            self.assertEqual(resp.readline().strip(), b": connected")
            raw, hdrs = _signed(payload)
            self.assertEqual(_post(self.base, raw, hdrs), 200)
            lines = [resp.readline().strip() for _ in range(4)]
        structured = [ln for ln in lines if ln.startswith(b"data: {")]
        self.assertTrue(structured, f"no structured line in {lines}")
        sig = json.loads(structured[0][len(b"data: "):])
        self.assertEqual(sig["actor"], "agent-1")
        self.assertEqual(sig["entity"], "issue-1")
        self.assertEqual(sig["project"], "proj-1")
        self.assertIn(b"data: changed", lines)
        self.assertEqual(len(self.wakes), 1)  # 所有事件仍唤醒 agent

    def test_sse_json_missing_actor_is_null(self):
        """拿不到 actor 时广播 null，前端据此保守跳过刷新。"""
        url = f"{self.base}/events"
        headers = {"X-SSE-Token": SSE_TOKEN, "Origin": ORIGIN}
        with urlopen(Request(url, headers=headers), timeout=10) as resp:
            self.assertEqual(resp.readline().strip(), b": connected")
            raw, hdrs = _signed({"event": "issue", "action": "updated", "data": {"id": "i"}})
            self.assertEqual(_post(self.base, raw, hdrs), 200)
            lines = [resp.readline().strip() for _ in range(4)]
        structured = [ln for ln in lines if ln.startswith(b"data: {")]
        self.assertTrue(structured, f"no structured line in {lines}")
        sig = json.loads(structured[0][len(b"data: "):])
        self.assertIsNone(sig["actor"])
        self.assertEqual(len(self.wakes), 1)


class WatchLoopTests(unittest.TestCase):
    class _FakeLock:
        def __init__(self, available=True):
            self.available = available
            self.acquires = 0

        def acquire(self):
            self.acquires += 1
            return self.available

        def release(self):
            pass

    def test_lock_busy_keeps_token_and_no_busy_spin(self):
        sem = threading.BoundedSemaphore(1)
        sem.acquire(blocking=False)  # 消费初始令牌（启动即跑一轮）
        sem.release()                # 模拟 webhook 唤醒
        lock = self._FakeLock(available=False)
        calls = []

        def runner(cfg):
            calls.append(1)
            raise SystemExit("stop loop")

        with mock.patch("plane_agent.cli.time.sleep", side_effect=SystemExit("backoff")):
            with self.assertRaises(SystemExit) as ctx:
                run_watch({}, 15, wakeup_sem=sem, lock=lock, runner=runner)
        self.assertEqual(str(ctx.exception), "backoff")
        self.assertEqual(calls, [], "拿不到锁不应执行 run_once")
        self.assertEqual(lock.acquires, 1)
        self.assertTrue(sem.acquire(blocking=False), "令牌必须原样归还，不丢唤醒")
        self.assertFalse(sem.acquire(blocking=False), "归还后不应凭空多出令牌")

    def test_token_consumed_then_poll_timeout(self):
        sem = threading.BoundedSemaphore(1)
        sem.acquire(blocking=False)  # 消费初始令牌
        sem.release()                # 模拟 webhook 唤醒
        lock = self._FakeLock(available=True)
        calls = []

        def runner(cfg):
            calls.append(1)
            if len(calls) == 1:
                return 0
            raise SystemExit("stop loop")

        # 第二轮 acquire(timeout=interval) 超时后进入 runner → 抛 SystemExit 结束
        with self.assertRaises(SystemExit) as ctx:
            run_watch({}, 0, wakeup_sem=sem, lock=lock, runner=runner)
        self.assertEqual(str(ctx.exception), "stop loop")
        self.assertEqual(len(calls), 2, "首轮令牌 + 二轮轮询超时都应执行")
        self.assertFalse(sem.acquire(blocking=False), "令牌消费后归零")

    def test_release_token_merges(self):
        sem = threading.BoundedSemaphore(1)
        _release_token(sem)  # 满额时不抛异常
        self.assertTrue(sem.acquire(blocking=False))


if __name__ == "__main__":
    unittest.main()
