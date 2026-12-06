"""G21-1 回归测试：无标签时效工单的兜底路由。

锁定五件事：信号词命中/不命中、显式标签路由优先、事件只记信号词不记整段描述、
旧配置缺键回退默认、空列表关闭兜底。

跑法：python -m unittest tests.test_router_fallback -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.config import DEFAULT_RESEARCH_FALLBACK_PATTERNS, _default_cfg  # noqa: E402
from plane_agent.core.router import (  # noqa: E402
    parse_routes,
    realtime_signal,
    research_fallback_patterns,
    resolve_context,
)
from plane_agent.core.state import StateStore  # noqa: E402


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


class TestRealtimeSignal(unittest.TestCase):
    def test_signal_hit_and_miss(self):
        cfg = _default_cfg()
        hit = {"description_stripped": "去看看今天AI有什么大事记，尤其是 qwen4.0 最新发布"}
        self.assertTrue(realtime_signal(hit, cfg))
        miss = {"description_stripped": "请整理一份通用清单，包含背景、分析与建议。"}
        self.assertEqual(realtime_signal(miss, cfg), "")

    def test_missing_config_key_uses_default(self):
        cfg = {"llm": {}}  # 无 agent 键 → 回退内置默认表
        self.assertEqual(research_fallback_patterns(cfg), DEFAULT_RESEARCH_FALLBACK_PATTERNS)

    def test_empty_patterns_disables_signal(self):
        cfg = _default_cfg()
        cfg["agent"]["research_fallback_patterns"] = []
        issue = {"description_stripped": "今天有什么最新新闻"}
        self.assertEqual(realtime_signal(issue, cfg), "")

    def test_invalid_regex_falls_back_to_literal(self):
        cfg = _default_cfg()
        cfg["agent"]["research_fallback_patterns"] = ["[unclosed"]
        self.assertEqual(realtime_signal({"description_stripped": "含 [unclosed 的文本"}, cfg), "[unclosed")
        self.assertEqual(realtime_signal({"description_stripped": "普通文本"}, cfg), "")


class TestCloudRouteKeyFallback(unittest.TestCase):
    """NET-1 收口：云端 route 未写 api_key 时回退到 providers.deepseek_api_key。

    根因：route.api_key 空串经 parse_routes 变 None，executor 直接拿它去调云端 →
    401；而 cli._cloud_probe 已有回退逻辑，两条路径不一致。测试锁定统一收口。
    """

    def test_deepseek_route_without_key_falls_back_to_provider_env(self):
        cfg = _default_cfg()
        cfg["providers"]["deepseek_api_key"] = "env-injected-key"
        cfg["routes"] = [{
            "labels": ["cloud"], "model": "deepseek-flash", "provider": "deepseek",
            "base_url": "https://api.deepseek.com", "api_key": "",
        }]
        routes = parse_routes(cfg)
        self.assertEqual(routes[0].api_key, "env-injected-key")
        self.assertEqual(routes[0].provider, "deepseek")

    def test_explicit_route_key_takes_precedence(self):
        cfg = _default_cfg()
        cfg["providers"]["deepseek_api_key"] = "env-injected-key"
        cfg["routes"] = [{
            "labels": ["cloud"], "model": "deepseek-flash", "provider": "deepseek",
            "api_key": "explicit-route-key",
        }]
        self.assertEqual(parse_routes(cfg)[0].api_key, "explicit-route-key")

    def test_local_route_never_picks_up_cloud_key(self):
        cfg = _default_cfg()
        cfg["providers"]["deepseek_api_key"] = "env-injected-key"
        cfg["routes"] = [{
            "labels": ["code"], "model": "coder7b-local", "api_key": "",
        }]
        self.assertIsNone(parse_routes(cfg)[0].api_key)

    def test_cloud_route_without_any_key_stays_none(self):
        cfg = _default_cfg()
        cfg["providers"]["deepseek_api_key"] = ""
        cfg["routes"] = [{
            "labels": ["cloud"], "model": "deepseek-flash", "provider": "deepseek",
        }]
        self.assertIsNone(parse_routes(cfg)[0].api_key)


class TestFallbackRouting(unittest.TestCase):
    def test_no_label_issue_gets_tools_and_research_prompt(self):
        cfg = _default_cfg()
        issue = {
            "id": "i-1", "name": "看今天的大事记",
            "description_stripped": "去看看今天AI有什么大事记", "labels": [],
        }
        ctx = resolve_context(issue, cfg)
        self.assertTrue(ctx.enable_tools)
        self.assertEqual(ctx.prompt_template, "research")
        # SEQ-1：兜底命中切到稳定的工具模型，不再是代码模型。
        self.assertEqual(ctx.model, cfg["agent"]["research_fallback_model"])
        self.assertNotEqual(ctx.model, cfg["llm"]["default_model"])
        self.assertFalse(ctx.enable_thinking)  # 工具路由关思考，避免正文为空

    def test_empty_fallback_model_keeps_default(self):
        """SEQ-1：空串/缺键/非字符串 → 回退 default_model（一键回退路径）。"""
        cfg = _default_cfg()
        issue = {
            "id": "i-e1", "name": "新闻",
            "description_stripped": "去看看今天AI有什么大事记", "labels": [],
        }
        for value in ("", None, 123):
            with self.subTest(value=value):
                cfg["agent"]["research_fallback_model"] = value
                ctx = resolve_context(issue, cfg)
                self.assertEqual(ctx.model, cfg["llm"]["default_model"])
                self.assertTrue(ctx.enable_tools)  # 只回退模型，工具仍开

    def test_fallback_event_records_model(self):
        """SEQ-4 验收标准 4：route_fallback payload 含切入的模型。"""
        cfg = _default_cfg()
        store = new_store()
        try:
            issue = {
                "id": "i-e2", "name": "新闻",
                "description_stripped": "查今天股价", "labels": [],
            }
            ctx = resolve_context(issue, cfg, store=store)
            evs = store.events_by_kinds(("route_fallback",))
            self.assertEqual(len(evs), 1)
            payload = json.loads(evs[0]["payload"])
            self.assertEqual(payload["model"], cfg["agent"]["research_fallback_model"])
            self.assertEqual(payload["model"], ctx.model)
        finally:
            store.close()

    def test_explicit_label_route_wins(self):
        cfg = _default_cfg()
        cfg["routes"] = [
            {"labels": ["代码"], "prompt": "code", "enable_tools": False},
        ]
        issue = {
            "id": "i-2", "name": "抓新闻脚本",
            "description_stripped": "写个脚本抓今天最新新闻", "labels": ["代码"],
        }
        ctx = resolve_context(issue, cfg)
        self.assertFalse(ctx.enable_tools)
        self.assertEqual(ctx.prompt_template, "code")

    def test_research_label_route_keeps_its_own_model(self):
        cfg = _default_cfg()
        cfg["routes"] = [
            {"labels": ["调研"], "model": "qwen3.5-4b-uncensored-hauhaucs-aggressive", "prompt": "research", "enable_tools": True},
        ]
        issue = {
            "id": "i-3", "name": "调研", "description_stripped": "查今天股价", "labels": ["调研"],
        }
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, "qwen3.5-4b-uncensored-hauhaucs-aggressive")
        self.assertTrue(ctx.enable_tools)

    def test_fallback_event_records_signal_not_full_description(self):
        cfg = _default_cfg()
        store = new_store()
        try:
            issue = {
                "id": "i-4", "name": "新闻",
                "description_stripped": "去看看今天AI有什么大事记，包含隐私细节", "labels": [],
            }
            resolve_context(issue, cfg, store=store)
            evs = store.events_by_kinds(("route_fallback",))
            self.assertEqual(len(evs), 1)
            payload = json.loads(evs[0]["payload"])
            self.assertIn("signal", payload)
            self.assertIn("enable_tools", payload)
            self.assertNotIn("隐私细节", evs[0]["payload"])
        finally:
            store.close()

    def test_no_event_when_no_signal(self):
        cfg = _default_cfg()
        store = new_store()
        try:
            issue = {
                "id": "i-5", "name": "清单",
                "description_stripped": "请整理一份通用清单，包含背景与建议。", "labels": [],
            }
            ctx = resolve_context(issue, cfg, store=store)
            self.assertFalse(ctx.enable_tools)
            self.assertEqual(store.events_by_kinds(("route_fallback",)), [])
        finally:
            store.close()


class TestRouteMaxTokens(unittest.TestCase):
    """MAX-1：research 路径（显式标签 + 时效兜底）预算覆盖，code 路线保持全局值。"""

    def test_explicit_research_route_uses_6000(self):
        cfg = _default_cfg()
        cfg["routes"] = [
            {"labels": ["调研"], "prompt": "research", "enable_tools": True, "max_tokens": 6000},
        ]
        issue = {"id": "m-1", "name": "调研", "description_stripped": "查资料", "labels": ["调研"]}
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.max_tokens, 6000)
        self.assertNotEqual(ctx.max_tokens, cfg["llm"]["max_tokens"])

    def test_realtime_fallback_uses_6000(self):
        """GROWTH-21 主场景：无标签 + 时效信号，必须走 6000 而非全局 1600。"""
        cfg = _default_cfg()
        issue = {
            "id": "m-2", "name": "大事记",
            "description_stripped": "看看今天AI有什么大事记", "labels": [],
        }
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.prompt_template, "research")
        self.assertEqual(ctx.max_tokens, cfg["agent"]["research_fallback_max_tokens"])
        self.assertEqual(ctx.max_tokens, 6000)

    def test_code_route_keeps_global_budget(self):
        cfg = _default_cfg()
        cfg["routes"] = [{"labels": ["代码"], "prompt": "code", "enable_tools": False}]
        issue = {"id": "m-3", "name": "脚本", "description_stripped": "写脚本", "labels": ["代码"]}
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.max_tokens, cfg["llm"]["max_tokens"])
        self.assertEqual(ctx.max_tokens, 1600)

    def test_invalid_fallback_budget_falls_back_to_global(self):
        """缺键 / 空串 / 非正整数 / 字符串数字 → 按口径回退全局。"""
        issue = {
            "id": "m-4", "name": "新闻",
            "description_stripped": "看看今天AI有什么大事记", "labels": [],
        }
        for value in (None, "", 0, -5, True, "abc"):
            with self.subTest(value=value):
                cfg = _default_cfg()
                cfg["agent"]["research_fallback_max_tokens"] = value
                ctx = resolve_context(issue, cfg)
                self.assertEqual(ctx.max_tokens, cfg["llm"]["max_tokens"])
        # 合法的数字字符串也应接受
        cfg = _default_cfg()
        cfg["agent"]["research_fallback_max_tokens"] = "6000"
        self.assertEqual(resolve_context(issue, cfg).max_tokens, 6000)

    def test_invalid_route_budget_falls_back_to_global(self):
        cfg = _default_cfg()
        cfg["routes"] = [
            {"labels": ["调研"], "prompt": "research", "max_tokens": 0},
        ]
        issue = {"id": "m-5", "name": "调研", "description_stripped": "查", "labels": ["调研"]}
        self.assertEqual(resolve_context(issue, cfg).max_tokens, cfg["llm"]["max_tokens"])

    def test_fallback_event_records_budget(self):
        cfg = _default_cfg()
        store = new_store()
        try:
            issue = {
                "id": "m-6", "name": "新闻",
                "description_stripped": "查今天股价", "labels": [],
            }
            resolve_context(issue, cfg, store=store)
            payload = json.loads(store.events_by_kinds(("route_fallback",))[0]["payload"])
            # 键名用 budget 避开 _safe_payload 对含 token 键的脱敏。
            self.assertEqual(payload["budget"], "6000")
        finally:
            store.close()


class TestSignalPrecision(unittest.TestCase):
    """ROUTE-1/2/3：固化 2026-12-03 只读实测 10 场景，防信号词/文本抽取回退。

    四项断言：model / prompt_template / enable_tools / max_tokens；
    误判样本额外断言 realtime_signal()==''。
    """

    def _issue(self, name="", desc="", labels=None):
        return {
            "id": "sp-1", "name": name,
            "description_stripped": desc, "labels": labels or [],
        }

    def test_01_explicit_research_label(self):
        """场景 1：显式「调研」标签 → hauhaucs / research / tools / 6000。"""
        cfg = _default_cfg()
        cfg["routes"] = [{
            "labels": ["调研"], "model": cfg["agent"]["research_fallback_model"],
            "prompt": "research", "enable_tools": True, "max_tokens": 6000,
        }]
        issue = self._issue(desc="整理资料", labels=["调研"])
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, cfg["agent"]["research_fallback_model"])
        self.assertEqual(ctx.prompt_template, "research")
        self.assertTrue(ctx.enable_tools)
        self.assertEqual(ctx.max_tokens, 6000)

    def test_02_explicit_code_label_wins_over_signal(self):
        """场景 2：显式「代码」+ 描述含时效词 → 仍 code / 1600，signal 可命中但不触发兜底。"""
        cfg = _default_cfg()
        cfg["routes"] = [{"labels": ["代码"], "prompt": "code", "enable_tools": False}]
        issue = self._issue(desc="今天最新发布的版本，写个脚本", labels=["代码"])
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, cfg["llm"]["default_model"])
        self.assertEqual(ctx.prompt_template, "code")
        self.assertFalse(ctx.enable_tools)
        self.assertEqual(ctx.max_tokens, 1600)

    def test_03_no_label_with_signal_in_description(self):
        """场景 3：无标签 + 描述含时效词 → hauhaucs / research / tools / 6000。"""
        cfg = _default_cfg()
        issue = self._issue(desc="整理今天最新的AI新闻")
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, cfg["agent"]["research_fallback_model"])
        self.assertEqual(ctx.prompt_template, "research")
        self.assertTrue(ctx.enable_tools)
        self.assertEqual(ctx.max_tokens, 6000)

    def test_04_signal_in_title_only(self):
        """场景 4（原漏判）：标题「今天的大事记」+ 描述无时效词 → 必须命中兜底。"""
        cfg = _default_cfg()
        issue = self._issue(name="今天的大事记", desc="请整理五条")
        self.assertEqual(realtime_signal(issue, cfg), "今天")
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, cfg["agent"]["research_fallback_model"])
        self.assertEqual(ctx.prompt_template, "research")
        self.assertTrue(ctx.enable_tools)
        self.assertEqual(ctx.max_tokens, 6000)

    def test_05_broad_word_release_not_a_signal(self):
        """场景 5（原误判）：「优化现有的发布流程」→ 不命中。"""
        cfg = _default_cfg()
        issue = self._issue(desc="优化现有的发布流程")
        self.assertEqual(realtime_signal(issue, cfg), "")
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, cfg["llm"]["default_model"])
        self.assertEqual(ctx.prompt_template, None)
        self.assertFalse(ctx.enable_tools)
        self.assertEqual(ctx.max_tokens, 1600)

    def test_06_broad_word_result_not_a_signal(self):
        """场景 6（原误判）：「把单元测试结果汇总成表格」→ 不命中。"""
        cfg = _default_cfg()
        issue = self._issue(desc="把单元测试结果汇总成表格")
        self.assertEqual(realtime_signal(issue, cfg), "")
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, cfg["llm"]["default_model"])
        self.assertEqual(ctx.prompt_template, None)
        self.assertFalse(ctx.enable_tools)
        self.assertEqual(ctx.max_tokens, 1600)

    def test_07_broad_word_now_not_a_signal(self):
        """场景 7（原误判）：「现在的代码结构需要重构」→ 不命中。"""
        cfg = _default_cfg()
        issue = self._issue(desc="现在的代码结构需要重构")
        self.assertEqual(realtime_signal(issue, cfg), "")
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, cfg["llm"]["default_model"])
        self.assertEqual(ctx.prompt_template, None)
        self.assertFalse(ctx.enable_tools)
        self.assertEqual(ctx.max_tokens, 1600)

    def test_08_no_signal_at_all(self):
        """场景 8：无信号词 → 默认模型 / 无模板 / 1600。"""
        cfg = _default_cfg()
        issue = self._issue(desc="请整理一份通用清单，包含背景与建议")
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, cfg["llm"]["default_model"])
        self.assertEqual(ctx.prompt_template, None)
        self.assertFalse(ctx.enable_tools)
        self.assertEqual(ctx.max_tokens, 1600)

    def test_09_uppercase_label_case_insensitive(self):
        """场景 9：标签 RESEARCH（大写）→ 与小写同行为。"""
        cfg = _default_cfg()
        cfg["routes"] = [{
            "labels": ["research"], "model": cfg["agent"]["research_fallback_model"],
            "prompt": "research", "enable_tools": True, "max_tokens": 6000,
        }]
        issue = self._issue(desc="查资料", labels=["RESEARCH"])
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, cfg["agent"]["research_fallback_model"])
        self.assertEqual(ctx.prompt_template, "research")
        self.assertTrue(ctx.enable_tools)
        self.assertEqual(ctx.max_tokens, 6000)

    def test_10_multi_label_first_route_wins(self):
        """场景 10：多标签按 routes 顺序命中第一条。"""
        cfg = _default_cfg()
        cfg["routes"] = [
            {"labels": ["调研"], "model": "research-model", "prompt": "research",
             "enable_tools": True, "max_tokens": 6000},
            {"labels": ["代码"], "model": "code-model", "prompt": "code",
             "enable_tools": False},
        ]
        issue = self._issue(desc="查资料", labels=["代码", "调研"])
        ctx = resolve_context(issue, cfg)
        self.assertEqual(ctx.model, "research-model")
        self.assertEqual(ctx.prompt_template, "research")
        self.assertTrue(ctx.enable_tools)
        self.assertEqual(ctx.max_tokens, 6000)

    def test_11_default_pattern_table_has_11_strong_signals(self):
        """A1：默认词表 11 项、不含三个宽泛词。"""
        self.assertEqual(len(DEFAULT_RESEARCH_FALLBACK_PATTERNS), 11)
        for broad in ("现在", "发布", "结果"):
            self.assertNotIn(broad, DEFAULT_RESEARCH_FALLBACK_PATTERNS)

    def test_12_combined_regex_configurable(self):
        """宽泛词可按需用组合正则覆盖（不进默认表）。"""
        cfg = _default_cfg()
        cfg["agent"]["research_fallback_patterns"] = [r"(今天|今日)[^。\n]{0,10}发布"]
        issue = self._issue(desc="今天最新发布的产品")
        self.assertEqual(realtime_signal(issue, cfg), r"(今天|今日)[^。\n]{0,10}发布")
        issue2 = self._issue(desc="优化现有的发布流程")
        self.assertEqual(realtime_signal(issue2, cfg), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
