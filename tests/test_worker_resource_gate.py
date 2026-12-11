"""MEM-3/5/6：worker 资源闸门、空闲卸载、LLM 路径保障单测。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from plane_agent.adapter.plane import PlaneClient
from plane_agent.core.config import _default_cfg
from plane_agent.core.state import StateStore
from plane_agent.core.worker import ModelDeferred, Worker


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


def _patch_vram_free(mb=6144):
    """GATE-2a：测试不依赖真机显存，统一 mock 为充足余量。"""
    return patch(
        "plane_agent.core.worker.resources.sample_vram",
        return_value=(mb, 8192, True),
    )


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
    # GATE-2c：新接口默认返回 0，退化为裸 free 判，保持既有测试语义。
    worker.gateway.loaded_agent_vram_mb.return_value = 0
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
        """GATE-2a/2b：gate 只判 RAM；vram_low 由加载前判据处理，不在此产生。"""
        cfg = _default_cfg()
        worker, plane, store = make_worker(cfg)
        with patch("plane_agent.core.worker.resources.take_snapshot") as snap, \
             patch.object(worker.gateway, "unload_agent_models", return_value=["m1"]):
            snap.return_value = MagicMock(
                ram_free_mb=100, ram_total_mb=32768,
                vram_free_mb=100, vram_total_mb=8192,
                available_ram=True, available_vram=True,
            )
            allowed = worker._resource_gate_allows()
            self.assertFalse(allowed)
        events = store.events()
        defer = [e for e in events if e["kind"] == "resource_defer"]
        self.assertTrue(defer)
        payload = defer[-1]["payload"]
        self.assertIn("ram_low", payload)
        self.assertIn("100", payload)
        # GATE-2b：ram_low 不卸载模型（卸载不省内存）。
        unload = [e for e in events if e["kind"] == "model_unload"]
        self.assertFalse(unload)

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
        # B4：测试必须提供真实状态集合（含配置的 Human Review）。原先传 [] 靠
        # "review 找不到回退 completed"才跑得到执行阶段——那条回退路径已禁止。
        states = [
            {"id": "s-start", "name": "AI Developing", "group": "started"},
            {"id": "s-review", "name": "Human Review", "group": "completed"},
        ]
        with _patch_vram_free(), \
             patch("plane_agent.core.worker.router.resolve_context", return_value=ctx), \
             patch("plane_agent.core.worker.get_executor") as get_exec, \
             patch.object(worker.gateway, "ensure_model", return_value=True), \
             patch.object(store, "mark_llm_activity") as mark:
            # 只要确认 mark 在 executor 前被调用即可，执行细节用异常短路。
            get_exec.return_value.run.side_effect = RuntimeError("stop")
            try:
                worker.handle_issue(project, issue, states)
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
        with _patch_vram_free(), \
             patch.object(worker.gateway, "ensure_model", return_value=True) as ensure, \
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
        with _patch_vram_free(), \
             patch.object(worker.gateway, "ensure_model", return_value=False), \
             patch("plane_agent.models.providers.chat") as chat:
            self.assertFalse(worker.reply_to_comments(
                {"id": "p1", "identifier": "P"}, {"id": "i1", "name": "x"}
            ))
            chat.assert_not_called()
        self.assertTrue(any(e["kind"] == "model_load_failed" for e in store.events()))

    def test_triage_calls_ensure_model(self):
        cfg = _default_cfg()
        worker, plane, store = make_worker(cfg)
        with _patch_vram_free(), \
             patch.object(worker.gateway, "ensure_model", return_value=True) as ensure, \
             patch("plane_agent.core.triage.triage_issue", return_value={
                 "ok": True, "obj": {}, "reason": "", "duplicate_seq": None,
                 "label_ids": [], "missing_info": [],
             }), \
             patch.object(store, "mark_llm_activity") as mark:
            worker.run_triage({"id": "p1"}, {"id": "i1", "name": "x"}, [])
            ensure.assert_called_once()
            mark.assert_called_once()


class TestGATE2aVramBeforeLoad(unittest.TestCase):
    """GATE-2a：VRAM 判据在加载前，后置 ≠ 加载失败，四处调用点统一。"""

    def test_vram_below_threshold_defers_without_loading(self):
        worker, plane, store = make_worker()
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(4096, 8192, True)), \
             patch.object(worker.gateway, "ensure_model") as ensure:
            with self.assertRaises(ModelDeferred) as ctx:
                worker._ensure_model("handle", "local-model", "i1")
            ensure.assert_not_called()  # 显存不够就不加载
        self.assertEqual(ctx.exception.vram_free_mb, 4096)
        self.assertEqual(ctx.exception.required_mb, 5120)
        events = store.events()
        self.assertTrue(any(e["kind"] == "model_deferred_vram" for e in events))
        self.assertFalse(any(e["kind"] == "model_load_failed" for e in events))

    def test_vram_at_threshold_loads(self):
        worker, _, _ = make_worker()
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(5120, 8192, True)), \
             patch.object(worker.gateway, "ensure_model", return_value=True) as ensure:
            self.assertTrue(worker._ensure_model("handle", "local-model", "i1"))
            ensure.assert_called_once()

    def test_user_example_4g_left_defers(self):
        """用户例：剩 4G、权重 3.6G，加上下文不够 → 后置。"""
        worker, _, _ = make_worker()
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(4096, 8192, True)), \
             patch.object(worker.gateway, "ensure_model") as ensure:
            with self.assertRaises(ModelDeferred):
                worker._ensure_model("handle", "local-model", "i1")
            ensure.assert_not_called()

    def test_cloud_model_skips_vram_check(self):
        cfg = _default_cfg()
        cfg["routes"] = [{
            "labels": ["cloud"], "provider": "deepseek",
            "base_url": "https://api.deepseek.com", "model": "deepseek-flash",
        }]
        worker, _, _ = make_worker(cfg)
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(1, 8192, True)) as sample, \
             patch.object(worker.gateway, "ensure_model", return_value=True) as ensure:
            self.assertTrue(worker._ensure_model("handle", "deepseek-flash", "i1"))
            sample.assert_not_called()  # 云端模型不采样本地显存
            ensure.assert_called_once()

    def test_deferred_does_not_reset_idle_timer(self):
        worker, _, store = make_worker()
        store.mark_llm_activity()
        before = store.last_llm_activity_at()
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(4096, 8192, True)):
            with self.assertRaises(ModelDeferred):
                worker._ensure_model("handle", "local-model", "i1")
        self.assertEqual(store.last_llm_activity_at(), before)

    def test_preflight_defers_before_any_plane_write(self):
        """整轮撤销：handle_issue 入口在写进度评论/状态之前就后置。"""
        worker, plane, store = make_worker()
        issue = {"id": "i1", "name": "x", "description": "d", "sequence_id": "1"}
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(1000, 8192, True)):
            with self.assertRaises(ModelDeferred):
                worker.handle_issue({"id": "p1", "identifier": "P"}, issue, [])
        self.assertEqual(plane.patched, [])
        self.assertEqual(plane.comments_added, [])

    def test_vram_sample_failure_fails_open(self):
        worker, _, _ = make_worker()
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(None, None, False)), \
             patch.object(worker.gateway, "ensure_model", return_value=True):
            self.assertTrue(worker._ensure_model("handle", "local-model", "i1"))

    def test_mutant_vram_check_moved_to_gate_would_fail(self):
        """变异体对照：把判据放回 evaluate_gate，本用例必须失败。"""
        cfg = _default_cfg()
        cfg["agent"]["resource_gate"]["require_free_seconds"] = 0
        decision, _ = __import__("plane_agent.core.resources", fromlist=["evaluate_gate"]).evaluate_gate(
            __import__("plane_agent.core.resources", fromlist=["ResourceSnapshot"]).ResourceSnapshot(
                ram_free_mb=8192, ram_total_mb=16384, vram_free_mb=4096, vram_total_mb=8192,
                available_ram=True, available_vram=True,
            ),
            cfg, state=__import__("plane_agent.core.resources", fromlist=["GateState"]).GateState(), now=0.0,
        )
        self.assertTrue(decision.allowed)  # 新语义：gate 不再拦 VRAM
        # 变异体若把 vram_can_load 改成恒 True，下一行会失败：
        can, required, net = __import__("plane_agent.core.resources", fromlist=["vram_can_load"]).vram_can_load(
            cfg, 4096, True
        )
        self.assertFalse(can)
        self.assertEqual(net, 4096)


class TestGATE2bUnloadByReason(unittest.TestCase):
    def test_vram_low_unloads(self):
        cfg = _default_cfg()
        worker, _, store = make_worker(cfg)
        with patch("plane_agent.core.worker.resources.take_snapshot") as snap, \
             patch.object(worker.gateway, "unload_agent_models", return_value=["m1"]) as unload:
            snap.return_value = MagicMock(
                ram_free_mb=8192, ram_total_mb=16384, vram_free_mb=100,
                vram_total_mb=8192, available_ram=True, available_vram=True,
            )
            # vram_low 已移出 evaluate_gate，直接调 resources 判据构造事件不成立；
            # 这里验证「reason=vram_low 时卸载」的收口分支仍存在且生效。
            from plane_agent.core.resources import GateDecision
            decision = GateDecision(False, "vram_low", snap.return_value)
            # 复现 _resource_gate_allows 的卸载分支（单一收口已按 reason 区分）。
            from plane_agent.core.resources import GateState
            with patch("plane_agent.core.worker.resources.evaluate_gate", return_value=(decision, GateState())):
                worker._resource_gate_allows()
                unload.assert_called_once()

    def test_ram_low_does_not_unload(self):
        cfg = _default_cfg()
        worker, _, store = make_worker(cfg)
        with patch("plane_agent.core.worker.resources.take_snapshot") as snap, \
             patch.object(worker.gateway, "unload_agent_models") as unload:
            snap.return_value = MagicMock(
                ram_free_mb=100, ram_total_mb=16384, vram_free_mb=6144,
                vram_total_mb=8192, available_ram=True, available_vram=True,
            )
            worker._resource_gate_allows()
            unload.assert_not_called()

    def test_idle_seconds_default_is_60(self):
        from plane_agent.core.config import get_idle_unload
        self.assertEqual(get_idle_unload(_default_cfg())["idle_seconds"], 60)


class TestGATE3AuthState(unittest.TestCase):
    def test_auth_failure_is_distinct_state(self):
        import urllib.error
        from plane_agent.core import health

        cfg = {"plane": {"base_url": "http://127.0.0.1:1", "api_token": "x"}}
        with patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError(
            "u", 401, "Unauthorized", {}, None
        )):
            state, _ = health.probe_health(cfg)
        self.assertEqual(state, "Plane 鉴权失败")

    def test_health_uses_api_token_not_api_key(self):
        """变异体对照：把 health.py 键名改回 api_key，本用例必须失败。"""
        import urllib.error
        from plane_agent.core import health

        captured = {}
        def fake_urlopen(req, timeout):
            captured.update({k.lower(): v for k, v in req.header_items()})
            return MagicMock(__enter__=MagicMock(), __exit__=MagicMock())
        cfg = {"plane": {"base_url": "http://x", "api_token": "tok-abc"}, "llm": {}, "agent": {}}
        with patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             patch("plane_agent.core.health.resources.sample_ram", return_value=(8000, 16000, True)):
            health.probe_health(cfg)
        self.assertEqual(captured.get("x-api-key"), "tok-abc")


class TestGATE2cNetFree(unittest.TestCase):
    """GATE-2c：显存重复计算自锁修正——net_free = 裸 free + agent-owned 占用。"""

    def test_loaded_model_self_lock_released(self):
        """贪吃蛇场景：裸 1447 + 自身 5632 = 7079 >= 5120 → 继续加载，不后置。"""
        worker, _, _ = make_worker()
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(1447, 8192, True)), \
             patch.object(worker.gateway, "loaded_agent_vram_mb", return_value=5632), \
             patch.object(worker.gateway, "ensure_model", return_value=True) as ensure:
            self.assertTrue(worker._ensure_model("reply", "coder7b-local", "i1"))
            ensure.assert_called_once()

    def test_loaded_game_pushed_to_critical_still_continues(self):
        """已加载 + 游戏抢到临界：裸 692 + 自身 5632 = 6324 → 继续。"""
        worker, _, _ = make_worker()
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(692, 8192, True)), \
             patch.object(worker.gateway, "loaded_agent_vram_mb", return_value=5632), \
             patch.object(worker.gateway, "ensure_model", return_value=True):
            self.assertTrue(worker._ensure_model("reply", "coder7b-local", "i1"))

    def test_really_low_net_still_defers(self):
        """真不够：裸 100 + 自身 1000 = 1100 < 5120 → 后置，不因加回而无限放行。"""
        worker, _, store = make_worker()
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(100, 8192, True)), \
             patch.object(worker.gateway, "loaded_agent_vram_mb", return_value=1000), \
             patch.object(worker.gateway, "ensure_model") as ensure:
            with self.assertRaises(ModelDeferred) as ctx:
                worker._ensure_model("reply", "coder7b-local", "i1")
            ensure.assert_not_called()
        self.assertEqual(ctx.exception.net_free_mb, 1100)
        import json
        ev = [e for e in store.events() if e["kind"] == "model_deferred_vram"][-1]
        payload = json.loads(ev["payload"])
        # store 把 payload 值统一转字符串（既有行为），按字符串口径断言。
        self.assertEqual(payload["agent_loaded_vram_mb"], "1000")
        self.assertEqual(payload["net_free_mb"], "1100")
        self.assertEqual(payload["vram_free_mb"], "100")

    def test_preflight_uses_same_net_free(self):
        """preflight 同口径：裸 1447 + 自身 5632 不抛；裸 100 + 自身 1000 抛且零 Plane 写入。"""
        worker, plane, _ = make_worker()
        cfg_default = str(worker.cfg.get("llm", {}).get("default_model") or "")
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(1447, 8192, True)), \
             patch.object(worker.gateway, "loaded_agent_vram_mb", return_value=5632):
            worker._assert_vram_for_issue("i1")  # 不抛
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(100, 8192, True)), \
             patch.object(worker.gateway, "loaded_agent_vram_mb", return_value=1000):
            with self.assertRaises(ModelDeferred):
                worker._assert_vram_for_issue("i1")
        self.assertEqual(plane.patched, [])
        self.assertEqual(plane.comments_added, [])

    def test_unloaded_fallback_is_bare_free(self):
        """未加载（owned=0）仍用裸 free：4096 < 5120 → 后置，保留游戏保护。"""
        worker, _, _ = make_worker()
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(4096, 8192, True)), \
             patch.object(worker.gateway, "loaded_agent_vram_mb", return_value=0), \
             patch.object(worker.gateway, "ensure_model") as ensure:
            with self.assertRaises(ModelDeferred):
                worker._ensure_model("handle", "coder7b-local", "i1")
            ensure.assert_not_called()

    def test_cloud_skips_vram_query_even_if_owned_probe_raises(self):
        """云端模型免判：占用查询抛异常也不该被调用。"""
        cfg = _default_cfg()
        cfg["routes"] = [{
            "labels": ["cloud"], "provider": "deepseek",
            "base_url": "https://api.deepseek.com", "model": "deepseek-flash",
        }]
        worker, _, _ = make_worker(cfg)
        with patch("plane_agent.core.worker.resources.sample_vram") as sample, \
             patch.object(worker.gateway, "loaded_agent_vram_mb", side_effect=RuntimeError("boom")) as owned, \
             patch.object(worker.gateway, "ensure_model", return_value=True):
            self.assertTrue(worker._ensure_model("reply", "deepseek-flash", "i1"))
            sample.assert_not_called()
            owned.assert_not_called()

    def test_owned_probe_failure_degrades_to_bare_free(self):
        """占用查询失败按 0，不阻断：裸 6144 放行。"""
        worker, _, _ = make_worker()
        with patch("plane_agent.core.worker.resources.sample_vram", return_value=(6144, 8192, True)), \
             patch.object(worker.gateway, "loaded_agent_vram_mb", side_effect=RuntimeError("boom")), \
             patch.object(worker.gateway, "ensure_model", return_value=True) as ensure:
            self.assertTrue(worker._ensure_model("handle", "coder7b-local", "i1"))
            ensure.assert_called_once()

    def test_vram_can_load_net_formula(self):
        """纯函数口径：net=7079 放行；net=1100 拒绝；owned=0 退化裸 free。"""
        from plane_agent.core import resources
        cfg = _default_cfg()
        can, _, net = resources.vram_can_load(cfg, 1447, True, agent_loaded_vram_mb=5632)
        self.assertTrue(can)
        self.assertEqual(net, 7079)
        can, _, net = resources.vram_can_load(cfg, 100, True, agent_loaded_vram_mb=1000)
        self.assertFalse(can)
        self.assertEqual(net, 1100)
        can, _, net = resources.vram_can_load(cfg, 4096, True)
        self.assertFalse(can)
        self.assertEqual(net, 4096)

    def test_mutant_no_addback_would_fail(self):
        """变异体对照 1：删掉加回（只留裸 free），已加载不后置用例必须失败。"""
        from plane_agent.core import resources
        cfg = _default_cfg()
        # 变异体行为模拟：vram_can_load 忽略 agent_loaded_vram_mb
        can_mutant, _, _ = resources.vram_can_load(cfg, 1447, True)  # 等价于删掉加回
        self.assertFalse(can_mutant)  # 变异体会误判为不足 → 复现自锁
        can_fixed, _, _ = resources.vram_can_load(cfg, 1447, True, agent_loaded_vram_mb=5632)
        self.assertTrue(can_fixed)  # 修复后放行；若加回逻辑被删，此行红

    def test_mutant_always_true_would_fail(self):
        """变异体对照 2：判据恒 True，net=1100 用例必须失败。"""
        from plane_agent.core import resources
        cfg = _default_cfg()
        can, _, net = resources.vram_can_load(cfg, 100, True, agent_loaded_vram_mb=1000)
        self.assertFalse(can)  # 若被改成恒 True，此行红
        self.assertEqual(net, 1100)


class TestGATE2cGatewayVram(unittest.TestCase):
    """GATE-2c：网关占用量接口——只累计 agent-owned，失败退化为 0。"""

    def test_ollama_ps_parses_size_vram_agent_only(self):
        from plane_agent.models import gateway_ollama as G
        cfg = _default_cfg()
        cfg["local_model"]["extra_agent_models"] = ["coder7b-local"]
        with patch.object(G, "_get_json", return_value={"models": [
            {"name": "coder7b-local:latest", "size_vram": 5472623000},
            {"name": "game-helper-model", "size_vram": 9999999999},
        ]}):
            mb = G.OllamaGateway().loaded_agent_vram_mb(cfg)
        self.assertEqual(mb, 5472623000 // (1024 * 1024))  # 只算 agent-owned

    def test_ollama_ps_failure_returns_zero(self):
        from plane_agent.models import gateway_ollama as G
        with patch.object(G, "_get_json", side_effect=OSError("boom")):
            self.assertEqual(G.OllamaGateway().loaded_agent_vram_mb(_default_cfg()), 0)

    def test_lms_parses_size_agent_only(self):
        from plane_agent.models.gateway_lms import _parse_loaded_vram
        stdout = "MODEL STATE SIZE\ncoder7b-local running 5.2GiB\ngame-helper running 9GiB\n"
        self.assertEqual(_parse_loaded_vram(stdout, ["coder7b-local"]), 5324)

    def test_lms_unparseable_returns_zero(self):
        from plane_agent.models.gateway_lms import _parse_loaded_vram
        self.assertEqual(_parse_loaded_vram("coder7b-local running -", ["coder7b-local"]), 0)


if __name__ == "__main__":
    unittest.main()
