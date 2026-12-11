"""L2 DoD 端到端测试：Ready for AI 定义承诺 / Human Review 核验承诺。

对应验收标准：
- 1：信息完整工单开启开关跑一轮 → 工单出现 ≥3 条可观察 DoD（每条写明证据）；
- 2：一句话工单 → 不产出 DoD，进 Clarifying 并列 ≥2 项具体缺口；
- 3：执行方缺一条证据 → 结论退回，理由精确指向缺失条目编号；
- 4：人手工改 DoD → 下一轮按新 DoD 核验，同一进程不重启；
- 6：开关关闭 → 行为与改动前一致（执行器被调用、状态照旧进 Human Review）。

跑法：python -m unittest tests.test_dod_worker -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core import dod  # noqa: E402
from plane_agent.core.state import StateStore  # noqa: E402
from tests.eval_agent import (  # noqa: E402
    EvalPlane, FakeExecutor, PROJECT, make_worker, stop_patchers,
)

DOD_STATES = [
    {"id": "st-ready", "name": "Ready for AI", "group": "unstarted"},
    {"id": "st-dev", "name": "AI Developing", "group": "started"},
    {"id": "st-review", "name": "Human Review", "group": "started"},
    {"id": "st-backlog", "name": "Backlog", "group": "backlog"},
    {"id": "st-clarifying", "name": "Clarifying", "group": "backlog"},
    {"id": "st-done", "name": "Done", "group": "completed"},
]

COMPLETE_DESC = (
    "给产品团队做一份 2026 年 Q1 竞品对比报告，面向产品经理和销售。"
    "要求覆盖 3 个竞品（A/B/C），包含定价、核心功能、目标客户三个维度，"
    "输出 Markdown 文件并附来源链接。验收标准：至少 3 个竞品 x 3 个维度；"
    "每条结论有来源链接；交付文件可打开。不包含代码实现与非目标客户的调研。"
)
SHORT_DESC = "帮我做一个用户登录功能。"

# 开关关闭对照用：满足工单"3 个竞品 × 3 维度 + 来源链接"要求的交付正文。
PASSING_OUTPUT = (
    "1. 竞品 A：定价 100 元，核心功能是报表，目标客户是大客户。来源：https://example.com/a\n"
    "2. 竞品 B：定价 200 元，核心功能是自动化，目标客户是中小企业。来源：https://example.com/b\n"
    "3. 竞品 C：定价 300 元，核心功能是集成，目标客户是开发者。来源：https://example.com/c"
)


class DodPlane(EvalPlane):
    """可编辑评论的 Plane 替身：add/edit/comments 走同一份内存存储。"""

    def __init__(self, issue: dict) -> None:
        super().__init__(issue)
        self._stored: list[dict] = []
        self._next = 0

    def states(self, project_id):
        return DOD_STATES

    def add_comment(self, project_id, issue_id, html, parent=None):
        self._next += 1
        cid = f"c-{self._next}"
        self._stored.append({
            "id": cid,
            "comment_html": html,
            "created_at": f"2026-12-01T00:00:{self._next:02d}Z",
        })
        self.comments_added.append(html)
        return cid

    def edit_comment(self, project_id, issue_id, comment_id, html):
        for comment in self._stored:
            if comment["id"] == comment_id:
                comment["comment_html"] = html
                return
        raise AssertionError(f"comment {comment_id} not found")

    def comments(self, project_id, issue_id):
        return [dict(c) for c in self._stored]


def make_issue(state: str, desc: str) -> dict:
    return {
        "id": "issue-dod-1",
        "name": "竞品对比调研" if desc == COMPLETE_DESC else "登录功能",
        "description_html": f"<p>{desc}</p>",
        "description_stripped": desc,
        "sequence_id": 9,
        "state": state,
        "assignees": ["bot-1"],
        "updated_at": "2026-12-08T04:00:00+00:00",
    }


def new_store() -> StateStore:
    return StateStore(Path(tempfile.mkdtemp()) / "agent.db")


def make_dod_worker(plane, store, executor=None, enabled=True):
    worker = make_worker(plane, store, executor or FakeExecutor("不应被调用"))
    worker.dod_enabled = enabled
    worker.agent_cfg["dod_enabled"] = enabled
    worker.agent_cfg["dod_use_model"] = False  # 离线测试：纯规则候选，不碰网络
    # 离线测试不跑模型修正轮，避免误连本地 LLM 端点
    worker.agent_cfg["reflection_rounds"] = 0
    return worker


def run_once(worker) -> None:
    try:
        worker.run_once()
    finally:
        stop_patchers(worker)


def dod_comments(plane: DodPlane) -> list[str]:
    return [h for h in plane.comments_added if dod.DOD_MARKER in h]


def comments_with(plane: DodPlane, needle: str) -> list[str]:
    return [h for h in plane.comments_added if needle in h]


class TestDefineDod(unittest.TestCase):
    def test_complete_issue_gets_observable_dod(self):
        """验收标准 1：完整工单 → ≥3 条可观察 DoD，每条写明证据。"""
        issue = make_issue("st-ready", COMPLETE_DESC)
        plane = DodPlane(issue)
        store = new_store()
        executor = FakeExecutor("执行器不该在 DoD 定义阶段被调用")
        worker = make_dod_worker(plane, store, executor)
        run_once(worker)

        self.assertEqual(executor.calls, 0, "开启 DoD 后 Ready for AI 不应执行正文")
        self.assertEqual(issue["state"], "st-ready", "只定义承诺，不改状态")
        found = dod_comments(plane)
        self.assertEqual(len(found), 1)

        items = dod.parse_dod_html(found[0])
        self.assertGreaterEqual(len(items), 3)
        self.assertTrue(any(it.kind == "boundary" for it in items), "必须含边界/非目标条目")
        for item in items:
            self.assertTrue(item.evidence, f"缺少证据说明：{item.text}")
            self.assertTrue(dod.is_observable(item), item.text)
        self.assertIn("证据", found[0])

        row = store.get_dod(issue["id"])
        self.assertEqual(row["status"], "generated")
        self.assertEqual(len(row["items"]), len(items))

    def test_second_round_does_not_duplicate_dod(self):
        issue = make_issue("st-ready", COMPLETE_DESC)
        plane = DodPlane(issue)
        store = new_store()
        worker = make_dod_worker(plane, store)
        run_once(worker)
        # 第二轮复用同一 worker（不重启），DoD 评论不应重复
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(len(dod_comments(plane)), 1)

    def test_one_sentence_issue_goes_clarifying_with_specific_gaps(self):
        """验收标准 2：一句话工单 → 无 DoD，进 Clarifying，≥2 项具体缺口。"""
        issue = make_issue("st-ready", SHORT_DESC)
        plane = DodPlane(issue)
        store = new_store()
        worker = make_dod_worker(plane, store)
        run_once(worker)

        self.assertEqual(dod_comments(plane), [], "信息不足不得产出 DoD")
        self.assertEqual(issue["state"], "st-clarifying")

        row = store.get_dod(issue["id"])
        self.assertEqual(row["status"], "clarifying")
        self.assertGreaterEqual(len(row["gaps"]), 2)
        self.assertNotIn("信息不足", "".join(row["gaps"]))
        joined = "\n".join(row["gaps"])
        self.assertIn("目标用户", joined)
        self.assertIn("交付物形态", joined)

        clarify = comments_with(plane, "先补点信息再定验收标准")
        self.assertEqual(len(clarify), 1)
        self.assertGreaterEqual(clarify[0].count("<li>"), 2)

    def test_vague_model_candidates_do_not_leak(self):
        """验收标准 5 的端到端面：规则候选全部可观察，无空洞表述。"""
        issue = make_issue("st-ready", COMPLETE_DESC)
        plane = DodPlane(issue)
        store = new_store()
        worker = make_dod_worker(plane, store)
        run_once(worker)
        text = "\n".join(dod_comments(plane))
        for vague in ("体验良好", "功能完善", "稳定可靠"):
            self.assertNotIn(vague, text)


class TestVerifyDod(unittest.TestCase):
    def _seed_dod(self, plane: DodPlane, issue: dict, n: int = 4):
        items = [
            dod.DodItem("交付竞品对比报告", "报告文件链接或附件"),
            dod.DodItem("交付内容通过机器校验", "测试输出与返回码"),
            dod.DodItem("不交付范围外内容", "变更清单或 diff 对照"),
            dod.DodItem("关键结论可溯源", "报告中的来源链接"),
        ][:n]
        cid = plane.add_comment(PROJECT["id"], issue["id"], dod.render_dod(items))
        return cid, items

    def test_missing_one_item_rejects_with_exact_reference(self):
        """验收标准 3：缺一条证据 → 退回，理由精确指向第 3 条。"""
        issue = make_issue("st-review", COMPLETE_DESC)
        plane = DodPlane(issue)
        store = new_store()
        self._seed_dod(plane, issue)
        # 只给 1、2、4 条证据，故意缺第 3 条
        for line in (
            "DoD 1：竞品对比报告 https://example.com/report.md",
            "DoD 2：pytest 输出 12 passed，返回码 0",
            "DoD 4：报告每条结论附来源 https://example.com/src",
        ):
            plane.add_comment(PROJECT["id"], issue["id"], f"<p>{line}</p>")

        worker = make_dod_worker(plane, store)
        run_once(worker)

        verdicts = comments_with(plane, "核验结论：退回")
        self.assertEqual(len(verdicts), 1)
        self.assertIn("第 3 条", verdicts[0])
        self.assertIn("范围外", verdicts[0])
        self.assertEqual(issue["state"], "st-ready", "退回目标复用既有 retry 目标")
        row = store.get_dod(issue["id"])
        self.assertEqual(row["last_result"], "reject")
        self.assertEqual(row["last_missing"], [3])
        self.assertEqual(comments_with(plane, "核验结论：通过"), [])

    def test_pass_keeps_human_review_and_never_done(self):
        issue = make_issue("st-review", COMPLETE_DESC)
        plane = DodPlane(issue)
        store = new_store()
        self._seed_dod(plane, issue)
        for i in (1, 2, 3, 4):
            plane.add_comment(
                PROJECT["id"], issue["id"],
                f"<p>DoD {i}：交付材料 https://example.com/evidence-{i}</p>",
            )
        worker = make_dod_worker(plane, store)
        run_once(worker)

        self.assertEqual(issue["state"], "st-review", "通过也只能停在 Human Review")
        self.assertEqual(len(comments_with(plane, "核验结论：通过")), 1)
        self.assertEqual(comments_with(plane, "核验结论：退回"), [])
        self.assertFalse(
            any(p.get("state") == "st-done" for p in plane.patches),
            "agent 不得自行把工单标 Done",
        )

    def test_human_edited_dod_takes_effect_without_restart(self):
        """验收标准 4：人改 DoD 后，下一轮同一进程按新 DoD 核验。"""
        issue = make_issue("st-ready", COMPLETE_DESC)
        plane = DodPlane(issue)
        store = new_store()
        worker = make_dod_worker(plane, store)
        run_once(worker)  # 生成 DoD
        items = dod.parse_dod_html(dod_comments(plane)[0])
        self.assertGreaterEqual(len(items), 3)

        # 执行方交付证据（覆盖现有条目），进入 Human Review 核验
        issue["state"] = "st-review"
        for i, _ in enumerate(items, 1):
            plane.add_comment(
                PROJECT["id"], issue["id"],
                f"<p>DoD {i}：交付材料 https://example.com/e-{i}</p>",
            )
        try:
            worker.run_once()
        finally:
            pass  # 同一 worker 继续用，不重启
        self.assertEqual(len(comments_with(plane, "核验结论：通过")), 1)

        # 人工在 Plane 评论里追加一条新 DoD（执行方没有对应证据）
        edited = items + [dod.DodItem("提供性能压测报告", "压测报告文件链接")]
        new_index = len(edited)
        dod_id = plane._stored[0]["id"]
        plane.edit_comment(PROJECT["id"], issue["id"], dod_id, dod.render_dod(edited))

        # 同一进程下一轮：必须按新 DoD 发现新增条目缺证据
        try:
            worker.run_once()
        finally:
            stop_patchers(worker)
        verdicts = comments_with(plane, "核验结论：退回")
        self.assertEqual(len(verdicts), 1)
        self.assertIn(f"第 {new_index} 条", verdicts[0])
        self.assertIn("压测报告", verdicts[0])
        self.assertEqual(issue["state"], "st-ready")

    def test_repeat_verdict_is_not_posted_twice(self):
        issue = make_issue("st-review", COMPLETE_DESC)
        plane = DodPlane(issue)
        store = new_store()
        self._seed_dod(plane, issue)
        for i in (1, 2, 3, 4):
            plane.add_comment(
                PROJECT["id"], issue["id"],
                f"<p>DoD {i}：交付材料 https://example.com/e-{i}</p>",
            )
        worker = make_dod_worker(plane, store)
        try:
            worker.run_once()
            worker.run_once()
        finally:
            stop_patchers(worker)
        self.assertEqual(len(comments_with(plane, "核验结论：通过")), 1)


class TestSwitchOff(unittest.TestCase):
    def test_feature_off_keeps_existing_behavior(self):
        """验收标准 6：开关关闭 → 执行器照常执行、状态进 Human Review、无 DoD。"""
        issue = make_issue("st-ready", COMPLETE_DESC)
        plane = DodPlane(issue)
        store = new_store()
        executor = FakeExecutor(PASSING_OUTPUT)
        worker = make_dod_worker(plane, store, executor, enabled=False)
        run_once(worker)

        self.assertEqual(executor.calls, 1, "关闭开关后执行路径必须与旧版一致")
        self.assertEqual(issue["state"], "st-review", "完成后停在 Human Review")
        self.assertEqual(dod_comments(plane), [])
        self.assertIsNone(store.get_dod(issue["id"]))
        self.assertEqual(len(comments_with(plane, "已完成")), 1)

    def test_feature_on_skips_executor_vs_off_calls_it(self):
        """同一工单、同一输入，开关开/关的行为差异对照。"""
        desc = COMPLETE_DESC
        output = PASSING_OUTPUT

        off_issue = make_issue("st-ready", desc)
        off_plane, off_store = DodPlane(off_issue), new_store()
        off_exec = FakeExecutor(output)
        run_once(make_dod_worker(off_plane, off_store, off_exec, enabled=False))

        on_issue = make_issue("st-ready", desc)
        on_plane, on_store = DodPlane(on_issue), new_store()
        on_exec = FakeExecutor(output)
        run_once(make_dod_worker(on_plane, on_store, on_exec, enabled=True))

        self.assertEqual(off_exec.calls, 1)
        self.assertEqual(on_exec.calls, 0)
        self.assertEqual(off_issue["state"], "st-review")
        self.assertEqual(on_issue["state"], "st-ready")
        self.assertEqual(len(dod_comments(off_plane)), 0)
        self.assertEqual(len(dod_comments(on_plane)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
