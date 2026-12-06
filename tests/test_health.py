"""M8 回归：健康状态一行可见。

跑法：python -m unittest tests.test_health -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.health import probe_health, write_health  # noqa: E402


class TestHealth(unittest.TestCase):
    def test_plane_unreachable_reported_first(self):
        cfg = {"plane": {"base_url": "http://127.0.0.1:1", "api_key": ""}}
        state, reason = probe_health(cfg)
        self.assertEqual(state, "Plane 不可达")
        self.assertTrue(reason)

    def test_ram_gate_reported_when_low(self):
        cfg = {
            "plane": {}, "llm": {},
            "agent": {"resource_gate": {"min_free_ram_mb": 999999}},
        }
        with patch("plane_agent.core.health.resources.sample_ram", return_value=(100, 200, True)):
            state, reason = probe_health(cfg)
        self.assertEqual(state, "RAM 不足")
        self.assertIn("999999", reason)

    def test_idle_when_all_ready(self):
        cfg = {"plane": {}, "llm": {}, "agent": {}}
        with patch("plane_agent.core.health.resources.sample_ram", return_value=(8000, 6000, True)):
            state, reason = probe_health(cfg)
        self.assertEqual(state, "空闲待命")

    def test_write_health_is_one_line(self):
        cfg = {"plane": {}, "llm": {}, "agent": {}}
        d = Path(tempfile.mkdtemp())
        with patch("plane_agent.core.health.resources.sample_ram", return_value=(8000, 6000, True)):
            line = write_health(cfg, d)
        content = (d / "health.txt").read_text(encoding="utf-8")
        self.assertEqual(len(content.strip().splitlines()), 1)
        self.assertEqual(content.strip(), line)
        self.assertIn("|", line)

    def test_ram_sample_failure_does_not_block(self):
        cfg = {"plane": {}, "llm": {}, "agent": {}}
        with patch("plane_agent.core.health.resources.sample_ram", return_value=(0, 0, False)):
            state, _ = probe_health(cfg)
        self.assertEqual(state, "空闲待命")


if __name__ == "__main__":
    unittest.main(verbosity=2)
