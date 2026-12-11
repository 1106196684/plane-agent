"""sqlite 状态库：记录每条工单的处理状态、执行历史与 token 用量。

替代原来的 agent_state.json —— 能查「agent 干过什么、每单花了多少 token」，
是排障与 ROI 评估的基础。零第三方依赖（标准库 sqlite3）。
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS issues (
    issue_id    TEXT PRIMARY KEY,
    project_id  TEXT,
    seq         TEXT,
    done        INTEGER NOT NULL DEFAULT 0,
    skipped     TEXT,
    failed      INTEGER NOT NULL DEFAULT 0,
    seen_updated_at TEXT,
    updated_at  TEXT,
    state_mismatch_count INTEGER NOT NULL DEFAULT 0,
    needs_human INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id    TEXT,
    model       TEXT,
    prompt      TEXT,
    status      TEXT,
    output_len  INTEGER,
    elapsed_ms  INTEGER,
    created_at  TEXT
);
CREATE TABLE IF NOT EXISTS replies (
    issue_id    TEXT PRIMARY KEY,
    last        TEXT,
    at          TEXT,
    -- SRC-2：上次交付本轮 web_search 实际返回的 URL（JSON 数组），重启后仍可读
    source_urls TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id        TEXT NOT NULL,
    op              TEXT NOT NULL,
    payload         TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'pending',
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    created_at      TEXT,
    sent_at         TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER,
    issue_id    TEXT,
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL DEFAULT '{}',
    model       TEXT,
    prompt_ver  TEXT,
    created_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);
CREATE TABLE IF NOT EXISTS memory (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id    TEXT NOT NULL,
    overview    TEXT NOT NULL DEFAULT '',
    steps       TEXT NOT NULL DEFAULT '',
    todos       TEXT NOT NULL DEFAULT '',
    created_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_memory_issue ON memory(issue_id);
CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
-- L2 DoD：DoD 的唯一可编辑事实源是工单评论；本表只存快照 + 幂等水位，
-- 进程重启后仍能从评论恢复，不依赖内存缓存。items/gaps/missing 存 JSON。
CREATE TABLE IF NOT EXISTS dod (
    issue_id          TEXT PRIMARY KEY,
    comment_id        TEXT NOT NULL DEFAULT '',
    items             TEXT NOT NULL DEFAULT '[]',
    gaps              TEXT NOT NULL DEFAULT '[]',
    status            TEXT NOT NULL DEFAULT '',
    source            TEXT NOT NULL DEFAULT '',
    source_updated_at TEXT,
    verify_sig        TEXT,
    last_result       TEXT,
    last_missing      TEXT NOT NULL DEFAULT '[]',
    clarify_count     INTEGER NOT NULL DEFAULT 0,
    reject_count      INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT,
    updated_at        TEXT
);
"""


class StateStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        # ADV-1 四件套：WAL 让读写并发；busy_timeout 让抢锁排队而非立刻报错；
        # foreign_keys 开启约束；写事务统一走 BEGIN IMMEDIATE（见 _write_tx）。
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        # 向后兼容：老库没有 triaged 列就补上（REQ-2 分诊幂等标记）
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(issues)").fetchall()}
        if "triaged" not in cols:
            self._conn.execute("ALTER TABLE issues ADD COLUMN triaged INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()
        # OPT-3 语义级熔断：老库补状态不符计数 + needs_human 标记列
        # RT-3：fail_count 记录同工单连续自动重试次数，达上限转 needs_human。
        for col, ddl in (
            ("state_mismatch_count", "ALTER TABLE issues ADD COLUMN state_mismatch_count INTEGER NOT NULL DEFAULT 0"),
            ("needs_human", "ALTER TABLE issues ADD COLUMN needs_human INTEGER NOT NULL DEFAULT 0"),
            ("fail_count", "ALTER TABLE issues ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in cols:
                self._conn.execute(ddl)
                self._conn.commit()
        # 向后兼容：老库没有 error_kind 列就补上（ADV-2 失败分类统计）
        run_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "error_kind" not in run_cols:
            self._conn.execute("ALTER TABLE runs ADD COLUMN error_kind TEXT")
            self._conn.commit()
        # SRC-2：老库 replies 表补来源链接列（只存 URL，不存正文）
        reply_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(replies)").fetchall()}
        if "source_urls" not in reply_cols:
            self._conn.execute(
                "ALTER TABLE replies ADD COLUMN source_urls TEXT NOT NULL DEFAULT '[]'"
            )
            self._conn.commit()

    @contextlib.contextmanager
    def _write_tx(self):
        """显式写事务：BEGIN IMMEDIATE 起，成功 COMMIT，异常 ROLLBACK。

        单进程单连接下锁竞争为零；这几步是给将来可能的并发留正确基线。
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except Exception:
                self._conn.rollback()
                raise
            else:
                self._conn.commit()

    def pragma(self, name: str):
        """只读回读 PRAGMA，供自检/测试用。"""
        return self._conn.execute(f"PRAGMA {name}").fetchone()[0]

    # ---- outbox（ADV-1）----

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def enqueue(
        self, issue_id: str, op: str, payload: dict, idempotency_key: str
    ) -> bool:
        """把一条对外写操作写入 outbox，与业务状态同一事务提交。

        返回 True=新入队，False=同 key 已存在（INSERT OR IGNORE 兜底重复）。
        """
        with self._write_tx():
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO outbox "
                "(issue_id, op, payload, idempotency_key, status, attempts, created_at) "
                "VALUES (?, ?, ?, ?, 'pending', 0, ?)",
                (
                    issue_id,
                    op,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    idempotency_key,
                    self._utc_now(),
                ),
            )
            return cur.rowcount == 1

    def enqueue_many_keys(
        self, ops: list[tuple[str, str, dict, str]]
    ) -> tuple[int, set[str]]:
        """同一事务内批量入队，返回 (实际入队条数, 实际入队的幂等键集合)。

        每条为 (issue_id, op, payload, idempotency_key)。
        G21R-1：完成路径的 ops 可能同时含 add_comment 与 patch_issue，只看总数
        无法定位是哪条被 INSERT OR IGNORE 吞掉，故额外返回入队成功的 key 集合。
        """
        added = 0
        keys: set[str] = set()
        with self._write_tx():
            for issue_id, op, payload, key in ops:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO outbox "
                    "(issue_id, op, payload, idempotency_key, status, attempts, created_at) "
                    "VALUES (?, ?, ?, ?, 'pending', 0, ?)",
                    (
                        issue_id,
                        op,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        key,
                        self._utc_now(),
                    ),
                )
                if cur.rowcount == 1:
                    added += 1
                    keys.add(key)
        return added, keys

    def enqueue_many(self, ops: list[tuple[str, str, dict, str]]) -> int:
        """同一事务内批量入队，返回实际新入队条数（兼容既有调用方）。"""
        added, _ = self.enqueue_many_keys(ops)
        return added

    def pending_ops(self, limit: int = 50) -> list[dict]:
        rows = self._conn.execute(
            "SELECT id, issue_id, op, payload, idempotency_key, attempts, created_at "
            "FROM outbox WHERE status='pending' ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "id": r[0], "issue_id": r[1], "op": r[2], "payload": json.loads(r[3]),
                "idempotency_key": r[4], "attempts": r[5], "created_at": r[6],
            }
            for r in rows
        ]

    def op_status_by_key(self, key: str) -> str | None:
        """按幂等键查 outbox 真实状态；无该行返回 None。

        B3：_write_state/_deliver 不得把「入队成功」当「已发出」——
        flush 失败可能让 op 停在 pending 或变 dead。调用方据此判定交付是否落地。
        """
        row = self._conn.execute(
            "SELECT status FROM outbox WHERE idempotency_key=?", (key,)
        ).fetchone()
        return row[0] if row else None

    def mark_sent(self, op_id: int) -> None:
        with self._write_tx():
            self._conn.execute(
                "UPDATE outbox SET status='sent', sent_at=? WHERE id=?",
                (self._utc_now(), op_id),
            )

    def mark_failed(self, op_id: int, err: str) -> bool:
        """失败一次 attempts+1；超过上限标 dead 不再重试。返回是否本次刚变 dead。"""
        with self._write_tx():
            row = self._conn.execute(
                "SELECT status, attempts FROM outbox WHERE id=?", (op_id,)
            ).fetchone()
            if not row or row[0] == "dead":
                return False
            self._conn.execute(
                "UPDATE outbox SET attempts=attempts+1, last_error=? WHERE id=?",
                (err[:500], op_id),
            )
            new_attempts = row[1] + 1
            if new_attempts >= 2:
                self._conn.execute(
                    "UPDATE outbox SET status='dead' WHERE id=?", (op_id,)
                )
                return True
        return False

    def outbox_counts(self) -> dict:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) FROM outbox GROUP BY status"
        ).fetchall()
        return dict(rows)

    # ---- issues ----

    def get_issue(self, issue_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM issues WHERE issue_id = ?", (issue_id,)
        ).fetchone()
        if row is None:
            return None
        cols = [c[0] for c in self._conn.execute("SELECT * FROM issues LIMIT 0").description]
        return dict(zip(cols, row))

    def set_issue(self, **fields) -> None:
        with self._write_tx():
            keys = list(fields)
            vals = [fields[k] for k in keys]
            placeholders = ",".join("?" for _ in keys)
            updates = ",".join(f"{k}=excluded.{k}" for k in keys if k != "issue_id")
            sql = (
                f"INSERT INTO issues ({','.join(keys)}) VALUES ({placeholders}) "
                f"ON CONFLICT(issue_id) DO UPDATE SET {updates}"
            )
            self._conn.execute(sql, vals)

    def delete_issue(self, issue_id: str) -> None:
        with self._write_tx():
            self._conn.execute("DELETE FROM issues WHERE issue_id = ?", (issue_id,))

    # ---- 语义级熔断（OPT-3）----

    def record_state_mismatch(self, issue_id: str, threshold: int = 2) -> bool:
        """状态写入不符累计一次；达到阈值转 needs_human，返回是否刚转换。

        转换后不再自动重试——需要人工介入（改工单/查 Plane）。
        """
        with self._write_tx():
            before = self._conn.execute(
                "SELECT state_mismatch_count, needs_human FROM issues WHERE issue_id = ?",
                (issue_id,),
            ).fetchone()
            was_human = bool(before and before[1])
            if was_human:
                return False  # 已转人工，不重复累计
            self._conn.execute(
                "INSERT INTO issues (issue_id, state_mismatch_count) VALUES (?, 1) "
                "ON CONFLICT(issue_id) DO UPDATE SET "
                "state_mismatch_count = state_mismatch_count + 1",
                (issue_id,),
            )
            count = self._conn.execute(
                "SELECT state_mismatch_count FROM issues WHERE issue_id = ?", (issue_id,)
            ).fetchone()[0]
            if count >= threshold:
                self._conn.execute(
                    "UPDATE issues SET needs_human=1 WHERE issue_id = ?", (issue_id,)
                )
                return True  # 刚跨阈值
            return False

    def is_needs_human(self, issue_id: str) -> bool:
        row = self._conn.execute(
            "SELECT needs_human FROM issues WHERE issue_id = ?", (issue_id,)
        ).fetchone()
        return bool(row and row[0])

    def clear_needs_human(self, issue_id: str) -> None:
        """人工处理后清除标记，允许重新自动执行（SM-4：同时清零两个熔断来源的计数）。"""
        with self._write_tx():
            self._conn.execute(
                "UPDATE issues SET needs_human=0, state_mismatch_count=0, fail_count=0 "
                "WHERE issue_id = ?",
                (issue_id,),
            )

    def set_needs_human_baseline(self, issue_id: str, updated_at: str) -> None:
        """SM-4：语义熔断转人工时补记水位线，供人工改动后判断介入。

        语义级熔断（record_state_mismatch）不知道 Plane 的 updated_at，
        由 worker 首次遇到 needs_human 且无水位线时回填当前值。
        """
        with self._write_tx():
            self._conn.execute(
                "UPDATE issues SET seen_updated_at = ? "
                "WHERE issue_id = ? AND (seen_updated_at IS NULL OR seen_updated_at = '')",
                (updated_at, issue_id),
            )

    # ---- runs ----

    def log_run(
        self, issue_id: str, model: str, prompt: str, status: str,
        output_len: int, elapsed_ms: int, error_kind: str = "",
    ) -> int:
        """写入一条 run 记录，返回 run_id（供 events 关联）。"""
        with self._write_tx():
            cur = self._conn.execute(
                "INSERT INTO runs (issue_id, model, prompt, status, output_len, elapsed_ms, error_kind, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
                (issue_id, model, prompt, status, output_len, elapsed_ms, error_kind or None),
            )
            return int(cur.lastrowid or 0)

    # ---- events（OPT-4）----

    @staticmethod
    def _safe_payload(payload: dict) -> str:
        """事件 payload 脱敏：剔除 token/key/secret，值一律转短字符串。"""
        blocked = ("token", "key", "secret", "password", "authorization")
        clean = {}
        for k, v in (payload or {}).items():
            if any(b in str(k).casefold() for b in blocked):
                clean[k] = "<hidden>"
            else:
                s = str(v)
                clean[k] = s[:200]
        return json.dumps(clean, ensure_ascii=False)

    def log_event(
        self, kind: str, *, issue_id: str = "", run_id: int | None = None,
        payload: dict | None = None, model: str = "", prompt_ver: str = "",
    ) -> None:
        """记录一条可观测事件；写失败只告警不抛出（观测不能阻断主流程）。"""
        try:
            with self._write_tx():
                self._conn.execute(
                    "INSERT INTO events (run_id, issue_id, kind, payload, model, prompt_ver, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, datetime('now'))",
                    (run_id, issue_id, kind, self._safe_payload(payload or {}),
                     model or None, prompt_ver or None),
                )
        except Exception as exc:  # noqa: BLE001
            import logging

            logging.getLogger("plane-agent").warning("事件写入失败: %s", exc)

    def events(self, run_id: int | None = None, limit: int = 100) -> list[dict]:
        """按时序返回事件；run_id 为空则返回最近 limit 条。"""
        if run_id is not None:
            cur = self._conn.execute(
                "SELECT * FROM events WHERE run_id=? ORDER BY id ASC", (run_id,)
            )
        else:
            cur = self._conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            )
            rows = [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()]
            return list(reversed(rows))  # 最近 N 条也按时间正序展示
        return [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()]

    def events_by_kinds(self, kinds: tuple[str, ...], limit: int = 100) -> list[dict]:
        """按事件类型取最近记录（这些事件通常无 run_id，不归某次执行）。"""
        if not kinds:
            return []
        marks = ",".join("?" for _ in kinds)
        cur = self._conn.execute(
            f"SELECT * FROM events WHERE kind IN ({marks}) ORDER BY id DESC LIMIT ?",
            (*kinds, limit),
        )
        rows = [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()]
        return list(reversed(rows))

    # ---- memory（OPT-5）----

    def save_memory(
        self, issue_id: str, overview: str, steps: str, todos: str, window: int = 5
    ) -> None:
        """写入一条三段式摘要；同工单超过 window 条时淘汰最旧的。写入失败不阻断。"""
        try:
            with self._write_tx():
                self._conn.execute(
                    "INSERT INTO memory (issue_id, overview, steps, todos, created_at) "
                    "VALUES (?, ?, ?, ?, datetime('now'))",
                    (issue_id, str(overview)[:4000], str(steps)[:4000], str(todos)[:2000]),
                )
                rows = self._conn.execute(
                    "SELECT id FROM memory WHERE issue_id=? ORDER BY id DESC "
                    "LIMIT -1 OFFSET ?",
                    (issue_id, max(1, window)),
                ).fetchall()
                if rows:
                    self._conn.executemany(
                        "DELETE FROM memory WHERE id=?", [(r[0],) for r in rows]
                    )
        except Exception as exc:  # noqa: BLE001
            import logging

            logging.getLogger("plane-agent").warning("记忆写入失败: %s", exc)

    def latest_memory(self, issue_id: str) -> dict | None:
        """读回该工单最新一条摘要；字段缺失时给默认值。"""
        row = self._conn.execute(
            "SELECT overview, steps, todos FROM memory WHERE issue_id=? "
            "ORDER BY id DESC LIMIT 1", (issue_id,)
        ).fetchone()
        if not row:
            return None
        return {
            "overview": row[0] or "",
            "steps": row[1] or "",
            "todos": row[2] or "",
        }

    def recent_runs(self, limit: int = 20) -> list[dict]:
        cur = self._conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    # ---- meta（MEM-5）：闸门跨轮状态 + LLM 活动时间 ----

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def meta_set(self, key: str, value: str) -> None:
        with self._write_tx():
            self._conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, str(value)[:2000]),
            )

    def mark_llm_activity(self) -> None:
        """打点最后一次 LLM 调用时间（秒级 epoch），供空闲卸载判定。"""
        self.meta_set("last_llm_activity_at", f"{time.time():.3f}")

    def last_llm_activity_at(self) -> float | None:
        raw = self.meta_get("last_llm_activity_at")
        if not raw:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    # ---- replies ----

    @staticmethod
    def _decode_source_urls(raw: str | None) -> list[str]:
        try:
            value = json.loads(raw or "[]")
            return [str(x) for x in value] if isinstance(value, list) else []
        except (TypeError, ValueError):
            return []

    def get_reply(self, issue_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT last, at, source_urls FROM replies WHERE issue_id = ?", (issue_id,)
        ).fetchone()
        if not row:
            return None
        return {
            "last": row[0],
            "at": row[1],
            "source_urls": self._decode_source_urls(row[2]),
        }

    def set_reply(
        self, issue_id: str, last: str, at: str, source_urls: list[str] | None = None
    ) -> None:
        """更新评论水位线；source_urls=None 时保留已有来源，避免水位线刷新把链接冲掉。"""
        with self._write_tx():
            if source_urls is None:
                self._conn.execute(
                    "INSERT INTO replies (issue_id, last, at, source_urls) VALUES (?, ?, ?, '[]') "
                    "ON CONFLICT(issue_id) DO UPDATE SET last=excluded.last, at=excluded.at",
                    (issue_id, last, at),
                )
            else:
                self._conn.execute(
                    "INSERT INTO replies (issue_id, last, at, source_urls) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(issue_id) DO UPDATE SET last=excluded.last, at=excluded.at, "
                    "source_urls=excluded.source_urls",
                    (issue_id, last, at, json.dumps(source_urls, ensure_ascii=False)),
                )

    def set_reply_sources(self, issue_id: str, urls: list[str] | None) -> None:
        """SRC-2/SRC-3：落盘本轮交付/回复用到的来源链接，worker 重启后仍可读。"""
        with self._write_tx():
            self._conn.execute(
                "INSERT INTO replies (issue_id, source_urls) VALUES (?, ?) "
                "ON CONFLICT(issue_id) DO UPDATE SET source_urls=excluded.source_urls",
                (issue_id, json.dumps(urls or [], ensure_ascii=False)),
            )

    # ---- dod（L2：DoD 快照 + 核验幂等水位）----

    @staticmethod
    def _decode_json_list(raw: str | None) -> list:
        try:
            value = json.loads(raw or "[]")
            return value if isinstance(value, list) else []
        except (TypeError, ValueError):
            return []

    def get_dod(self, issue_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT issue_id, comment_id, items, gaps, status, source, "
            "source_updated_at, verify_sig, last_result, last_missing, "
            "clarify_count, reject_count, created_at, updated_at "
            "FROM dod WHERE issue_id = ?",
            (issue_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "issue_id": row[0],
            "comment_id": row[1],
            "items": self._decode_json_list(row[2]),
            "gaps": self._decode_json_list(row[3]),
            "status": row[4],
            "source": row[5],
            "source_updated_at": row[6],
            "verify_sig": row[7],
            "last_result": row[8],
            "last_missing": self._decode_json_list(row[9]),
            "clarify_count": row[10] or 0,
            "reject_count": row[11] or 0,
            "created_at": row[12],
            "updated_at": row[13],
        }

    def save_dod(
        self,
        issue_id: str,
        *,
        comment_id: str = "",
        items: list[dict] | None = None,
        gaps: list[str] | None = None,
        status: str = "",
        source: str = "",
        source_updated_at: str = "",
    ) -> None:
        """写入/更新 DoD 快照；不清空既有核验水位（核验由 set_dod_verify 单独写）。"""
        now = self._utc_now()
        with self._write_tx():
            self._conn.execute(
                "INSERT INTO dod (issue_id, comment_id, items, gaps, status, source, "
                "source_updated_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(issue_id) DO UPDATE SET "
                "comment_id=excluded.comment_id, items=excluded.items, gaps=excluded.gaps, "
                "status=excluded.status, source=excluded.source, "
                "source_updated_at=excluded.source_updated_at, updated_at=excluded.updated_at",
                (
                    issue_id, comment_id,
                    json.dumps(items or [], ensure_ascii=False),
                    json.dumps(gaps or [], ensure_ascii=False),
                    status, source, source_updated_at, now, now,
                ),
            )

    def set_dod_verify(
        self, issue_id: str, *, sig: str, result: str, missing: list[int] | None = None
    ) -> None:
        with self._write_tx():
            self._conn.execute(
                "UPDATE dod SET verify_sig=?, last_result=?, last_missing=?, updated_at=? "
                "WHERE issue_id=?",
                (sig, result, json.dumps(missing or [], ensure_ascii=False),
                 self._utc_now(), issue_id),
            )

    def bump_dod_counter(self, issue_id: str, field: str) -> int:
        """原子递增 clarify_count / reject_count，返回新值（供状态写入幂等键去重）。"""
        if field not in {"clarify_count", "reject_count"}:
            raise ValueError(f"未知 dod 计数: {field}")
        with self._write_tx():
            self._conn.execute(
                f"UPDATE dod SET {field}={field}+1, updated_at=? WHERE issue_id=?",
                (self._utc_now(), issue_id),
            )
            row = self._conn.execute(
                f"SELECT {field} FROM dod WHERE issue_id=?", (issue_id,)
            ).fetchone()
            return int((row or [0])[0] or 0)

    def close(self) -> None:
        self._conn.close()
