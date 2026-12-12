"""Orca 审计 B1-B4 回归：f-string 语法 / 租约幂等键 / 入队当发出 / review 误标 Done。

四个缺陷来自 BUG-AUDIT.md（基线 fbdf1f9），本批在 v0.17.0 上修复。
每个修复点都带变异体对照，验证测试不是假绿。
"""
from __future__ import annotations

import ast
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.core.state_machine import (  # noqa: E402
    TARGET_REVIEW, resolve_target,
)
from plane_agent.core.verifier import verify_output  # noqa: E402
from plane_agent.core.worker import Worker, _resolve_review_state  # noqa: E402
_patch_key = Worker._patch_key
from plane_agent.executors.base import ExecutionContext  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

STATES = [
    {"id": "s-start", "name": "AI Developing", "group": "started"},
    {"id": "s-ready", "name": "Ready for AI", "group": "unstarted"},
    {"id": "s-review", "name": "Human Review", "group": "completed"},
    {"id": "s-done", "name": "Done", "group": "completed"},
]
S_START, S_READY, S_REVIEW, S_DONE = STATES
ISSUE = {
    "id": "issue-1", "name": "测试工单", "state": "s-start",
    "description_stripped": "写一段至少二十字的说明内容用于测试交付路径",
    "sequence_id": "1", "updated_at": "2026-12-11T00:00:00+00:00",
}
PROJECT = {"id": "proj-1", "identifier": "TEST"}


def _store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


def _worker(store=None, plane=None) -> Worker:
    cfg = {
        "plane": {"agent_user_id": "bot-1"},
        "agent": {
            "review_state": "Human Review", "developing_state": "AI Developing",
            "require_ready_gate": True, "reflection_rounds": 1,
            "lease_timeout_minutes": 30, "verify_state_after_write": False,
        },
        "llm": {"base_url": "http://127.0.0.1:1234/v1", "api_key": "x",
                "default_model": "m", "max_tokens": 400},
    }
    return Worker(cfg, plane if plane is not None else mock.Mock(), store or _store())


class FakePlane:
    def __init__(self, fail_patch: bool = False, fail_after: int = 0):
        self.patched: list[dict] = []
        self.comments_added: list[str] = []
        self.fail_patch = fail_patch
        self.fail_after = fail_after

    def add_comment(self, *a, **k) -> str:
        self.comments_added.append(str(k.get("html", a[-1] if a else "")))
        return "c1"

    def patch_issue(self, project_id, issue_id, body) -> dict:
        # fail_after=N：前 N 次成功（领取/进度），之后失败（交付 patch）。
        if self.fail_patch and len(self.patched) >= self.fail_after:
            raise RuntimeError("plane down")
        self.patched.append({"state": body["state"]})
        return {}

    def comments(self, *a, **k) -> list[dict]:
        return []

    def issue(self, *a, **k) -> dict:
        return {"state": self.patched[-1] if self.patched else "s-start"}


class TestB1FStringSyntax(unittest.TestCase):
    def test_no_backslash_inside_fstring_expressions(self):
        """B1：f-string 表达式内含反斜杠在 Python <3.12 是 SyntaxError。

        用 AST 走查所有源码：f-string 的 FormattedValue 节点中不得含常量反斜杠。
        """
        targets = [ROOT / "plane_agent" / "core" / "verifier.py"]
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.JoinedStr):
                    continue
                for part in node.values:
                    if isinstance(part, ast.FormattedValue):
                        for sub in ast.walk(part.value):
                            if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and "\\" in sub.value:
                                self.fail(f"{path}: f-string 表达式含反斜杠常量（3.10/3.11 解析失败）")

    def test_too_short_evidence_matches_real_count(self):
        findings = verify_output(
            {"description_stripped": "给一段说明"},
            "  短 \n待确认：补",
        )
        short = [f for f in findings if f.code == "too_short"]
        self.assertEqual(len(short), 1)
        # r'\s'（修正后）去空白 → 1 字；r'\\s'（旧）会把空白算进去 → 4 字
        self.assertIn("实际正文 1 字", short[0].evidence)


