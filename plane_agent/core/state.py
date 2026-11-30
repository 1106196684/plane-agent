"""sqlite 状态库：记录每条工单的处理状态、执行历史与 token 用量。

替代原来的 agent_state.json —— 能查「agent 干过什么、每单花了多少 token」，
是排障与 ROI 评估的基础。零第三方依赖（标准库 sqlite3）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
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
    updated_at  TEXT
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
    at          TEXT
);
"""


class StateStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        # 向后兼容：老库没有 triaged 列就补上（REQ-2 分诊幂等标记）
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(issues)").fetchall()}
        if "triaged" not in cols:
            self._conn.execute("ALTER TABLE issues ADD COLUMN triaged INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()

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
        with self._lock:
            keys = list(fields)
            vals = [fields[k] for k in keys]
            placeholders = ",".join("?" for _ in keys)
            updates = ",".join(f"{k}=excluded.{k}" for k in keys if k != "issue_id")
            sql = (
                f"INSERT INTO issues ({','.join(keys)}) VALUES ({placeholders}) "
                f"ON CONFLICT(issue_id) DO UPDATE SET {updates}"
            )
            self._conn.execute(sql, vals)
            self._conn.commit()

    def delete_issue(self, issue_id: str) -> None:
        self._conn.execute("DELETE FROM issues WHERE issue_id = ?", (issue_id,))
        self._conn.commit()

    # ---- runs ----

    def log_run(self, issue_id: str, model: str, prompt: str, status: str, output_len: int, elapsed_ms: int) -> None:
        self._conn.execute(
            "INSERT INTO runs (issue_id, model, prompt, status, output_len, elapsed_ms, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, datetime('now'))",
            (issue_id, model, prompt, status, output_len, elapsed_ms),
        )
        self._conn.commit()

    def recent_runs(self, limit: int = 20) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(zip(["id", "issue_id", "model", "prompt", "status", "output_len", "elapsed_ms", "created_at"], r)) for r in rows]

    # ---- replies ----

    def get_reply(self, issue_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT last, at FROM replies WHERE issue_id = ?", (issue_id,)
        ).fetchone()
        return {"last": row[0], "at": row[1]} if row else None

    def set_reply(self, issue_id: str, last: str, at: str) -> None:
        self._conn.execute(
            "INSERT INTO replies (issue_id, last, at) VALUES (?, ?, ?) "
            "ON CONFLICT(issue_id) DO UPDATE SET last=excluded.last, at=excluded.at",
            (issue_id, last, at),
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()
