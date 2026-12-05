"""MEM-3/5/6：worker 资源闸门、空闲卸载、LLM 路径保障单测。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from plane_agent.adapter.plane import PlaneClient
from plane_agent.core.config import _default_cfg
from plane_agent.core.state import StateStore
from plane_agent.core.worker import Worker


class _FakePlane:
    def __init__(self):
        self.patched = []
        self.comments_added = []
        self._projects = []
        self._states = {}
        self._issues = {}

    def projects(self, ids=None):
        return self._projects

    def states(self, pid):
        return self._states.get(pid, [])

    def issues(self, pid):
        return self._issues.get(pid, [])

    def labels(self, pid):
        return []

    def add_comment(self, *a, **k):
        self.comments_added.append(a)
        return f"c{len(self.comments_added):08d}"

    def patch_issue(self, *a, **k):
        self.patched.append(a)

    def comments(self, *a, **k):
        return []

    def edit_comment(self, *a, **k):
        return None

    def delete_comment(self, *a, **k):
        return None

    def me(self):
        return {}


def make_worker(cfg=None, plane=None, store=None):
    cfg = cfg or _default_cfg()
    cfg.setdefault("plane", {})["agent_user_id"] = "bot-1"
    plane = plane or _FakePlane()
    store = store or StateStore(Path(tempfile.mkdtemp()) / "agent.db")
    worker = Worker(cfg, plane, store)
    worker.gateway = MagicMock()
    worker.gateway.ensure_model.return_value = True
    worker.gateway.model_ids.return_value = ["m1"]
    worker.gateway.local_endpoint.return_value = True
    worker.gateway.unload_agent_models.return_value = []
    return worker, plane, store


class TestWorkerGate(unittest.TestCase):
    def test_gate_disabled_returns_true(self):
        cfg = _default_cfg()
        cfg["agent"]["resource_gate"]["enabled"] = False
        worker, _, _ = make_worker(cfg)
        with patch("plane_agent.core.worker.resources.take_snapshot") as snap:
            self.assertTrue(worker._resource_gate_allows())
            snap.assert_not_called()

    def test_gate_denied_skips_all_work_but_flushes_outbox(self):
        cfg = _default_cfg()
        cfg["agent"]["resource_gate"]["enabled"] = True
        worker, plane, store = make_worker(cfg)
        deny = MagicMock(allowed=False, reason="vram_low")
        deny.snapshot = MagicMock(
            ram_free_mb=12345, ram_total_mb=32768,
            vram_free_mb=100, vram_total_mb=8192,
        )
        with patch.object(worker, "flush_outbox") as flush, \
             patch.object(worker, "_resource_gate_allows", return_value=False), \
             patch.object(worker, "handle_issue") as handle, \
             patch.object(worker, "reply_to_comments") as reply, \
             patch.object(worker, "run_triage") as triage, \
             patch.object(worker, "_maybe_idle_unload") as idle:
            self.assertEqual(worker.run_once(), 0)
            flush.assert_called_once()
            handle.assert_not_called()
            reply.assert_not_called()
            triage.assert_not_called()
            idle.assert_not_called()

    def test_gate_denied_writes_resource_defer_event(self):
        cfg = _default_cfg()
        worker, plane, store = make_worker(cfg)
        with patch("plane_agent.core.worker.resources.take_snapshot") as snap, \
             patch.object(worker.gateway, "unload_agent_models", return_value=["m1"]):
            snap.return_value = MagicMock(
                ram_free_mb=12345, ram_total_mb=32768,
                vram_free_mb=100, vram_total_mb=8192,
            )
            # 用真实判定：VRAM 100 < 2048 → vram_low
            allowed = worker._resource_gate_allows()
            self.assertFalse(allowed)
        events = store.events()
        defer = [e for e in events if e["kind"] == "resource_defer"]
        self.assertTrue(defer)
        payload = defer[-1]["payload"]
        self.assertIn("vram_low", payload)
        self.assertIn("12345", payload)
        unload = [e for e in events if e["kind"] == "model_unload"]
        self.assertTrue(unload)
        self.assertIn("busy", unload[-1]["payload"])

    def test_gate_allowed_clears_deferred(self):
        cfg = _default_cfg()
        cfg["agent"]["resource_gate"]["require_free_seconds"] = 0
        worker, _, store = make_worker(cfg)
        store.meta_set("resource_gate_state", '{"first_free_at": null, "deferred_at": 999.0}')
        with patch("plane_agent.core.worker.resources.take_snapshot") as snap:
            snap.return_value = MagicMock(
                ram_free_mb=12345, ram_total_mb=32768,
                vram_free_mb=6144, vram_total_mb=8192,
            )
            self.assertTrue(worker._resource_gate_allows())
        raw = store.meta_get("resource_gate_state")
        self.assertIn('"deferred_at": null', raw)


class TestIdleUnload(unittest.TestCase):
    def test_idle_unload_when_no_work(self):
        cfg = _default_cfg()
        cfg["local_model"]["idle_unload"]["idle_seconds"] = 1
        worker, _, store = make_worker(cfg)
        store.mark_llm_activity()
        # 把时间推到 2 秒后
        import time as _time
        with patch("plane_agent.core.worker.time.time", return_value=_time.time() + 10):
            with patch.object(worker.gateway, "unload_agent_models", return_value=["m1"]) as unload:
                worker._maybe_idle_unload(has_work=False)
                unload.assert_called_once()
        events = store.events()
        model_unload = [e for e in events if e["kind"] == "model_unload"]
        self.assertTrue(model_unload)
        self.assertIn("idle", model_unload[-1]["payload"])

    def test_no_unload_when_has_work(self):
        cfg = _default_cfg()
        worker, _, store = make_worker(cfg)
        store.mark_llm_activity()
        with patch.object(worker.gateway, "unload_agent_models") as unload:
            worker._maybe_idle_unload(has_work=True)
            unload.assert_not_called()

    def test_no_unload_without_llm_activity(self):
        cfg = _default_cfg()
        worker, _, store = make_worker(cfg)
        with patch.object(worker.gateway, "unload_agent_models") as unload:
            worker._maybe_idle_unload(has_work=False)
            unload.assert_not_called()

    def test_no_unload_for_remote_endpoint(self):
        cfg = _default_cfg()
        cfg["llm"]["base_url"] = "https://api.example.com/v1"
        worker, _, store = make_worker(cfg)
        store.mark_llm_activity()
        with patch.object(worker.gateway, "unload_agent_models") as unload:
            worker._maybe_idle_unload(has_work=False)
            unload.assert_not_called()


class TestLLMPaths(unittest.TestCase):
    def test_handle_issue_marks_activity_before_executor(self):
        from plane_agent.executors.base import ExecutionContext
        cfg = _default_cfg()
        worker, plane, store = make_worker(cfg)
        ctx = ExecutionContext(model="m", prompt_template="default")
        issue = {"id": "i1", "name": "x", "description_stripped": "这是一条足够长的工单描述，用于测试活动打点", "sequence_id": "1"}
        project = {"id": "p1", "identifier": "P"}
        with patch("plane_agent.core.worker.router.resolve_context", return_value=ctx), \
             patch("plane_agent.core.worker.get_executor") as get_exec, \
             patch.object(worker.gateway, "ensure_model", return_value=True), \
             patch.object(store, "mark_llm_activity") as mark:
            # 只要确认 mark 在 executor 前被调用即可，执行细节用异常短路。
            get_exec.return_value.run.side_effect = RuntimeError("stop")
            try:
                worker.handle_issue(project, issue, [])
            except Exception:
                pass
            mark.assert_called_once()

    def test_reply_path_calls_ensure_model(self):
        cfg = _default_cfg()
        worker, plane, store = make_worker(cfg)
        comment = {
            "id": "c1", "created_at": "2026-01-02T00:00:00Z", "edited_at": "",
            "comment_html": "<p>请帮我补充</p>", "actor": {"id": "u1"},
        }
        plane.comments = MagicMock(return_value=[comment])
        store.set_reply("i1", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z")
        with patch.object(worker.gateway, "ensure_model", return_value=True) as ensure, \
             patch("plane_agent.models.providers.chat", return_value={"choices": [{"message": {"content": "好"}}]}), \
             patch.object(store, "mark_llm_activity") as mark:
            worker.reply_to_comments({"id": "p1", "identifier": "P"}, {"id": "i1", "name": "x"})
            ensure.assert_called_once()
            mark.assert_called_once()

    def test_reply_skips_when_ensure_model_fails(self):
        cfg = _default_cfg()
        worker, plane, store = make_worker(cfg)
        comment = {
            "id": "c1", "created_at": "2026-01-02T00:00:00Z", "edited_at": "",
            "comment_html": "<p>请帮我补充</p>", "actor": {"id": "u1"},
        }
        plane.comments = MagicMock(return_value=[comment])
        store.set_reply("i1", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z")
        with patch.object(worker.gateway, "ensure_model", return_value=False), \
             patch("plane_agent.models.providers.chat") as chat:
            self.assertFalse(worker.reply_to_comments(
                {"id": "p1", "identifier": "P"}, {"id": "i1", "name": "x"}
            ))
            chat.assert_not_called()
        self.assertTrue(any(e["kind"] == "model_load_failed" for e in store.events()))

    def test_triage_calls_ensure_model(self):
        cfg = _default_cfg()
        worker, plane, store = make_worker(cfg)
        with patch.object(worker.gateway, "ensure_model", return_value=True) as ensure, \
             patch("plane_agent.core.triage.triage_issue", return_value={
                 "ok": True, "obj": {}, "reason": "", "duplicate_seq": None,
                 "label_ids": [], "missing_info": [],
             }), \
             patch.object(store, "mark_llm_activity") as mark:
            worker.run_triage({"id": "p1"}, {"id": "i1", "name": "x"}, [])
            ensure.assert_called_once()
            mark.assert_called_once()


if __name__ == "__main__":
    unittest.main()
