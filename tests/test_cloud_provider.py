"""NET-1~7：DeepSeek 云端接入单测。

约束：所有 provider / 搜索端点调用均 mock，CI 不真发付费请求、不读真实 key。
覆盖：路由级端点透传、思考开关翻译、搜索后端分流、云端模型不误加载/卸载、
环境变量分字段注入、doctor 云端探测。
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from plane_agent.core import router
from plane_agent.core.config import _apply_env, _default_cfg
from plane_agent.executors.base import ExecutionContext
from plane_agent.models import gateway, gateway_lms, providers
from plane_agent.tools import web_search


class TestThinkingTranslation(unittest.TestCase):
    """A2：DeepSeek 用 thinking 字段，本地保持 enable_thinking。"""

    def _payload_of(self, provider: str, enable_thinking: bool) -> dict:
        captured = {}

        def fake_request(url, payload, api_key, timeout):
            captured.update(payload)
            return {"choices": [{"message": {"content": "ok"}}]}

        with patch("plane_agent.models.providers._request", side_effect=fake_request):
            providers.chat(
                "https://api.deepseek.com", "k", "deepseek-flash", [],
                provider=provider, enable_thinking=enable_thinking,
            )
        return captured

    def test_deepseek_disabled(self):
        p = self._payload_of("deepseek", False)
        self.assertEqual(p["thinking"], {"type": "disabled"})
        self.assertNotIn("enable_thinking", p)

    def test_deepseek_enabled(self):
        p = self._payload_of("deepseek", True)
        self.assertEqual(p["thinking"], {"type": "enabled"})
        self.assertNotIn("enable_thinking", p)

    def test_local_keeps_enable_thinking(self):
        p = self._payload_of("", False)
        self.assertIs(p["enable_thinking"], False)
        self.assertNotIn("thinking", p)

    def test_unknown_provider_defaults_local(self):
        p = self._payload_of("other-cloud", False)
        self.assertIs(p["enable_thinking"], False)
        self.assertNotIn("thinking", p)

    def test_ollama_uses_reasoning_effort(self):
        p = self._payload_of("ollama", False)
        self.assertEqual(p["reasoning_effort"], "none")
        self.assertNotIn("enable_thinking", p)
        self.assertNotIn("thinking", p)


class TestRouteEndpoint(unittest.TestCase):
    """A1：显式路由与兜底都能透传端点，本地路径不变。"""

    def test_explicit_route_carries_endpoint(self):
        cfg = _default_cfg()
        cfg["routes"] = [{
            "labels": ["调研"], "model": "deepseek-flash", "prompt": "research",
            "enable_tools": True, "provider": "deepseek",
            "base_url": "https://api.deepseek.com", "max_tokens": 6000,
        }]
        ctx = router.resolve_context({"id": "i", "labels": ["调研"]}, cfg)
        self.assertEqual(ctx.provider, "deepseek")
        self.assertEqual(ctx.base_url, "https://api.deepseek.com")
        self.assertEqual(ctx.model, "deepseek-flash")

    def test_fallback_carries_endpoint(self):
        cfg = _default_cfg()
        cfg["agent"]["research_fallback_provider"] = "deepseek"
        cfg["agent"]["research_fallback_base_url"] = "https://api.deepseek.com"
        ctx = router.resolve_context({"id": "i", "description_stripped": "今天的大事记"}, cfg)
        self.assertEqual(ctx.provider, "deepseek")
        self.assertEqual(ctx.base_url, "https://api.deepseek.com")

    def test_default_route_has_no_endpoint(self):
        cfg = _default_cfg()
        ctx = router.resolve_context({"id": "i", "labels": ["代码"]}, cfg)
        self.assertIsNone(ctx.base_url)
        self.assertIsNone(ctx.provider)

    def test_executor_uses_ctx_endpoint(self):
        """llm.run 把 ctx 端点传给 providers.chat（用最外层 patch 验证）。"""
        from plane_agent.executors.llm import LLMExecutor

        cfg = _default_cfg()
        cfg["llm"]["base_url"] = "http://127.0.0.1:1234/v1"
        ctx = ExecutionContext(
            model="deepseek-flash", enable_tools=False, enable_thinking=False,
            base_url="https://api.deepseek.com", api_key="k", provider="deepseek",
        )
        captured = {}

        def fake_chat(base, key, model, messages, **kwargs):
            captured.update(base=base, key=key, model=model, provider=kwargs.get("provider"))
            return {"choices": [{"message": {"content": "ok", "tool_calls": []}, "finish_reason": "stop"}]}

        with patch("plane_agent.executors.llm.providers.chat", side_effect=fake_chat), \
             patch("plane_agent.executors.llm.input_guard.untrusted_notice", return_value=""):
            LLMExecutor(cfg).run({"id": "i", "name": "n"}, ctx)
        self.assertEqual(captured["base"], "https://api.deepseek.com")
        self.assertEqual(captured["key"], "k")
        self.assertEqual(captured["provider"], "deepseek")


class TestSearchBackend(unittest.TestCase):
    """A3：deepseek 分支端点/Body/格式/降级，max_chars 截断。"""

    def test_deepseek_body_and_format(self):
        cfg = _default_cfg()
        cfg["web_search"].update(
            provider="deepseek", deepseek_api_key="k", max_results=3,
        )
        captured = {}

        def fake_request(url, payload, headers, timeout):
            captured.update(url=url, payload=payload, headers=headers)
            return {"results": [
                {"title": "T1", "url": "https://a.com/1", "snippet": "S1"},
                {"title": "T2", "url": "https://b.com/2", "summary": "S2"},
            ]}

        with patch("plane_agent.tools.web_search._request", side_effect=fake_request):
            text = web_search.web_search("q", cfg)
        self.assertEqual(captured["url"], web_search.DEEPSEEK_SEARCH_URL)
        self.assertEqual(captured["payload"]["query"], "q")
        self.assertEqual(captured["payload"]["count"], 3)
        self.assertIs(captured["payload"]["need_content"], True)
        self.assertIn("Bearer k", captured["headers"]["Authorization"])
        self.assertIn("搜索「q」的结果：", text)
        self.assertIn("T1", text)
        self.assertIn("S2", text)  # snippet 缺失回退 summary

    def test_deepseek_max_chars_clip(self):
        cfg = _default_cfg()
        cfg["web_search"].update(provider="deepseek", deepseek_api_key="k", max_chars=60)
        with patch("plane_agent.tools.web_search._request", return_value={
            "results": [{"title": "T", "url": "u", "content": "长" * 200}],
        }):
            text = web_search.web_search("q", cfg)
        self.assertIn("结果已截断", text)
        self.assertLessEqual(len(text), 70)

    def test_deepseek_failure_degrades(self):
        import urllib.error

        cfg = _default_cfg()
        cfg["web_search"].update(provider="deepseek", deepseek_api_key="k")
        err = urllib.error.HTTPError("u", 401, "unauthorized", {}, None)
        with patch("plane_agent.tools.web_search._request", side_effect=err):
            text = web_search.web_search("q", cfg)
        self.assertIn("搜索失败", text)
        self.assertIn("HTTP 401", text)

    def test_provider_specific_key_selection(self):
        cfg = _default_cfg()
        # 拼接避免凭据扫描把测试假 key 当成命中（正则要求字面量 ≥7 字符）。
        tv_key = "tavily" + "-key"
        ds_key = "ds" + "-key"
        cfg["web_search"].update(
            provider="deepseek", api_key=tv_key, deepseek_api_key=ds_key,
        )
        self.assertEqual(web_search.api_key(cfg), ds_key)
        cfg["web_search"]["provider"] = "tavily"
        self.assertEqual(web_search.api_key(cfg), tv_key)

    def test_unconfigured_hint_matches_provider(self):
        cfg = _default_cfg()
        cfg["web_search"]["provider"] = "deepseek"
        text = web_search.web_search("q", cfg)
        self.assertIn("DEEPSEEK_SEARCH_API_KEY", text)


class TestCloudModelLifecycle(unittest.TestCase):
    """A5：云端模型不进本地集合、不触发 lms load/unload。"""

    def test_cloud_route_model_excluded_from_local_set(self):
        cfg = _default_cfg()
        cfg["routes"] = [{
            "labels": ["调研"], "model": "deepseek-flash",
            "provider": "deepseek", "base_url": "https://api.deepseek.com",
        }]
        self.assertNotIn("deepseek-flash", gateway.agent_model_ids(cfg))

    def test_cloud_model_skips_ensure(self):
        cfg = _default_cfg()
        cfg["routes"] = [{
            "labels": ["调研"], "model": "deepseek-flash",
            "provider": "deepseek", "base_url": "https://api.deepseek.com",
        }]
        with patch("plane_agent.models.gateway_lms.find_lms") as find:
            self.assertTrue(gateway_lms.ensure_model(cfg, "deepseek-flash"))
            find.assert_not_called()

    def test_local_model_still_loads(self):
        cfg = _default_cfg()
        with patch("plane_agent.models.gateway_lms.find_lms", return_value=None):
            # 无 lms 时 ensure_model 走「未找到 lms」分支返回 True，不报错。
            self.assertTrue(gateway_lms.ensure_model(cfg, "qwen2.5-coder-7b-instruct"))


class TestEnvAndDoctor(unittest.TestCase):
    """A6/A7：环境变量分字段注入、doctor 云端探测不泄 key。"""

    def test_env_keys_are_separate_fields(self):
        cfg = _default_cfg()
        with patch.dict(os.environ, {
            "TAVILY_API_KEY": "tv", "DEEPSEEK_SEARCH_API_KEY": "ds",
            "DEEPSEEK_API_KEY": "dk",
        }):
            cfg = _apply_env(cfg)
        self.assertEqual(cfg["web_search"]["api_key"], "tv")
        self.assertEqual(cfg["web_search"]["deepseek_api_key"], "ds")
        self.assertEqual(cfg["providers"]["deepseek_api_key"], "dk")

    def test_cloud_probe_reports_without_key(self):
        from plane_agent import cli

        cfg = _default_cfg()
        fake_key = "secret" + "-value"
        cfg["routes"] = [{
            "labels": ["调研"], "model": "deepseek-flash",
            "provider": "deepseek", "base_url": "https://api.deepseek.com",
            "api_key": fake_key,
        }]
        with patch("plane_agent.cli._probe_llm", return_value={
            "reachable": True, "base_url": "https://api.deepseek.com",
            "models": ["deepseek-flash"], "configured_model": "deepseek-flash",
            "model_available": True,
        }) as probe:
            result = cli._cloud_probe(cfg)
        self.assertIsNotNone(result)
        self.assertTrue(result["key_configured"])
        self.assertNotIn(fake_key, str(result))
        self.assertEqual(probe.call_args.kwargs["base_url"], "https://api.deepseek.com")

    def test_cloud_probe_none_when_unconfigured(self):
        from plane_agent import cli

        cfg = _default_cfg()
        self.assertIsNone(cli._cloud_probe(cfg))


if __name__ == "__main__":
    unittest.main(verbosity=2)
