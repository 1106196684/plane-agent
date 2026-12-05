"""MEM-4：agent-owned 定向卸载与 ensure_model 开关单测。"""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from plane_agent.core.config import _default_cfg
from plane_agent.models import gateway_lms as G


def ok(out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=out, stderr="")


def fail() -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="err")


class TestAgentModelIds(unittest.TestCase):
    def test_collects_all_sources_dedup_ordered(self):
        cfg = _default_cfg()
        cfg["llm"]["default_model"] = "model-a"
        cfg["agent"]["triage_model"] = "model-b"
        cfg["routes"] = [{"model": "model-c"}, {"model": "model-a"}, {"labels": []}]
        cfg["local_model"]["extra_agent_models"] = ["model-d", "model-b"]
        self.assertEqual(G.agent_model_ids(cfg), ["model-a", "model-b", "model-c", "model-d"])

    def test_empty_config_returns_empty(self):
        self.assertEqual(G.agent_model_ids({}), [])


class TestParseLoaded(unittest.TestCase):
    def test_parses_identifier_lines(self):
        out = (
            "  MODEL                          STATE   SIZE\n"
            "  qwen/qwen3-8b                  loaded  4.7G\n"
            "  qwen2.5-coder-7b-instruct      loaded  4.1G\n"
            "  user-manual-model              loaded  2.0G\n"
        )
        ids = G._parse_loaded_identifiers(out)
        self.assertIn("qwen/qwen3-8b", ids)
        self.assertIn("qwen2.5-coder-7b-instruct", ids)
        self.assertIn("user-manual-model", ids)
        self.assertNotIn("MODEL", ids)
        self.assertNotIn("STATE", ids)

    def test_unparseable_returns_empty(self):
        self.assertEqual(G._parse_loaded_identifiers(""), [])
        self.assertEqual(G._parse_loaded_identifiers("+----+----+\n| a | b |"), [])

    def test_match_types(self):
        ids = ["qwen3-8b", "model-a"]
        self.assertEqual(G._match_agent_model("qwen3-8b", ids), "exact")
        self.assertEqual(G._match_agent_model("org/qwen3-8b-GGUF", ids), "partial")
        self.assertEqual(G._match_agent_model("user-model", ids), "")


class TestUnloadAgentModels(unittest.TestCase):
    def setUp(self):
        self.cfg = _default_cfg()
        self.cfg["llm"]["default_model"] = "model-a"
        self.cfg["agent"]["triage_model"] = "model-b"
        self.cfg["local_model"]["lms_bin"] = "lms"

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=Path("lms"))
    @patch("plane_agent.models.gateway_lms._lms_run")
    def test_only_unloads_agent_models(self, run, _find):
        def side(lms, args, timeout=600):
            if args == ["ps"]:
                return ok("MODEL STATE\nmodel-a loaded\nmodel-b loaded\nuser-model loaded\n")
            return ok()

        run.side_effect = side
        unloaded = G.unload_agent_models(self.cfg)
        self.assertEqual(unloaded, ["model-a", "model-b"])
        unload_calls = [c.args[1] for c in run.call_args_list if c.args[1][0] == "unload"]
        self.assertEqual(unload_calls, [["unload", "model-a"], ["unload", "model-b"]])
        self.assertFalse(any("--all" in c.args[1] for c in run.call_args_list))

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=Path("lms"))
    @patch("plane_agent.models.gateway_lms._lms_run")
    def test_keep_skips_target(self, run, _find):
        def side(lms, args, timeout=600):
            if args == ["ps"]:
                return ok("model-a loaded\nmodel-b loaded\n")
            return ok()

        run.side_effect = side
        unloaded = G.unload_agent_models(self.cfg, keep="model-a")
        self.assertEqual(unloaded, ["model-b"])

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=Path("lms"))
    @patch("plane_agent.models.gateway_lms._lms_run")
    def test_partial_match_recorded(self, run, _find):
        self.cfg["llm"]["default_model"] = "qwen3-8b"

        def side(lms, args, timeout=600):
            if args == ["ps"]:
                return ok("org/qwen3-8b-GGUF loaded\n")
            return ok()

        run.side_effect = side
        self.assertEqual(G.unload_agent_models(self.cfg), ["org/qwen3-8b-GGUF"])

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=Path("lms"))
    @patch("plane_agent.models.gateway_lms._lms_run", side_effect=OSError("no lms"))
    def test_ps_failure_is_noop_no_unload_all(self, _run, _find):
        self.assertEqual(G.unload_agent_models(self.cfg), [])
        # 若发生 fallback 会调用 --all；上面 side_effect 会抛，返回 [] 说明没有第二次尝试。

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=Path("lms"))
    @patch("plane_agent.models.gateway_lms._lms_run", return_value=fail())
    def test_ps_nonzero_is_noop(self, _run, _find):
        self.assertEqual(G.unload_agent_models(self.cfg), [])

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=None)
    def test_no_lms_is_noop(self, _find):
        self.assertEqual(G.unload_agent_models(self.cfg), [])

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=Path("lms"))
    @patch("plane_agent.models.gateway_lms._lms_run")
    def test_disabled_local_model_is_noop(self, run, _find):
        self.cfg["local_model"]["enabled"] = False
        self.assertEqual(G.unload_agent_models(self.cfg), [])
        run.assert_not_called()


