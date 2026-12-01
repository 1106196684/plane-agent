"""OPT-4 回归测试：事件日志 + trace 命令。

跑法：python -m unittest tests/test_events.py -v
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.cli import trace  # noqa: E402
from plane_agent.core.state import StateStore  # noqa: E402


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


class TestEventStore(unittest.TestCase):
    def test_events_table_exists(self):
        store = new_store()
        names = {r[0] for r in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        self.assertIn("events", names)

    def test_log_event_roundtrip(self):
        store = new_store()
        run_id = store.log_run("i-1", "m", "default", "ok", 100, 500)
        store.log_event("prompt", issue_id="i-1", run_id=run_id,
                        payload={"template": "default"}, model="m", prompt_ver="abc12345")
        store.log_event("conclusion", issue_id="i-1", run_id=run_id,
                        payload={"status": "ok"})
        evs = store.events(run_id)
        self.assertEqual(len(evs), 2)
        self.assertEqual([e["kind"] for e in evs], ["prompt", "conclusion"])
        self.assertEqual(evs[0]["prompt_ver"], "abc12345")

    def test_payload_redacts_secrets(self):
        store = new_store()
        store.log_event("tool_call", payload={
            "api_token": "secret-value",
            "query": "normal-value",
            "x_api_key": "another-secret",
        })
        ev = store.events()[0]
        self.assertIn("<hidden>", ev["payload"])
        self.assertNotIn("secret-value", ev["payload"])
        self.assertNotIn("another-secret", ev["payload"])
        self.assertIn("normal-value", ev["payload"])

    def test_events_without_run_id_returns_recent(self):
        store = new_store()
        for i in range(3):
            store.log_event("tool_result", issue_id=f"i-{i}", payload={"n": i})
        evs = store.events()
        self.assertEqual(len(evs), 3)
        self.assertEqual([e["issue_id"] for e in evs], ["i-0", "i-1", "i-2"])

    def test_old_db_migrates_events_table(self):
        db = Path(tempfile.mkdtemp()) / "old.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE issues (issue_id TEXT PRIMARY KEY, project_id TEXT, "
                     "seq TEXT, done INTEGER DEFAULT 0, skipped TEXT, failed INTEGER DEFAULT 0, "
                     "seen_updated_at TEXT, updated_at TEXT)")
        conn.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, issue_id TEXT, "
                     "model TEXT, prompt TEXT, status TEXT, output_len INTEGER, "
                     "elapsed_ms INTEGER, created_at TEXT)")
        conn.execute("CREATE TABLE replies (issue_id TEXT PRIMARY KEY, last TEXT, at TEXT)")
        conn.commit(); conn.close()
        store = StateStore(db)
        store.log_event("verify", issue_id="i-1", payload={"ok": True})
        self.assertEqual(store.events()[0]["kind"], "verify")


class TestInstrumentation(unittest.TestCase):
    """四个最小埋点：prompt / conclusion / verify / 工具事件，端到端跑一遍。"""

    def test_worker_run_emits_prompt_and_conclusion_and_verify(self):
        from tests.eval_agent import (
            EvalPlane, FakeExecutor, PROJECT, STATES, make_worker, stop_patchers,
        )
        from plane_agent.core.state import StateStore

        store = new_store()
        issue = {
            "id": "issue-evt-1", "name": "泛化标题",
            "description": "请交付一段不少于二十字的说明。",
            "description_html": "<p>请交付一段不少于二十字的说明，用来验证事件埋点功能是否正常工作，内容需要完整通顺且有意义。</p>",
            "description_stripped": "请交付一段不少于二十字的说明，用来验证事件埋点功能是否正常工作，内容需要完整通顺且有意义。",
            "state": "st-ready", "assignees": ["bot-1"],
        }
        plane = EvalPlane(issue)
        ex = FakeExecutor("这是一段足够长的交付内容，用于验证事件埋点是否正常工作。")
        worker = make_worker(plane, store, ex)
        try:
            worker.handle_issue(PROJECT, issue, STATES)
            worker.flush_outbox()
        finally:
            stop_patchers(worker)
        kinds = [e["kind"] for e in store.events()]
        self.assertIn("prompt", kinds)
        self.assertIn("conclusion", kinds)
        # flush 的 patch_issue 回查产生 verify 事件
        self.assertIn("verify", kinds)


class TestTraceCommand(unittest.TestCase):
    def test_trace_no_run_id_lists_runs(self):
        import json
        d = Path(tempfile.mkdtemp())
        cfg = {"plane": {}}
        with mock.patch.dict("os.environ", {"PLANE_AGENT_DATA_DIR": str(d)}):
            store = StateStore(d / "agent.db")
            store.log_run("i-1", "m", "p", "ok", 10, 5)
            out = StringIO()
            with redirect_stdout(out):
                # cfg 直接传，_data_dir 用环境变量
                trace(cfg, None)
        self.assertIn("最近 run", out.getvalue())

    def test_trace_with_run_id_prints_events(self):
        d = Path(tempfile.mkdtemp())
        with mock.patch.dict("os.environ", {"PLANE_AGENT_DATA_DIR": str(d)}):
            store = StateStore(d / "agent.db")
            rid = store.log_run("i-1", "m", "p", "ok", 10, 5)
            store.log_event("tool_call", run_id=rid, issue_id="i-1", payload={"tool": "web_search"})
            out = StringIO()
            with redirect_stdout(out):
                trace({"plane": {}}, rid)
        text = out.getvalue()
        self.assertIn("tool_call", text)
        self.assertIn("web_search", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
