"""Ollama 网关：工厂分流、/api/ps 语义、keep_alive 生命周期单测。"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from plane_agent.core.config import _default_cfg
from plane_agent.models import gateway
from plane_agent.models.gateway_lms import LmsGateway
from plane_agent.models.gateway_ollama import (
    OllamaGateway,
    _keep_alive,
    _native_base,
)


def ollama_cfg() -> dict:
    cfg = _default_cfg()
    cfg["llm"]["base_url"] = "http://127.0.0.1:11434/v1"
    cfg["llm"]["default_model"] = "coder7b-local"
    cfg["agent"]["triage_model"] = "hauhaucs-local"
    cfg["local_model"]["provider"] = "ollama"
    cfg["local_model"]["ttl_seconds"] = 28800
    return cfg


class TestGatewayFactory(unittest.TestCase):
    def test_default_is_lms(self):
        self.assertIsInstance(gateway.get_gateway(_default_cfg()), LmsGateway)

    def test_ollama_provider_selects_ollama(self):
        self.assertIsInstance(gateway.get_gateway(ollama_cfg()), OllamaGateway)

    def test_unknown_provider_falls_back_to_lms(self):
        cfg = _default_cfg()
        cfg["local_model"]["provider"] = "vllm"
        self.assertIsInstance(gateway.get_gateway(cfg), LmsGateway)

    def test_native_base_strips_v1(self):
        self.assertEqual(_native_base(ollama_cfg()), "http://127.0.0.1:11434")
        cfg = ollama_cfg()
        cfg["local_model"]["ollama_base_url"] = "http://127.0.0.1:11435/"
        self.assertEqual(_native_base(cfg), "http://127.0.0.1:11435")

    def test_keep_alive_mapping(self):
        cfg = _default_cfg()
        cfg["local_model"]["ttl_seconds"] = 28800
        self.assertEqual(_keep_alive(cfg), "8h")
        cfg["local_model"]["ttl_seconds"] = 900
        self.assertEqual(_keep_alive(cfg), "15m")
        cfg["local_model"]["ttl_seconds"] = 43
        self.assertEqual(_keep_alive(cfg), "43s")

    def test_model_id_alias_normalization(self):
        self.assertEqual(gateway.normalize_model_id("coder7b-local:latest"), "coder7b-local")
        self.assertTrue(gateway.same_model_id("coder7b-local", "coder7b-local:latest"))
        self.assertFalse(gateway.same_model_id("coder7b-local", "coder7b-local:q8"))


class TestOllamaLifecycle(unittest.TestCase):
    def setUp(self):
        self.cfg = ollama_cfg()
        self.gw = OllamaGateway()
        self.base = "http://127.0.0.1:11434"

    @patch("plane_agent.models.gateway_ollama._get_json")
    def test_loaded_agent_models_filters_by_agent_ids(self, get_json):
        get_json.return_value = {
            "models": [
                {"name": "coder7b-local:latest"},
                {"name": "user-translation-model"},
            ]
        }
        self.assertEqual(self.gw.loaded_agent_models(self.cfg), ["coder7b-local:latest"])

    @patch("plane_agent.models.gateway_ollama._chat_keep_alive", return_value=True)
    @patch("plane_agent.models.gateway_ollama._get_json")
    def test_ensure_already_loaded_renews_only(self, get_json, keep):
        get_json.return_value = {"models": [{"name": "coder7b-local:latest"}]}
        self.assertTrue(self.gw.ensure_model(self.cfg, "coder7b-local:latest"))
        keep.assert_called_once_with(self.base, "coder7b-local:latest", "8h")

    @patch("plane_agent.models.gateway_ollama._chat_keep_alive", return_value=True)
    @patch("plane_agent.models.gateway_ollama._get_json")
    def test_ensure_bare_model_matches_tagged_loaded(self, get_json, keep):
        get_json.return_value = {"models": [{"name": "coder7b-local:latest"}]}
        self.assertTrue(self.gw.ensure_model(self.cfg, "coder7b-local"))
        keep.assert_called_once_with(self.base, "coder7b-local", "8h")

    @patch("plane_agent.models.gateway_ollama._chat_keep_alive", return_value=True)
    @patch("plane_agent.models.gateway_ollama._get_json")
    def test_ensure_unloaded_evicts_then_loads(self, get_json, keep):
        get_json.return_value = {"models": [{"name": "hauhaucs-local:latest"}]}
        self.assertTrue(self.gw.ensure_model(self.cfg, "coder7b-local:latest"))
        calls = [(c.args[1], c.args[2]) for c in keep.call_args_list]
        self.assertEqual(calls, [("hauhaucs-local:latest", "0"), ("coder7b-local:latest", "8h")])

    @patch("plane_agent.models.gateway_ollama._chat_keep_alive", return_value=True)
    @patch("plane_agent.models.gateway_ollama._get_json")
    def test_unload_agent_models_respects_keep(self, get_json, keep):
        get_json.return_value = {
            "models": [
                {"name": "coder7b-local:latest"},
                {"name": "hauhaucs-local:latest"},
                {"name": "user-model"},
            ]
        }
        unloaded = self.gw.unload_agent_models(self.cfg, keep="coder7b-local:latest")
        self.assertEqual(unloaded, ["hauhaucs-local:latest"])
        keep.assert_called_once_with(self.base, "hauhaucs-local:latest", "0")

    @patch("plane_agent.models.gateway_ollama._chat_keep_alive", return_value=True)
    @patch("plane_agent.models.gateway_ollama._get_json")
    def test_unload_all_includes_user_models(self, get_json, keep):
        get_json.return_value = {
            "models": [{"name": "coder7b-local:latest"}, {"name": "user-model"}]
        }
        self.assertEqual(self.gw.unload_all(self.cfg), ["coder7b-local:latest", "user-model"])
        self.assertEqual(keep.call_count, 2)

    @patch("plane_agent.models.gateway_ollama._get_json", side_effect=OSError("offline"))
    def test_ps_failure_is_noop(self, _get_json):
        self.assertEqual(self.gw.loaded_agent_models(self.cfg), [])
        self.assertEqual(self.gw.unload_agent_models(self.cfg), [])

    @patch("plane_agent.models.gateway_ollama._get_json", return_value={"models": []})
    def test_is_available(self, _get_json):
        self.assertTrue(self.gw.is_available(self.cfg))

    def test_local_provider_only_for_local_endpoint(self):
        self.assertEqual(gateway.local_provider(self.cfg), "ollama")
        self.cfg["llm"]["base_url"] = "https://api.example.com/v1"
        self.assertEqual(gateway.local_provider(self.cfg), "")


if __name__ == "__main__":
    unittest.main()
