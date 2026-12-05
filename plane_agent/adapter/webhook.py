"""Plane webhook 接收器：一个事件源、一个接收器、两个消费者。

设计约束（WH-1 ~ WH-4）：
- 标准库 ThreadingHTTPServer，零第三方依赖；
- /webhook 只做验签 + event_id 去重 + 发令牌，立即 200，绝不在 HTTP 线程跑 LLM；
- 去重连接与 StateStore 完全隔离（独立文件 + 独立连接 + 自有锁 + WAL + TTL）；
- /events 是 SSE 长连接，token + Origin 双重校验，广播结构化 JSON（actor/entity/project）
  + 兼容行 changed；只透传判定字段，不带工单正文；过滤全在前端脚本；
- /healthz 无保护，供存活探测。

签名口径：X-Plane-Signature = raw body 的 HMAC-SHA256 裸 hex（无前缀、无时间戳）。
去重口径：优先用 body 里的 event_id（v2）；Plane v1.5.1 的 payload 无此字段，
退化为对 payload 规范化 JSON 取 SHA256——同一事件重试 payload 完全一致，跨事件不同。
X-Plane-Delivery 每次投递（含 celery 重试）都变，不做去重键。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import queue
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

log = logging.getLogger("plane-agent.webhook")

SIGNATURE_HEADER = "X-Plane-Signature"
WEBHOOK_SECRET_ENV = "PLANE_WEBHOOK_SECRET"
SSE_TOKEN_HEADER = "X-SSE-Token"
MAX_BODY_BYTES = 1024 * 1024
SSE_KEEPALIVE_SECONDS = 15
TTL_DAYS = 7


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _origin_of(url: str) -> str:
    """从 base_url 取出 scheme://netloc 作为页面源。"""
    p = urlparse(url or "")
    if p.scheme and p.netloc:
        return f"{p.scheme}://{p.netloc}"
    return ""


def _id_of(value: object) -> str | None:
    """从裸 UUID 或 {'id': ...} 对象里取 ID；取不到返回 None。"""
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        inner = value.get("id")
        if isinstance(inner, str) and inner.strip():
            return inner.strip()
    return None


def extract_actor(payload: dict) -> str | None:
    """从 webhook payload 提取「谁改的」，一处收口。

    Plane v1.5.1 真实 payload 实测（2026-12-05，取 webhook_logs.request_body）：
    - 顶层 activity.actor = {'id': ..., 'first_name': ...} —— 所有事件都有，最可靠；
    - data.updated_by = 裸 UUID（评论 created 事件里可能为 None）；
    - data.created_by = 裸 UUID（创建类事件的发起者）。
    方案原文写的 data.updated_by_id / data.comment.actor_id 在这版里不存在，
    但保留为兼容分支，供将来 Plane 升级后使用。

    取不到返回 None——前端据此保守跳过刷新，绝不「拿不到就刷」。
    """
    if not isinstance(payload, dict):
        return None
    activity = payload.get("activity")
    if isinstance(activity, dict):
        found = _id_of(activity.get("actor"))
        if found:
            return found
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("updated_by", "created_by", "updated_by_id", "created_by_id", "actor_id"):
            found = _id_of(data.get(key))
            if found:
                return found
        comment = data.get("comment")
        if isinstance(comment, dict):
            for key in ("actor_id", "actor", "updated_by", "created_by"):
                found = _id_of(comment.get(key))
                if found:
                    return found
    return None


def extract_signal_fields(payload: dict) -> dict:
    """从 payload 提取 SSE 结构化字段：actor / entity / project / action。

    与 extract_actor 一样单点收口；entity 取工单 ID，project 取项目 UUID。
    取不到的字段返回 None，前端按「无法判断 → 保守跳过」处理。
    """
    out = {"actor": None, "event": None, "action": None, "entity": None, "project": None}
    if not isinstance(payload, dict):
        return out
    out["event"] = str(payload.get("event") or "") or None
    out["action"] = str(payload.get("action") or "") or None
    out["actor"] = extract_actor(payload)
    data = payload.get("data")
    if isinstance(data, dict):
        out["entity"] = _id_of(data.get("id"))
        out["project"] = _id_of(data.get("project"))
    return out


