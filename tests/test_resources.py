"""MEM-1/2：资源采样与闸门判定单测（全确定性，不碰真实 nvidia-smi）。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from plane_agent.core import resources as R
from plane_agent.core.config import _default_cfg


def snap(ram_free=8192, ram_total=16384, vram_free=6144, vram_total=8192,
         ram_ok=True, vram_ok=True):
    return R.ResourceSnapshot(
        ram_free_mb=ram_free, ram_total_mb=ram_total,
        vram_free_mb=vram_free if vram_ok else None,
        vram_total_mb=vram_total if vram_ok else None,
        available_ram=ram_ok, available_vram=vram_ok,
    )


def gate_cfg(**kw):
    cfg = _default_cfg()
    cfg["agent"]["resource_gate"].update(kw)
    return cfg


class TestGateDecision(unittest.TestCase):
    def test_ram_low_rejects(self):
        cfg = gate_cfg(min_free_ram_mb=4096, min_free_vram_mb=2048, require_free_seconds=0)
        decision, _ = R.evaluate_gate(
            snap(ram_free=1000), cfg, state=R.GateState(), now=100.0
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "ram_low")

    def test_vram_low_no_longer_rejects_at_gate(self):
        """GATE-2a：VRAM 判定已移出 evaluate_gate，改在 _ensure_model 加载前。"""
        cfg = gate_cfg(min_free_ram_mb=4096, min_free_vram_mb=5120, require_free_seconds=0)
        decision, _ = R.evaluate_gate(
            snap(vram_free=1000), cfg, state=R.GateState(), now=100.0
        )
        self.assertTrue(decision.allowed)  # 闸门只管 RAM，显存不足不在此拦
        # 同一快照在加载前判据必须拒绝（判据收口在 vram_can_load）。
        can, threshold, net = R.vram_can_load(cfg, 1000, True)
        self.assertFalse(can)
        self.assertEqual(threshold, 5120)
        self.assertEqual(net, 1000)  # GATE-2c：owned=0 时 net 退化为裸 free

    def test_vram_sample_failure_ram_only(self):
        cfg = gate_cfg(min_free_ram_mb=4096, require_free_seconds=0)
        decision, _ = R.evaluate_gate(
            snap(ram_free=8192, vram_ok=False), cfg, state=R.GateState(), now=100.0
        )
        self.assertTrue(decision.allowed)
        self.assertIn("vram_unavailable", decision.reason)
        # 采样失败时加载前判据 fail-open。
        can, _, net = R.vram_can_load(cfg, None, False)
        self.assertTrue(can)
        self.assertIsNone(net)

    def test_vram_sample_failure_but_ram_low_still_rejects(self):
        cfg = gate_cfg(min_free_ram_mb=4096, require_free_seconds=0)
        decision, _ = R.evaluate_gate(
            snap(ram_free=1000, vram_ok=False), cfg, state=R.GateState(), now=100.0
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "ram_low")

    def test_ram_sample_failure_fails_open(self):
        cfg = gate_cfg()
        decision, _ = R.evaluate_gate(
            snap(ram_ok=False), cfg, state=R.GateState(), now=100.0
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.reason, "ram_unavailable_fail_open")

    def test_disabled_always_allows(self):
        cfg = gate_cfg(enabled=False, min_free_ram_mb=999999)
        decision, _ = R.evaluate_gate(
            snap(ram_free=1), cfg, state=R.GateState(), now=100.0
        )
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.reason, "disabled")

    def test_free_not_sustained_then_allowed(self):
        cfg = gate_cfg(require_free_seconds=60)
        s = snap()
        d1, next_state = R.evaluate_gate(s, cfg, state=R.GateState(), now=100.0)
        self.assertFalse(d1.allowed)
        self.assertEqual(d1.reason, "free_not_sustained")
        self.assertEqual(next_state.first_free_at, 100.0)

        d2, _ = R.evaluate_gate(s, cfg, state=next_state, now=140.0)
        self.assertFalse(d2.allowed)
        d3, _ = R.evaluate_gate(s, cfg, state=next_state, now=160.0)
        self.assertTrue(d3.allowed)
        self.assertEqual(d3.reason, "free_sustained")

    def test_low_resource_clears_first_free_at(self):
        cfg = gate_cfg(require_free_seconds=60)
        s_good, s_low = snap(), snap(ram_free=100)
        _, state = R.evaluate_gate(s_good, cfg, state=R.GateState(), now=100.0)
        self.assertEqual(state.first_free_at, 100.0)
        _, state = R.evaluate_gate(s_low, cfg, state=state, now=110.0)
        self.assertIsNone(state.first_free_at)

    def test_cooldown_and_log_every_check(self):
        cfg = gate_cfg(cooldown_seconds=120)
        state = R.GateState(deferred_at=100.0)
        self.assertFalse(R.should_log_defer(state, cfg, 200.0))
        self.assertTrue(R.should_log_defer(state, cfg, 220.0))
        cfg["agent"]["resource_gate"]["log_every_check"] = True
        self.assertTrue(R.should_log_defer(state, cfg, 200.0))
        marked = R.mark_defer_logged(R.GateState(), 300.0)
        self.assertEqual(marked.deferred_at, 300.0)

    def test_gate_state_json_roundtrip(self):
        state = R.GateState(first_free_at=100.5, deferred_at=200.5)
        self.assertEqual(R.gate_state_from_json(R.gate_state_to_json(state)), state)
        self.assertEqual(R.gate_state_from_json("not json"), R.GateState())


class TestSampling(unittest.TestCase):
    def test_sample_vram_uses_argv_and_no_shell(self):
        cfg = _default_cfg()
        cfg["resources"].update({
            "nvidia_smi_bin": "nvidia-smi", "gpu_index": 1, "nvidia_smi_timeout_seconds": 5
        })
        with patch("plane_agent.core.resources.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = " 2048, 8192\n"
            free, total, ok = R.sample_vram(cfg)
        self.assertEqual((free, total, ok), (6144, 8192, True))
        args, kwargs = run.call_args
        self.assertEqual(args[0][0], "nvidia-smi")
        self.assertEqual(args[0][1], "--id=1")
        self.assertIn("--query-gpu=memory.used,memory.total", args[0])
        self.assertFalse(kwargs["shell"])

    def test_sample_vram_failure_degrades(self):
        cfg = _default_cfg()
        with patch("plane_agent.core.resources.subprocess.run", side_effect=OSError("missing")):
            self.assertEqual(R.sample_vram(cfg), (None, None, False))
        with patch("plane_agent.core.resources.subprocess.run") as run:
            run.return_value.returncode = 1
            self.assertEqual(R.sample_vram(cfg), (None, None, False))
        with patch("plane_agent.core.resources.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "garbage"
            self.assertEqual(R.sample_vram(cfg), (None, None, False))

    def test_take_snapshot_never_raises(self):
        cfg = _default_cfg()
        with patch("plane_agent.core.resources.sample_ram", return_value=(0, 0, False)), \
             patch("plane_agent.core.resources.sample_vram", return_value=(None, None, False)):
            s = R.take_snapshot(cfg)
        self.assertFalse(s.available_ram)
        self.assertFalse(s.available_vram)
        self.assertIn("ram_unavailable", s.reason)
        self.assertIn("vram_unavailable", s.reason)

    def test_no_env_values_in_dataclasses(self):
        # 接口契约字段固定，不允许塞入环境变量值之类的大字段。
        fields = set(R.ResourceSnapshot.__dataclass_fields__)
        self.assertEqual(fields, {
            "ram_free_mb", "ram_total_mb", "vram_free_mb", "vram_total_mb",
            "available_ram", "available_vram", "reason",
        })


if __name__ == "__main__":
    unittest.main()
