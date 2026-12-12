"""L2 DoD 规则层单测：可观察性过滤、澄清缺口、解析回读、证据核验。

对应验收标准：
- 2：一句话工单列 ≥2 项**具体**缺口（不是"信息不足"）；
- 5：找不到可观察证据的 DoD 条目不得输出（代码级过滤，正例/反例各覆盖）；
- 附带覆盖 DoD 评论的渲染/回读与核验定位。

跑法：python -m unittest tests.test_dod_rules -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core import dod  # noqa: E402
from plane_agent.core.state_machine import (  # noqa: E402
    EVENT_TRIAGE_CLARIFY, EVENT_VERIFY_FAILED, TARGET_CLARIFY, TARGET_RETRY,
    lookup, resolve_target,
)

COMPLETE = {
    "name": "2026 Q1 竞品对比调研",
    "description_stripped": (
        "给产品团队做一份 2026 年 Q1 竞品对比报告，面向产品经理和销售。"
        "要求覆盖 3 个竞品（A/B/C），包含定价、核心功能、目标客户三个维度，"
        "输出 Markdown 文件并附来源链接。验收标准：至少 3 个竞品 x 3 个维度；"
        "每条结论有来源链接；交付文件可打开。不包含代码实现与非目标客户的调研。"
    ),
    "sequence_id": 42,
}
SHORT = {
    "name": "登录功能",
    "description_stripped": "帮我做一个用户登录功能。",
    "sequence_id": 43,
}


class TestObservableRule(unittest.TestCase):
    def test_positive_items_are_observable(self):
        cases = [
            dod.DodItem("交付竞品对比表，覆盖 5 个竞品", "表格文件链接或附件"),
            dod.DodItem("接口在 200ms 内返回 200", "curl 命令输出含状态码与耗时"),
            dod.DodItem("不新增第三方依赖", "变更清单 diff 中 dependencies 仍为空"),
        ]
        for item in cases:
            with self.subTest(item=item.text):
                self.assertTrue(dod.is_observable(item), item.text)

    def test_vague_terms_are_not_observable(self):
        cases = [
            dod.DodItem("用户体验良好", "附件链接"),
            dod.DodItem("功能完善", "报告文件链接"),
            dod.DodItem("系统稳定可靠", "运行截图"),
            dod.DodItem("界面美观", "截图附件"),
            dod.DodItem("交付报告", "已经做完了"),  # 没有可观察材料
            dod.DodItem("交付报告", ""),
        ]
        for item in cases:
            with self.subTest(item=item.text):
                self.assertFalse(dod.is_observable(item), item.text)

    def test_negated_vague_term_is_allowed(self):
        item = dod.DodItem("交付物不出现功能完善这类空话", "检查表文件链接")
        self.assertTrue(dod.is_observable(item))

    def test_filter_candidates_drops_unobservable(self):
        candidates = [
            dod.DodItem("交付对比报告", "报告文件链接"),
            dod.DodItem("体验良好", "链接"),
            dod.DodItem("功能完善", "截图"),
            dod.DodItem("边界：不做代码实现", "变更清单对照"),
        ]
        kept, dropped = dod.filter_candidates(candidates, max_items=8)
        texts = [it.text for it in kept]
        self.assertEqual(len(kept), 2)
        self.assertEqual(len(dropped), 2)
        self.assertNotIn("体验良好", texts)
        self.assertNotIn("功能完善", texts)
        for item in kept:
            self.assertTrue(dod.is_observable(item))

    def test_generate_only_outputs_observable_and_has_boundary(self):
        items, dropped, used = dod.generate(COMPLETE, {"agent": {}}, use_model=False)
        self.assertGreaterEqual(len(items), 3)
        self.assertFalse(used)
        self.assertTrue(any(it.kind == "boundary" for it in items))
        for item in items:
            self.assertTrue(dod.is_observable(item), item.text)
        # 规则候选本身全部可观察，正常路径不应丢条
        self.assertEqual(dropped, [])

    def test_model_candidates_are_filtered_by_rules(self):
        """模型候选里混入空洞条目时，只能留下可观察的。"""
        raw = (
            '{"items":['
            '{"text":"体验良好","evidence":"链接","kind":"deliverable"},'
            '{"text":"交付一份 3 条结论的对比表","evidence":"表格文件链接","kind":"deliverable"}'
            '],"missing_info":[]}'
        )
        parsed = dod._parse_model_items(raw)
        kept, dropped = dod.filter_candidates(parsed, max_items=8)
        self.assertEqual([it.text for it in kept], ["交付一份 3 条结论的对比表"])
        self.assertEqual([it.text for it in dropped], ["体验良好"])

    def test_generate_uses_filtered_model_candidates(self):
        """模型路径：候选经规则过滤后进入最终 DoD，空洞条目不输出。"""
        raw = (
            '{"items":['
            '{"text":"体验良好","evidence":"链接","kind":"deliverable"},'
            '{"text":"交付竞品对比表，覆盖 A/B/C 三个竞品","evidence":"表格文件链接","kind":"deliverable"},'
            '{"text":"每条结论附来源链接","evidence":"报告中的超链接列表","kind":"validation"},'
            '{"text":"不包含代码实现","evidence":"交付物目录对照，无代码文件","kind":"boundary"}'
            '],"missing_info":[]}'
        )
        from unittest import mock

        with mock.patch("plane_agent.core.dod._ask_model", return_value=raw):
            items, dropped, used = dod.generate(
                COMPLETE, {"agent": {}}, use_model=True, model="dummy-model"
            )
        self.assertTrue(used)
        texts = [it.text for it in items]
        self.assertNotIn("体验良好", texts)
        self.assertIn("交付竞品对比表，覆盖 A/B/C 三个竞品", texts)
        self.assertTrue(any(it.kind == "boundary" for it in items))
        self.assertEqual([it.text for it in dropped], ["体验良好"])
        for item in items:
            self.assertTrue(dod.is_observable(item), item.text)


class TestClarifyGaps(unittest.TestCase):
    def test_complete_issue_has_no_gaps(self):
        self.assertEqual(dod.assess_gaps(COMPLETE), [])

    def test_one_sentence_issue_lists_specific_gaps(self):
        gaps = dod.assess_gaps(SHORT)
        self.assertGreaterEqual(len(gaps), 2)
        self.assertNotIn("信息不足", "".join(gaps))
        joined = "\n".join(gaps)
        self.assertIn("目标用户", joined)
        self.assertIn("交付物形态", joined)
        self.assertIn("验收口径", joined)

    def test_missing_boundary_is_reported_specifically(self):
        issue = {
            "name": "竞品调研",
            "description_stripped": (
                "面向产品经理，交付一份竞品报告文件并附来源链接，"
                "验收标准：至少 3 个竞品、每条结论有来源链接。"
            ),
        }
        gaps = dod.assess_gaps(issue)
        self.assertEqual(len(gaps), 1)
        self.assertIn("范围边界", gaps[0])


class TestRenderParse(unittest.TestCase):
    def test_roundtrip_exact(self):
        items, _, _ = dod.generate(COMPLETE, {"agent": {}}, use_model=False)
        parsed = dod.parse_dod_html(dod.render_dod(items))
        self.assertEqual(parsed, items)

    def test_human_edit_without_evidence_is_kept_for_verification(self):
        html = (
            dod.DOD_MARKER
            + "<p><strong>1.</strong> 交付报告 — 证据：报告文件链接</p>"
            + "<p><strong>2.</strong> 用户体验良好</p>"
        )
        parsed = dod.parse_dod_html(html)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[1].evidence, "")
        self.assertFalse(dod.is_observable(parsed[1]))

    def test_find_latest_dod_comment(self):
        """Plane 评论接口返回新→旧，但 find_dod_comment 按 created_at 降序取最新。"""
        comments = [
            {"id": "c1", "comment_html": dod.render_dod([dod.DodItem("旧旧旧", "链接")]), "created_at": "2026-12-10T10:00:00Z"},
            {"id": "c2", "comment_html": "<p>普通评论</p>", "created_at": "2026-12-10T11:00:00Z"},
            {"id": "c3", "comment_html": dod.render_dod([dod.DodItem("新新新", "链接")]), "created_at": "2026-12-10T12:00:00Z"},
        ]
        found = dod.find_dod_comment(comments)
        self.assertEqual(found["id"], "c3")

    def test_find_dod_comment_reverse_order(self):
        """即使 Plane 返回旧→新（升序），created_at 降序仍取最新。"""
        comments = [
            {"id": "c1", "comment_html": dod.render_dod([dod.DodItem("旧", "链接")]), "created_at": "2026-12-10T08:00:00Z"},
            {"id": "c2", "comment_html": dod.render_dod([dod.DodItem("中", "链接")]), "created_at": "2026-12-10T10:00:00Z"},
            {"id": "c3", "comment_html": dod.render_dod([dod.DodItem("新", "链接")]), "created_at": "2026-12-10T12:00:00Z"},
        ]
        found = dod.find_dod_comment(comments)
        self.assertEqual(found["id"], "c3")


class TestEvidenceVerify(unittest.TestCase):
    def _items(self):
        return [
            dod.DodItem("交付竞品对比报告", "报告文件链接"),
            dod.DodItem("交付内容通过机器校验", "测试输出与返回码"),
            dod.DodItem("不交付范围外内容", "变更清单 diff 对照"),
        ]

    def _evidence(self, n: int) -> str:
        lines = {
            1: "DoD 1：竞品对比报告 https://example.com/report.md",
            2: "DoD 2：测试输出 12 passed，返回码 0",
            3: "DoD 3：变更清单 diff 对照，范围外条目 0",
        }
        return "\n".join(lines[i] for i in sorted(lines) if i <= n)

    def test_all_evidence_passes(self):
        self.assertEqual(dod.verify_items(self._items(), self._evidence(3)), [])

    def test_missing_one_points_to_exact_item(self):
        missing = dod.verify_items(self._items(), self._evidence(2))
        self.assertEqual([idx for idx, _ in missing], [3])
        self.assertIn("范围外", missing[0][1].text)

    def test_no_evidence_pool_means_fail_closed(self):
        missing = dod.verify_items(self._items(), "")
        self.assertEqual([idx for idx, _ in missing], [1, 2, 3])

    def test_doD_text_itself_is_not_evidence(self):
        """DoD 里的"证据："字样不得反过来满足自己（自证循环）。"""
        comments = [
            {"id": "d1", "comment_html": dod.render_dod(self._items())},
        ]
        pool = dod.evidence_pool(COMPLETE, comments)
        self.assertEqual(pool, "")
        self.assertEqual(len(dod.verify_items(self._items(), pool)), 3)

    def test_verdict_mentions_item_index_and_text(self):
        missing = dod.verify_items(self._items(), self._evidence(2))
        html = dod.render_verdict(self._items(), missing)
        self.assertIn("核验结论：退回", html)
        self.assertIn("第 3 条", html)
        self.assertIn("范围外", html)

    def test_pass_verdict_never_says_done(self):
        html = dod.render_verdict(self._items(), [])
        self.assertIn("待人工签字", html)
        self.assertNotIn("已标 Done", html)


class TestPromptHygiene(unittest.TestCase):
    def test_dod_system_has_no_fences_or_latex(self):
        self.assertNotIn("```", dod.DOD_SYSTEM)
        self.assertNotIn("$", dod.DOD_SYSTEM)

    def test_dod_system_forbids_markdown_codeblock(self):
        self.assertIn("不要 markdown 代码块", dod.DOD_SYSTEM)

    def test_dod_system_has_no_dynamic_date_or_clock(self):
        import re

        for pat in (
            r"20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}",
            r"\d{1,2}:\d{2}",
        ):
            self.assertIsNone(re.search(pat, dod.DOD_SYSTEM), pat)


class TestStateTableReuse(unittest.TestCase):
    """R2：不新增状态语义，复用既有真值表行。"""

    def test_clarify_event_targets_clarifying(self):
        row = lookup(True, EVENT_TRIAGE_CLARIFY)
        self.assertEqual(row.target_kind, TARGET_CLARIFY)
        self.assertFalse(row.is_failure)

    def test_verify_event_targets_retry(self):
        row = lookup(True, EVENT_VERIFY_FAILED)
        self.assertEqual(row.target_kind, TARGET_RETRY)
        self.assertTrue(row.is_failure)

    def test_resolve_clarifying_state(self):
        states = [
            {"id": "st-ready", "name": "Ready for AI", "group": "unstarted"},
            {"id": "st-clarifying", "name": "Clarifying", "group": "backlog"},
        ]
        target = resolve_target(
            TARGET_CLARIFY, gate=True, ready_state="Ready for AI",
            review_state="Human Review", clarifying_state="Clarifying",
            states=states, backlog=None,
        )
        self.assertEqual(target["id"], "st-clarifying")


if __name__ == "__main__":
    unittest.main(verbosity=2)
