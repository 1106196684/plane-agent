"""MEM-8：config.py 默认值与 config.example.yaml 键一致性。"""

from __future__ import annotations

import unittest
from pathlib import Path

from plane_agent.core.config import _default_cfg


ROOT = Path(__file__).resolve().parents[1]


class TestConfigDefaults(unittest.TestCase):
    def test_resource_keys_present(self):
        cfg = _default_cfg()
        self.assertEqual(cfg["resources"], {
            "gpu_index": 0,
            "nvidia_smi_bin": "",
            "nvidia_smi_timeout_seconds": 5,
        })
        # 冗余键已删：闸门总开关只由 agent.resource_gate.enabled 承担。
        self.assertNotIn("enabled", cfg["resources"])

    def test_gate_defaults(self):
        gate = _default_cfg()["agent"]["resource_gate"]
        self.assertEqual(gate, {
            "enabled": True,
            "min_free_ram_mb": 1024,   # GATE-1：用户定 1G
            "min_free_vram_mb": 5120,  # GATE-1：权重+上下文+余量
            "require_free_seconds": 15,
            "cooldown_seconds": 120,
            "log_every_check": False,
        })

    def test_local_model_defaults(self):
        lm = _default_cfg()["local_model"]
        self.assertEqual(lm["ttl_seconds"], 900)
        self.assertFalse(lm["unload_others_before_load"])
        self.assertEqual(lm["extra_agent_models"], [])
        self.assertEqual(lm["idle_unload"], {
            "enabled": True,
            "idle_seconds": 60,  # GATE-1：省电优先，空闲即卸
            "unload_on_busy": True,
        })

    def test_example_yaml_has_all_keys(self):
        text = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
        for token in (
            "resource_gate:", "min_free_ram_mb: 1024", "min_free_vram_mb: 5120",
            "require_free_seconds: 15", "cooldown_seconds: 120", "log_every_check: false",
            "unload_others_before_load: false", "extra_agent_models: []", "idle_unload:",
            "idle_seconds: 60", "unload_on_busy: true", "ttl_seconds: 900",
            "resources:", "gpu_index: 0", "nvidia_smi_bin:", "nvidia_smi_timeout_seconds: 5",
        ):
            self.assertIn(token, text, f"config.example.yaml 缺键: {token}")

    def test_g21_defaults(self):
        cfg = _default_cfg()
        patterns = cfg["agent"]["research_fallback_patterns"]
        self.assertIn("今天", patterns)
        self.assertIn("最新", patterns)
        self.assertIn("股价", patterns)
        self.assertEqual(cfg["agent"]["repeat_comment_window"], 3)

    def test_example_yaml_has_g21_keys(self):
        text = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
        for token in (
            "research_fallback_patterns:", "repeat_comment_window: 3",
        ):
            self.assertIn(token, text, f"config.example.yaml 缺键: {token}")

    def test_real_config_not_tracked(self):
        # 仅做静态检查：仓库跟踪清单不得包含真实配置文件。
        import subprocess
        tracked = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files"],
            capture_output=True, text=True, check=True,
        ).stdout.splitlines()
        self.assertNotIn("config.json", tracked)
        self.assertFalse(any(p.startswith("state/") for p in tracked))


if __name__ == "__main__":
    unittest.main()
