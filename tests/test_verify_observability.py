"""B-1/B-3 回归：verify 事件可观测字段 + 代码路由预算。

B-1 背景：真机 15/15 条 verify 事件 codes=[]，离线复现同一工单却能判出
两条 finding。根因是 v0.16.0 判据未部署，但当时无法从事件本身判断
「判据为什么没命中」——本测试锁定可观测字段走 log_verify 同一出口。
B-3：代码路由 1600 预算物理性写不完「10 关」类产出，显式设 6000；
全局 llm.max_tokens 保持不变，调研/云端路由不受影响。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.config import _default_cfg  # noqa: E402
from plane_agent.core.router import parse_routes  # noqa: E402
from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.core.verifier import (  # noqa: E402
    verify_observability, verify_output,
)
from plane_agent.core.worker import Worker  # noqa: E402
from plane_agent.executors.base import ExecutionContext  # noqa: E402
ROOT = Path(__file__).resolve().parents[1]

SNAKE_ISSUE = {
    "id": "f02620bf-db9c-45cd-86ba-a5c2269cb314",
    "name": "做一个贪吃蛇小游戏",
    "description_stripped": "",
    "description_html": (
        "<p>做一个网页版贪吃蛇小游戏，要求有10关，要创新，最好是3d的。</p>"
    ),
}
TRUNCATED_HTML = (
    "<!DOCTYPE html>\n<html lang=\"zh\">\n<head><title>3D贪吃蛇</title></head>\n"
    "<body><canvas id=\"game\"></canvas>\n"
    "- 第1关：基础移动\n- 第2关：加速模式\n- 第3关：障碍躲避\n"
    "- 第4关：迷宫地图\n- 第5关：BOSS关卡\n待确认：剩余关卡实现"
)
FULL_ANSWER = (
    "第1页 述职总览：过去阶段聚焦本地项目管理与自动化执行。"
    "第2页 工作总结：完成本地模型执行链路、可靠性治理与多轮验收。"
    "第3页 后续规划：补齐显式授权识别、弃答修正路径、评测集回归。"
    "第4页 落地指标：首次通过率、返工率、人工介入率、误弃答率。"
)


def _worker(store) -> Worker:
    cfg = {
        "plane": {"agent_user_id": "bot-1"},
        "agent": {"reflection_rounds": 1, "reflection_min_findings": 1},
        "llm": {
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key": "lm-studio",
            "default_model": "local-model",
            "max_tokens": 400,
        },
    }
    return Worker(cfg, mock.Mock(), store)


def _verify_payloads(store) -> dict:
    calls = [c for c in store.log_event.call_args_list if c.args and c.args[0] == "verify"]
    return {c.kwargs["payload"]["stage"]: c.kwargs["payload"] for c in calls}


class TestVerifyObservability(unittest.TestCase):
    """判据量单一来源：可观测字段与 verify_output 消费同一份计算。"""

    def test_snake_issue_fields_match_real_description(self):
        obs = verify_observability(SNAKE_ISSUE, TRUNCATED_HTML)
        self.assertEqual(obs["expected_count"], 10)
        self.assertEqual(obs["actual_items"], 5)
        # 该样本是 HTML 烂尾（有 <html> 无 </html>），不含 ``` 围栏；
        # has_fence 单独用围栏样本验证，两者不混为一谈。
        self.assertFalse(obs["has_fence"])
        self.assertTrue(obs["has_pending"])
        self.assertEqual(obs["output_head"], TRUNCATED_HTML[:200])
        self.assertEqual(obs["output_len"], len(TRUNCATED_HTML))

    def test_fence_sample_is_detected(self):
        obs = verify_observability(
            {"description_stripped": "写一段脚本"},
            "```python\nprint('hello')\n",
        )
        self.assertTrue(obs["has_fence"])

    def test_natural_language_output_has_no_fence_or_expected_count(self):
        obs = verify_observability(
            {"description_stripped": "讲一下脚本怎么用"}, FULL_ANSWER,
        )
        self.assertFalse(obs["has_fence"])
        self.assertIsNone(obs["expected_count"])
        # 列表项正则只认「第X项/条/点」与行首符号，「第X页」不计入——
        # 这是既有口径，避免把分页叙述误当成验收条目。
        self.assertEqual(obs["actual_items"], 0)

    def test_missing_item_evidence_uses_same_expected_count(self):
        findings = verify_output(SNAKE_ISSUE, TRUNCATED_HTML)
        obs = verify_observability(SNAKE_ISSUE, TRUNCATED_HTML)
        missing = [f for f in findings if f.code == "missing_item"]
        self.assertEqual(len(missing), 1)
        self.assertIn(f"期望 {obs['expected_count']} 条", missing[0].evidence)
        self.assertIn(f"实际 {obs['actual_items']} 条", missing[0].evidence)


class TestVerifyEventFields(unittest.TestCase):
    """字段必须走 log_verify 同一出口，且二次校验记录 revised。"""

    REQUIRED = (
        "output_len", "output_head", "expected_count",
        "actual_items", "has_fence", "has_pending",
    )

    def test_initial_event_carries_all_fields(self):
        store = mock.Mock()
        with mock.patch("plane_agent.models.providers.chat",
                        return_value={"choices": [{"message": {"content": FULL_ANSWER}}]}):
            _worker(store)._reflection_loop(
                SNAKE_ISSUE, TRUNCATED_HTML, ExecutionContext(), 1, "pv",
            )
        initial = _verify_payloads(store)["initial"]
        for key in self.REQUIRED:
            self.assertIn(key, initial, f"verify 事件缺少可观测字段 {key}")
        self.assertEqual(initial["expected_count"], 10)
        self.assertEqual(initial["actual_items"], 5)
        self.assertEqual(initial["output_head"], TRUNCATED_HTML[:200])

    def test_after_reflection_records_revised_not_original_output(self):
        """变异体：把 observed_output 去掉后，此用例必须变红。"""
        store = mock.Mock()
        revised = "- 第1关：" + "完成实现与验证。" * 12
        with mock.patch("plane_agent.models.providers.chat",
                        return_value={"choices": [{"message": {"content": revised}}]}):
            _worker(store)._reflection_loop(
                SNAKE_ISSUE, TRUNCATED_HTML, ExecutionContext(), 1, "pv",
            )
        stages = _verify_payloads(store)
        self.assertIn("after_reflection", stages)
        self.assertEqual(stages["after_reflection"]["output_head"], revised[:200])
        self.assertEqual(stages["initial"]["output_head"], TRUNCATED_HTML[:200])
        self.assertNotEqual(
            stages["after_reflection"]["output_head"],
            stages["initial"]["output_head"],
        )

    def test_real_store_roundtrip_fields_survive_sanitization(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "agent.db")
            worker = _worker(store)
            with mock.patch("plane_agent.models.providers.chat",
                            return_value={"choices": [{"message": {"content": FULL_ANSWER}}]}):
                worker._reflection_loop(
                    SNAKE_ISSUE, TRUNCATED_HTML, ExecutionContext(), 1, "pv",
                )
            row = store._conn.execute(
                "SELECT payload FROM events WHERE kind='verify' ORDER BY id LIMIT 1"
            ).fetchone()
            payload = json.loads(row[0])
            for key in self.REQUIRED:
                self.assertIn(key, payload, f"回读后字段丢失: {key}")
            self.assertEqual(payload["expected_count"], "10")
            self.assertEqual(payload["actual_items"], "5")
            self.assertEqual(payload["output_head"], TRUNCATED_HTML[:200])
            store.close()


class TestCodeRouteBudget(unittest.TestCase):
    _ROUTES_CFG = {
        "routes": [
            {"labels": ["调研", "research"], "max_tokens": 6000},
            {"labels": ["代码", "code", "coding"], "max_tokens": 6000},
        ],
    }

    def test_code_route_resolves_to_6000(self):
        routes = [r for r in parse_routes(self._ROUTES_CFG) if "代码" in (r.labels or [])]
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0].max_tokens, 6000)

    def test_global_default_stays_1600(self):
        self.assertEqual(int(_default_cfg()["llm"]["max_tokens"]), 1600)

    def test_research_route_unchanged(self):
        routes = [r for r in parse_routes(self._ROUTES_CFG) if "调研" in (r.labels or [])]
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0].max_tokens, 6000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
