"""FIX-G18-1 / FIX-G18-6 回归测试：默认 prompt 的「显式不限制」规则。

GROWTH-18：工单已写「ppt就行不限制风格」时，模型仍要求补充格式细节并弃答。
本测试锁定 default.md 与 DEFAULT_SYSTEM 两处同步、且不被后续改动删掉。

跑法：python -m unittest tests.test_default_prompt_sync -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.executors.llm import DEFAULT_SYSTEM  # noqa: E402

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "plane_agent" / "prompts"

# 语义要点：授权识别 / 不得索要格式 / 待确认只能作附注 / 仅格式未细化不阻断
REQUIRED_FRAGMENTS = (
    "不限制格式",
    "格式不限",
    "不限制风格",
    "风格不限",
    "就行",
    "自行决定",
    "你定",
    "不得再要求补充格式",
    "「待确认」只能作为正文后的附注",
    "正文为空时视为未交付",
    "不构成阻断性缺信息",
    "按合理假设直接产出完整成品",
)


class TestDefaultPromptSync(unittest.TestCase):
    def test_both_prompts_contain_no_format_limit_rule(self):
        md = (PROMPTS_DIR / "default.md").read_text(encoding="utf-8")
        for name, text in (("DEFAULT_SYSTEM", DEFAULT_SYSTEM), ("default.md", md)):
            for frag in REQUIRED_FRAGMENTS:
                self.assertIn(frag, text, f"{name} 缺少规则片段：{frag}")

    def test_two_prompts_are_strictly_line_identical(self):
        """严格逐行比对（含空行）——与 FIX-2 的对齐测试同一口径。"""
        md = (PROMPTS_DIR / "default.md").read_text(encoding="utf-8").strip()
        self.assertEqual(DEFAULT_SYSTEM.strip().splitlines(), md.splitlines())

    def test_rule_numbers_are_sequential(self):
        """新增 6/7/8 三条，规则 1~8 连续，避免复制粘贴时漏编号。"""
        md = (PROMPTS_DIR / "default.md").read_text(encoding="utf-8")
        nums = [int(line.split(".")[0]) for line in md.splitlines()
                if line.strip()[:2] in {f"{i}." for i in range(1, 10)}]
        self.assertEqual(nums, [1, 2, 3, 4, 5, 6, 7, 8])


if __name__ == "__main__":
    unittest.main(verbosity=2)
