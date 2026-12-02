"""G21-3 回归测试：弃答/失败不得写入 memory 的「已完成」。

锁定：status 参数使 overview 标未交付、error 优先、成功产出仍写已完成、
待确认行截断到 80 字、worker 的 too_short 路径确实写未交付。

跑法：python -m unittest tests.test_memory_status -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.memory import build_summary  # noqa: E402
from tests.eval_agent import run_case  # noqa: E402


def _issue(desc: str = "去看看今天AI有什么大事记，需要检索最新发布信息。") -> dict:
    return {"name": "泛化标题", "description_stripped": desc, "description_html": f"<p>{desc}</p>"}


class TestBuildSummaryStatus(unittest.TestCase):
    def test_status_marks_not_delivered(self):
        s = build_summary(_issue(), "待确认：请告诉我具体查什么", status="too_short")
        self.assertIn("未交付（too_short）", s["overview"])
        self.assertNotIn("已完成", s["overview"])

    def test_error_takes_priority_over_status(self):
        s = build_summary(
            _issue(), "", error="模型连不上", status="too_short"
        )
        self.assertIn("失败：模型连不上", s["overview"])
        self.assertNotIn("未交付", s["overview"])

    def test_success_still_marked_completed(self):
        s = build_summary(_issue(), "- 第一项\n- 第二项", )
        self.assertIn("已完成", s["overview"])
        self.assertNotIn("未交付", s["overview"])

    def test_abstention_todos_truncated(self):
        long_abstention = "待确认：" + ("请提供具体细节" * 30)
        s = build_summary(_issue(), long_abstention)
        self.assertLessEqual(len(s["todos"]), 80)
        self.assertNotIn(long_abstention, s["todos"])
        self.assertIn("待确认", s["todos"])

    def test_short_abstention_kept(self):
        s = build_summary(_issue(), "待确认：日期")
        self.assertIn("待确认：日期", s["todos"])


class TestWorkerWritesStatus(unittest.TestCase):
    def test_too_short_case_writes_not_delivered_to_memory(self):
        case = {
            "id": "mem-too-short", "name": "短产出记未交付",
            "input": {
                "name": "写报告",
                "description": "请写一份关于某个主题的详尽报告，包含背景、分析和建议三部分。",
                "executor_output": "好的", "state": "ready",
            },
            "expect": {},
        }
        result = run_case(case)
        self.assertTrue(result["ok"], result["diffs"])
        overview = result["observed"]["memory_overview"]
        self.assertIn("未交付（too_short）", overview)
        self.assertNotIn("已完成", overview)

    def test_success_case_writes_completed_to_memory(self):
        case = {
            "id": "mem-success", "name": "正常产出记已完成",
            "input": {
                "name": "整理建议",
                "description": "请给出三条可执行建议，每条注明理由和预期效果，不少于三百字。",
                "executor_output": "第一条建议及其理由与预期效果说明。第二条建议及其理由与预期效果说明。第三条建议及其理由与预期效果说明。",
                "state": "ready",
            },
            "expect": {},
        }
        result = run_case(case)
        self.assertTrue(result["ok"], result["diffs"])
        self.assertIn("已完成", result["observed"]["memory_overview"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
