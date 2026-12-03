"""SM 端到端验收（清单 §2）：同一工单 5 种失败各一次都能自愈，最终推 Human Review。

这是根治性验收，不逐 patch 打勾：
1. 执行异常（executor 抛错）
2. 自由格式弃答
3. 产出过短（<20 字）
4. 校验失败（verify finding 未通过）
5. 租约超时（处理中超时）

每种失败后状态都回到可领取态（gate=True → Ready for AI），不依赖人工改
updated_at 即可下一轮重领；最终成功一轮推到 Human Review。

跑法：python -m unittest tests.test_state_machine_e2e -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1])) if False else None

from plane_agent.core.state import StateStore  # noqa: E402
from tests.eval_agent import (  # noqa: E402
    EvalPlane, FakeExecutor, PROJECT, STATES, make_worker, stop_patchers,
)

DESC_OK = "请整理五条项目记录，每条一句话说明要点，内容要完整详实。"
OUT_OK = (
    "- 第一条：申请环节由发起人填写事由与预算。\n"
    "- 第二条：复核环节由部门负责人确认必要性。\n"
    "- 第三条：审批环节由分管领导签字生效。\n"
    "- 第四条：执行环节由项目组按计划推进。\n"
    "- 第五条：归档环节由管理员留存全部记录。"
)
FREE_DESC = "这个述职 PPT 你自由发挥就行，不限制格式和风格，要务实落地。"
ABSTENTION_OUT = "待确认：请补充说明你想演示的重点内容，我再生成 PPT。"


def make_issue(desc=DESC_OK, *, state="st-ready", updated="2026-12-03T04:00:00+00:00") -> dict:
    return {
        "id": "issue-sm-e2e", "name": "端到端状态机测试",
        "description": desc, "description_html": f"<p>{desc}</p>",
        "description_stripped": desc, "sequence_id": 21,
        "state": state, "assignees": ["bot-1"], "updated_at": updated,
    }


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


def run_one(plane, store, executor, *, max_retries=5):
    worker = make_worker(plane, store, executor)
    worker.agent_cfg["max_fail_retries"] = max_retries
    try:
        worker.run_once()
    finally:
        stop_patchers(worker)


class TestEndToEndSelfHealing(unittest.TestCase):
    def _assert_recoverable(self, issue, store, label, *, lease=False):
        self.assertEqual(issue["state"], "st-ready", f"{label}：失败后未回可领取态")
        row = store.get_issue(issue["id"])
        if lease:
            # 租约自愈刻意 delete_issue 清本地标记，成为干净新工单（无 done 去重拦截）。
            self.assertIsNone(row, f"{label}：租约自愈应清空本地去重标记")
        else:
            self.assertIn(row["done"], (0,), f"{label}：done 应为 0（可重领）")

    def test_failure_1_exception_then_success(self):
        issue = make_issue()
        plane, store = EvalPlane(issue), new_store()
        ex1 = FakeExecutor("", error="connection failed")
        run_one(plane, store, ex1)
        self._assert_recoverable(issue, store, "异常")
        run_one(plane, store, FakeExecutor(OUT_OK))
        self.assertEqual(issue["state"], "st-review")
        self.assertEqual(store.get_issue(issue["id"])["fail_count"], 0)

    def test_failure_2_free_format_abstention_then_success(self):
        issue = make_issue(FREE_DESC)
        plane, store = EvalPlane(issue), new_store()
        ex1 = FakeExecutor(ABSTENTION_OUT)
        run_one(plane, store, ex1)
        self._assert_recoverable(issue, store, "弃答")
        run_one(plane, store, FakeExecutor(OUT_OK))
        self.assertEqual(issue["state"], "st-review")

    def test_failure_3_too_short_then_success(self):
        issue = make_issue()
        plane, store = EvalPlane(issue), new_store()
        run_one(plane, store, FakeExecutor("好的"))
        self._assert_recoverable(issue, store, "过短")
        run_one(plane, store, FakeExecutor(OUT_OK))
        self.assertEqual(issue["state"], "st-review")

    def test_failure_4_verification_failed_then_success(self):
        # 描述要求五条，产出只给一条 → missing_item finding → reflection 后仍失败。
        issue = make_issue()
        plane, store = EvalPlane(issue), new_store()
        run_one(plane, store, FakeExecutor("- 只有一条：内容不完整。"))
        self._assert_recoverable(issue, store, "校验失败")
        run_one(plane, store, FakeExecutor(OUT_OK))
        self.assertEqual(issue["state"], "st-review")

    def test_failure_5_lease_expired_then_success(self):
        # 处理中状态 + updated_at 过老 → 租约超时 → 回可领取态 → 下一轮重跑。
        old = "2026-12-01T00:00:00+00:00"
        issue = make_issue(state="st-dev", updated=old)
        plane, store = EvalPlane(issue), new_store()
        worker = make_worker(plane, store, FakeExecutor(OUT_OK))
        worker.agent_cfg["lease_timeout_minutes"] = 1
        worker.lease_timeout_min = 1
        try:
            worker.run_once()  # 本轮只做租约自愈，不执行
        finally:
            stop_patchers(worker)
        self._assert_recoverable(issue, store, "租约超时", lease=True)
        run_one(plane, store, FakeExecutor(OUT_OK))
        self.assertEqual(issue["state"], "st-review")

    def test_five_failures_in_sequence_self_heal_to_review(self):
        """同一工单连续 5 种失败各一次，最后成功——根治口径的核心场景。"""
        issue = make_issue(FREE_DESC)
        plane, store = EvalPlane(issue), new_store()
        executions = [
            ("异常", FakeExecutor("", error="boom")),
            ("弃答", FakeExecutor(ABSTENTION_OUT)),
            ("过短", FakeExecutor("好的")),
            ("校验失败", FakeExecutor("- 只有一条，内容不完整。")),
        ]
        for label, ex in executions:
            run_one(plane, store, ex)
            self._assert_recoverable(issue, store, label)
        # 租约超时：把状态设为 developing 并让 updated_at 变老，单独一轮自愈
        issue["state"] = "st-dev"
        issue["updated_at"] = "2026-12-01T00:00:00+00:00"
        worker = make_worker(plane, store, FakeExecutor(OUT_OK))
        worker.agent_cfg["lease_timeout_minutes"] = 1
        worker.lease_timeout_min = 1
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self._assert_recoverable(issue, store, "租约超时", lease=True)
        # 最终成功
        issue["updated_at"] = "2026-12-03T04:00:00+00:00"
        run_one(plane, store, FakeExecutor(OUT_OK))
        self.assertEqual(issue["state"], "st-review")


if __name__ == "__main__":
    unittest.main()