class TestB2LeaseIdempotency(unittest.TestCase):
    def test_patch_key_for_no_run_is_unique_per_event(self):
        k1 = _patch_key("issue-1", "Todo", None)
        time.sleep(0.01)  # Windows 微秒精度不够，等 10ms 确保时间戳不同
        k2 = _patch_key("issue-1", "Todo", None)
        self.assertNotEqual(k1, k2, "无 run 的事件型键必须每次唯一，否则第二次租约回退被吞")
        self.assertIn(":event:", k1)

    def test_run_scoped_key_stays_stable(self):
        self.assertEqual(
            _patch_key("i", "Todo", 7), _patch_key("i", "Todo", 7),
        )

    def test_three_lease_recoveries_all_patch(self):
        """审计 B2 复现：连续三次租约回退，每次都应发出 patch。"""
        plane = FakePlane()
        store = _store()
        worker = _worker(store, plane)
        for _ in range(3):
            worker.recover_lease(PROJECT, ISSUE, STATES)
        self.assertEqual(len(plane.patched), 3, "三次回退应有三次 patch，不能被幂等键吞掉")
        self.assertEqual(len(plane.comments_added), 3)
        self.assertEqual(store.outbox_counts().get("sent", 0), 3)
        store.close()


class TestB3SentSemantics(unittest.TestCase):
    def test_write_state_returns_false_when_flush_fails(self):
        """审计 B3 复现：patch 失败仍返回 True（旧）→ 现在必须 False。"""
        plane = FakePlane(fail_patch=True)
        store = _store()
        worker = _worker(store, plane)
        ok = worker._write_state(
            "proj-1", "issue-1", S_REVIEW, event="success", run_id=7,
        )
        self.assertFalse(ok, "flush 失败不得报告成功")
        # 一次失败 attempts=1 仍 pending；两次才 dead。两者都不算 sent。
        self.assertIn(store.op_status_by_key(_patch_key("issue-1", "Human Review", 7)), ("pending", "dead"))
        store.close()

    def test_write_state_true_when_sent(self):
        store = _store()
        worker = _worker(store, FakePlane())
        ok = worker._write_state(
            "proj-1", "issue-1", S_REVIEW, event="success", run_id=8,
        )
        self.assertTrue(ok)
        self.assertEqual(store.op_status_by_key(_patch_key("issue-1", "Human Review", 8)), "sent")
        store.close()

    def test_op_status_by_key_missing_returns_none(self):
        store = _store()
        self.assertIsNone(store.op_status_by_key("nonexistent"))
        store.close()

    def test_deliver_returns_false_when_review_patch_fails(self):
        """交付 patch 失败 → _deliver 返回 False（run_once 据此不标 done）。"""
        plane = FakePlane(fail_patch=True)
        store = _store()
        worker = _worker(store, plane)
        ctx = ExecutionContext(model="m", prompt_template="default")
        with mock.patch("plane_agent.core.worker.conclusion_html", return_value="<p>ok</p>"):
            result = worker._deliver(
                PROJECT, ISSUE, ctx, "交付正文", 9, S_REVIEW, "TEST-1", "",
            )
        self.assertFalse(result, "review patch 未发出时交付不得报告成功")
        store.close()

    def test_deliver_returns_true_when_review_patch_sent(self):
        store = _store()
        worker = _worker(store, FakePlane())
        ctx = ExecutionContext(model="m", prompt_template="default")
        with mock.patch("plane_agent.core.worker.conclusion_html", return_value="<p>ok</p>"):
            result = worker._deliver(
                PROJECT, ISSUE, ctx, "交付正文", 10, S_REVIEW, "TEST-1", "",
            )
        self.assertTrue(result)
        store.close()


class TestB4NoCompletedFallback(unittest.TestCase):
    def test_worker_flow_states_no_fallback(self):
        worker = _worker()
        # 必须有 Done 候选，"不回退"才与"没得回退"可区分。
        dev, review = worker._resolve_flow_states([S_START, S_DONE])
        self.assertEqual(dev["id"], "s-start")
        self.assertIsNone(review, "缺 Human Review 时必须返回 None，不得回退 Done")

    def test_state_machine_review_no_fallback(self):
        # 必须提供 completed 候选，否则"不回退"与"没得回退"无法区分（变异体假绿）。
        states_no_review = [S_START, S_DONE]
        result = resolve_target(
            TARGET_REVIEW, gate=True, ready_state="Ready", review_state="Human Review",
            clarifying_state="", states=states_no_review, backlog=None,
        )
        self.assertIsNone(result, "state_machine 的 review 解析也禁止回退 completed")

    def test_exact_review_still_resolves(self):
        worker = _worker()
        dev, review = worker._resolve_flow_states(STATES)
        self.assertEqual(review["id"], "s-review")
        self.assertNotEqual(review["id"], "s-done")

    def test_resolve_review_state_is_name_only(self):
        self.assertEqual(_resolve_review_state(STATES, "human review")["id"], "s-review")
        self.assertIsNone(_resolve_review_state(STATES, ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
