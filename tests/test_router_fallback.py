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


if __name__ == "__main__":
    unittest.main(verbosity=2)
