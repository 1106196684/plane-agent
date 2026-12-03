"""SM-1 / SM-6 回归：状态流转单一真值表 + 失败回退目标统一收口。

跑法：python -m unittest tests.test_state_machine -v
"""
from __future__ import annotations

import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1])) if False else None

from plane_agent.core.state_machine import (  # noqa: E402
    EVENTS, GATE_MODES, NEXT_SUCCESS, TARGET_CLARIFY, TARGET_REVIEW,
    TARGET_RETRY, TRANSITIONS, lookup, resolve_target, retry_target,
)

STATES = [
    {"id": "st-ready", "name": "Ready for AI", "group": "unstarted"},
    {"id": "st-dev", "name": "AI Developing", "group": "started"},
    {"id": "st-review", "name": "Human Review", "group": "started"},
    {"id": "st-backlog", "name": "Backlog", "group": "backlog"},
    {"id": "st-clarify", "name": "Clarifying", "group": "unstarted"},
    {"id": "st-done", "name": "Done", "group": "completed"},
]
BACKLOG = STATES[3]


class TestTruthTable(unittest.TestCase):
    def test_F1_covers_all_events_x_gate_modes(self):
        """真值表覆盖 8 类事件 × 2 种 gate 模式。"""
        self.assertEqual(len(TRANSITIONS), len(EVENTS) * len(GATE_MODES))
        pairs = {(r.gate, r.event) for r in TRANSITIONS}
        self.assertEqual(pairs, {(g, e) for g in GATE_MODES for e in EVENTS})

    def test_F2_table_driven_no_hardcoded_event_list(self):
        """测试随表自动扩展：每个表行都能查回自身，无需手改测试。"""
        for row in TRANSITIONS:
            with self.subTest(gate=row.gate, event=row.event):
                self.assertEqual(lookup(row.gate, row.event), row)

    def test_success_is_terminal_and_resets_count(self):
        for gate in GATE_MODES:
            row = lookup(gate, "success")
            self.assertEqual(row.target_kind, TARGET_REVIEW)
            self.assertTrue(row.terminal)
            self.assertEqual(row.count_rule, "reset")
            self.assertFalse(row.is_failure)

    def test_all_five_failure_events_retry_in_both_modes(self):
        for gate in GATE_MODES:
            for event in ("exception", "abstention", "too_short", "verification_failed", "lease_expired", "capability_out_of_scope"):
                with self.subTest(gate=gate, event=event):
                    row = lookup(gate, event)
                    self.assertEqual(row.target_kind, TARGET_RETRY)
                    self.assertTrue(row.is_failure)
                    self.assertEqual(row.count_rule, "incr")
                    self.assertFalse(row.terminal)

    def test_triage_clarify_is_not_failure(self):
        for gate in GATE_MODES:
            row = lookup(gate, "triage_clarifying")
            self.assertEqual(row.target_kind, TARGET_CLARIFY)
            self.assertFalse(row.is_failure)
            self.assertEqual(row.count_rule, "none")

    def test_next_keys_unique_per_event_across_gate(self):
        """同一事件在两 gate 下文案键一致（文案不随 gate 漂移）。"""
        for event in EVENTS:
            self.assertEqual(lookup(True, event).next_key, lookup(False, event).next_key)


class TestResolveTarget(unittest.TestCase):
    def _resolve(self, kind, gate):
        return resolve_target(
            kind, gate=gate, ready_state="Ready for AI", review_state="Human Review",
            clarifying_state="Clarifying", states=STATES, backlog=BACKLOG,
        )

    def test_retry_gate_true_resolves_ready(self):
        self.assertEqual(self._resolve(TARGET_RETRY, True)["id"], "st-ready")

    def test_retry_gate_false_resolves_backlog(self):
        self.assertEqual(self._resolve(TARGET_RETRY, False)["id"], "st-backlog")

    def test_retry_gate_true_falls_back_to_backlog_if_ready_missing(self):
        target = resolve_target(
            TARGET_RETRY, gate=True, ready_state="不存在的状态",
            review_state="", clarifying_state="", states=STATES, backlog=BACKLOG,
        )
        self.assertEqual(target["id"], "st-backlog")

    def test_review_and_clarify_resolve(self):
        self.assertEqual(self._resolve(TARGET_REVIEW, True)["id"], "st-review")
        self.assertEqual(self._resolve(TARGET_CLARIFY, True)["id"], "st-clarify")

    def test_retry_target_helper_matches_resolve(self):
        for gate in GATE_MODES:
            self.assertEqual(
                retry_target(gate=gate, ready_state="Ready for AI", states=STATES, backlog=BACKLOG),
                self._resolve(TARGET_RETRY, gate),
            )


if __name__ == "__main__":
    unittest.main()