class TestEnsureModelSwitch(unittest.TestCase):
    def setUp(self):
        self.cfg = _default_cfg()
        self.cfg["local_model"]["lms_bin"] = "lms"

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=Path("lms"))
    @patch("plane_agent.models.gateway_lms.model_loaded", return_value=False)
    @patch("plane_agent.models.gateway_lms.unload_agent_models", return_value=[])
    @patch("plane_agent.models.gateway_lms.unload_all")
    @patch("plane_agent.models.gateway_lms._lms_run", return_value=ok())
    def test_default_does_not_call_unload_all(self, _run, unload_all, unload_agent, _loaded, _find):
        self.assertTrue(G.ensure_model(self.cfg, "model-a"))
        unload_all.assert_not_called()
        unload_agent.assert_called_once_with(self.cfg, keep="model-a")

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=Path("lms"))
    @patch("plane_agent.models.gateway_lms.model_loaded", return_value=False)
    @patch("plane_agent.models.gateway_lms.unload_all")
    @patch("plane_agent.models.gateway_lms._lms_run", return_value=ok())
    def test_switch_true_keeps_legacy_unload_all(self, _run, unload_all, _loaded, _find):
        self.cfg["local_model"]["unload_others_before_load"] = True
        self.assertTrue(G.ensure_model(self.cfg, "model-a"))
        unload_all.assert_called_once_with(Path("lms"))

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=Path("lms"))
    @patch("plane_agent.models.gateway_lms.model_loaded", return_value=True)
    @patch("plane_agent.models.gateway_lms.unload_all")
    @patch("plane_agent.models.gateway_lms.unload_agent_models")
    def test_already_loaded_skips_unload(self, unload_agent, unload_all, _loaded, _find):
        self.assertTrue(G.ensure_model(self.cfg, "model-a"))
        unload_all.assert_not_called()
        unload_agent.assert_not_called()

    @patch("plane_agent.models.gateway_lms.find_lms", return_value=Path("lms"))
    @patch("plane_agent.models.gateway_lms.model_loaded", return_value=False)
    @patch("plane_agent.models.gateway_lms.unload_agent_models", return_value=[])
    @patch("plane_agent.models.gateway_lms._lms_run", return_value=fail())
    def test_load_failure_returns_false(self, _run, _unload, _loaded, _find):
        self.assertFalse(G.ensure_model(self.cfg, "model-a"))


if __name__ == "__main__":
    unittest.main()