def dedupe_key(payload: dict) -> str:
    """从 webhook payload 取稳定去重键。

    v2 事件带 event_id 时直接用；Plane v1.x 没有 event_id，退化为对 payload
    规范化 JSON（sort_keys + 保留中文）取 SHA256，重试时 payload 一致、
    不同事件 payload 不同。X-Plane-Delivery 每次都变，明确不用。
    """
    explicit = str(payload.get("event_id") or "").strip()
    if explicit:
        return explicit
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class EventDedupe:
    """去重键（event_id 或 payload hash）+ 7 天 TTL 清理。

    与 StateStore 完全隔离：自己的数据库文件、自己的连接、自己的锁。
    清理与判重在同一把锁内完成，避免并发下清理与插入互相踩锁。
    """

    def __init__(self, db_path: str | Path, *, ttl_days: int = TTL_DAYS) -> None:
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS webhook_events ("
            "event_id TEXT PRIMARY KEY, created_at TEXT NOT NULL)"
        )
        self._conn.commit()
        self._lock = threading.Lock()
        self._ttl_days = int(ttl_days)

    def is_new(self, event_id: str) -> bool:
        """首次投递返回 True；重复投递返回 False。异常向上传播，由调用方决定 503。"""
        with self._lock:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=self._ttl_days)).isoformat()
            self._conn.execute("DELETE FROM webhook_events WHERE created_at < ?", (cutoff,))
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO webhook_events (event_id, created_at) VALUES (?, ?)",
                (event_id, _utc_now()),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def prune(self) -> int:
        """仅清理过期行，供测试与运维主动调用；返回删除行数。"""
        with self._lock:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=self._ttl_days)).isoformat()
            cur = self._conn.execute("DELETE FROM webhook_events WHERE created_at < ?", (cutoff,))
            self._conn.commit()
            return cur.rowcount

    def count(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM webhook_events").fetchone()[0]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class WebhookReceiver:
    """内嵌 HTTP 接收器；wakeup 回调由 cli.py 注入（内部为 BoundedSemaphore 令牌）。"""

    def __init__(
        self,
        cfg: dict,
        wakeup: Callable[[], None],
        db_path: str | Path,
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self.cfg = cfg
        self.wakeup = wakeup
        self.log = logger or log
        wh = cfg.get("webhook") or {}
        self.port = int(wh.get("port", 8765))
        # 0.0.0.0 覆盖 Docker 可达的全部宿主接口；生产建议精确绑宿主 LAN IP 缩小暴露面。
        self.bind = str(wh.get("bind", "0.0.0.0"))
        self._secret = os.environ.get(
            wh.get("secret_env", WEBHOOK_SECRET_ENV), ""
        )
        self._sse_token = os.environ.get(
            wh.get("sse_token_env", "PLANE_AGENT_SSE_TOKEN"), ""
        )
        derived = _origin_of((cfg.get("plane") or {}).get("base_url", ""))
        origins = {derived} | {str(o) for o in (wh.get("allowed_origins") or [])}
        self._allowed_origins = {o for o in origins if o}
        self._dedupe = EventDedupe(db_path)
        self._subscribers: set[queue.Queue] = set()
        self._subscribers_lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---- 校验与分发 ----

    def verify_signature(self, raw: bytes, signature: str) -> bool:
        if not self._secret or not signature:
            return False
        expected = hmac.new(self._secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature.strip())

    def sse_allowed(self, token: str, origin: str) -> bool:
        if not self._sse_token or not hmac.compare_digest(token, self._sse_token):
            return False
        if not origin or origin not in self._allowed_origins:
            return False
        return True

    def on_verified_event(self, *, event_id: str, event: str, payload: dict | None = None) -> None:
        """验签并判重成功后调用：发令牌 + 广播 SSE，均为非阻塞。

        两个消费者严格解耦：
        - wakeup：所有事件照旧唤醒 agent，绝不过滤（否则 agent 变瞎）；
        - SSE：广播结构化 JSON（actor/entity/project）+ 兼容行 changed。
          过滤逻辑全在前端脚本，接收器只负责如实透传字段。
        """
        try:
            self.wakeup()
        except Exception as exc:  # noqa: BLE001
            self.log.error("唤醒回调失败: %s", exc)
        signal = extract_signal_fields(payload or {})
        if not signal.get("event"):
            signal["event"] = event or None
        body = json.dumps(signal, ensure_ascii=False, separators=(",", ":"))
        with self._subscribers_lock:
            subscribers = list(self._subscribers)
        for sub in subscribers:
            try:
                sub.put_nowait(body)
            except queue.Full:
                pass  # 慢订阅者不阻塞 webhook 线程
        self.log.info(
            "webhook 事件 %s (%s) 已分发 actor=%s project=%s",
            event or "unknown", event_id[:16], signal.get("actor"), signal.get("project"),
        )

    # ---- 生命周期 ----

    def start(self) -> ThreadingHTTPServer:
        if not self._secret:
            raise RuntimeError(f"缺少 {WEBHOOK_SECRET_ENV} 环境变量，接收器拒绝启动")
        server = ThreadingHTTPServer((self.bind, self.port), self._handler())
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, name="plane-agent-webhook", daemon=True
        )
        self._thread.start()
        self.log.info("webhook 接收器监听 %s:%s", self.bind, self.port)
        return server

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            if self._thread is not None:
                self._thread.join(timeout=5)
            self._server = None
            self._thread = None
        with self._subscribers_lock:
            self._subscribers.clear()
        self._dedupe.close()

    @property
    def dedupe(self) -> EventDedupe:
        return self._dedupe

    def _handler(self):
        receiver = self

        class WebhookHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):  # noqa: A002 - BaseHTTPRequestHandler 签名
                receiver.log.debug("http %s - %s", self.address_string(), fmt % args)

            def _send_json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 签名
                path = urlparse(self.path).path
                if path == "/healthz":
                    self._send_json(200, {"ok": True})
                elif path == "/events":
                    self._sse()
                else:
                    self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 签名
                if urlparse(self.path).path != "/webhook":
                    self._send_json(404, {"error": "not found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    self._send_json(400, {"error": "bad content-length"})
                    return
                if length <= 0 or length > MAX_BODY_BYTES:
                    self._send_json(413, {"error": "body too large"})
                    return
                raw = self.rfile.read(length)
                signature = self.headers.get(SIGNATURE_HEADER, "")
                if not receiver.verify_signature(raw, signature):
                    receiver.log.warning("webhook 签名校验失败，已拒绝")
                    self._send_json(401, {"error": "invalid signature"})
                    return
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(400, {"error": "invalid json"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"error": "invalid payload"})
                    return
                if not (payload.get("event") or payload.get("event_id")):
                    self._send_json(400, {"error": "missing event"})
                    return
                key = dedupe_key(payload)
                try:
                    is_new = receiver.dedupe.is_new(key)
                except sqlite3.Error as exc:
                    receiver.log.error("webhook 去重失败: %s", exc)
                    self._send_json(503, {"error": "dedupe unavailable"})
                    return
                event = str(payload.get("event") or "")
                if is_new:
                    receiver.on_verified_event(event_id=key, event=event, payload=payload)
                else:
                    receiver.log.info("webhook 事件 %s 重复投递，忽略", key[:16])
                self._send_json(200, {"ok": True})

            def do_OPTIONS(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 签名
                # 浏览器带自定义 header 跨域会先发预检；只对 /events 放行，
                # 且仍需 Origin 在白名单内，避免给任意站点开 CORS 口子。
                if urlparse(self.path).path != "/events":
                    self._send_json(404, {"error": "not found"})
                    return
                origin = self.headers.get("Origin", "")
                if not origin or origin not in receiver._allowed_origins:
                    self._send_json(403, {"error": "forbidden"})
                    return
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", SSE_TOKEN_HEADER)
                self.send_header("Access-Control-Max-Age", "86400")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _sse(self) -> None:
                # token 必须走请求头，不再读 URL query——避免 SSE URL 出现在
                # 浏览器历史、代理日志和脚本配置里造成泄露。
                token = self.headers.get(SSE_TOKEN_HEADER, "")
                origin = self.headers.get("Origin", "")
                if not receiver.sse_allowed(token, origin):
                    receiver.log.warning("SSE 订阅被拒绝：token 或 Origin 不匹配")
                    self._send_json(403, {"error": "forbidden"})
                    return
                sub: queue.Queue = queue.Queue(maxsize=1)
                with receiver._subscribers_lock:
                    receiver._subscribers.add(sub)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            body = sub.get(timeout=SSE_KEEPALIVE_SECONDS)
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                        else:
                            # 单帧双行：主路径结构化 JSON（actor/event/action/entity/project）
                            # 供前端执行三闸；changed 兼容行让老脚本仍按原逻辑刷新。
                            self.wfile.write(
                                ("data: " + str(body) + "\ndata: changed\n\n").encode("utf-8")
                            )
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    with receiver._subscribers_lock:
                        receiver._subscribers.discard(sub)

        return WebhookHandler
