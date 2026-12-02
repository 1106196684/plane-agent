"""MEM-7：doctor 资源字段、unload 子命令、trace 资源事件单测。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from plane_agent import cli
from plane_agent.core.config import _default_cfg
from plane_agent.core.state import StateStore


class TestDoctorResources(unittest.TestCase):
    def test_doctor_includes_resources_block(self):
        cfg = _default_cfg()
        cfg["plane"]["api_token"] = "token"
        cfg["plane"]["workspace_slug"] = "ws"

        d = tempfile.mkdtemp()
        self.addCleanup(lambda: Path(d).exists() and None)  # 目录由 tearDown 兜底，不强制删
        store = StateStore(Path(d) / "agent.db")
        self.addCleanup(store.close)
        with patch("plane_agent.cli._data_dir", return_value=Path(d)), \
             patch("plane_agent.cli.PlaneClient") as Plane, \
             patch("plane_agent.cli.resources.take_snapshot") as snap, \
             patch("plane_agent.cli.resources.evaluate_gate") as gate, \
             patch("plane_agent.cli.gateway.loaded_agent_models", return_value=["m1"]), \
             patch("plane_agent.cli._probe_llm", return_value={"reachable": True}), \
             patch("plane_agent.cli.StateStore", return_value=store):
            Plane.return_value.me.return_value = {}
            Plane.return_value.projects.return_value = []
            snap.return_value = MagicMock(
                ram_free_mb=12345, ram_total_mb=32768,
                vram_free_mb=6144, vram_total_mb=8192,
                available_ram=True, available_vram=True, reason="",
            )
            gate.return_value = (MagicMock(allowed=True, reason="free_sustained"), None)
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli.doctor(cfg)

        result = json.loads(buf.getvalue())
        block = result["resources"]
        self.assertEqual(block["snapshot"]["ram_free_mb"], 12345)
        self.assertEqual(block["gate"]["reason"], "free_sustained")
        self.assertEqual(block["loaded_agent_models"], ["m1"])


class TestUnloadCommand(unittest.TestCase):
    def setUp(self):
        self.cfg = _default_cfg()

    def test_default_unloads_agent_models_only(self):
        with patch("plane_agent.cli.gateway.find_lms", return_value=Path("lms")), \
             patch("plane_agent.cli.gateway.unload_agent_models", return_value=["m1"]) as targeted, \
             patch("plane_agent.cli.gateway.unload_all") as full:
            cli.main(["--config", "nonexistent.yaml", "unload"])
            # load_config 读不到文件会用默认值，能走到 unload
            targeted.assert_called_once()
            full.assert_not_called()

    def test_all_requires_yes(self):
        with patch("plane_agent.cli.gateway.find_lms", return_value=Path("lms")), \
             patch("plane_agent.cli.gateway.unload_all") as full:
            with self.assertRaises(SystemExit):
                cli.main(["unload", "--all"])
            full.assert_not_called()

    def test_all_with_yes_calls_full_unload(self):
        with patch("plane_agent.cli.gateway.find_lms", return_value=Path("lms")), \
             patch("plane_agent.cli.gateway.unload_all") as full:
            cli.main(["unload", "--all", "--yes"])
            full.assert_called_once()


class TestTraceResourceEvents(unittest.TestCase):
    def test_trace_shows_resource_events(self):
        d = tempfile.mkdtemp()
        store = StateStore(Path(d) / "agent.db")
        self.addCleanup(store.close)
        store.log_event("resource_defer", payload={"reason": "vram_low"})
        store.log_event("model_unload", payload={"trigger": "idle", "models": ["m1"]})
        store.log_event("model_load", payload={"path": "reply", "model": "m2"})
        with patch("plane_agent.cli._data_dir", return_value=Path(d)), \
             patch("plane_agent.cli.StateStore", return_value=store):
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli.trace({}, 1)
        out = buf.getvalue()
        self.assertIn("resource_defer", out)
        self.assertIn("model_unload", out)
        self.assertIn("model_load ", out)
        self.assertIn("m2", out)
        self.assertIn("vram_low", out)


if __name__ == "__main__":
    unittest.main()
