"""FIX-G18-1 / FIX-G18-6 + G21-2 回归测试：默认 prompt 的弃答与时效降级规则。

ISSUE-18：工单已写「ppt就行不限制风格」时，模型仍要求补充格式细节并弃答。
GROWTH-21：时效/事实问题无联网能力时，模型用纯「待确认」把正文清零。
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
# G21-2：时效问题无联网能力时诚实降级（有正文）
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
    "没有被提供联网工具或检索结果",
    "不得凭记忆编造",
    "当前无法核实实时信息",
    "需要检索的具体关键词",
    "时效/事实问题无联网工具或检索结果时给有正文的诚实降级",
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
        """FIX-G18 的 6/7/8 + G21-2 的 9，规则 1~9 连续，避免复制粘贴时漏编号。"""
        md = (PROMPTS_DIR / "default.md").read_text(encoding="utf-8")
        nums = [int(line.split(".")[0]) for line in md.splitlines()
                if line.strip()[:2] in {f"{i}." for i in range(1, 10)}]
        self.assertEqual(nums, [1, 2, 3, 4, 5, 6, 7, 8, 9])

    def test_realtime_degradation_rule_present(self):
        """G21-2：无联网能力时必须给正文降级，不得纯待确认反问。"""
        for name, text in (("DEFAULT_SYSTEM", DEFAULT_SYSTEM), ("default.md", (PROMPTS_DIR / "default.md").read_text(encoding="utf-8"))):
            self.assertIn("当前无法核实实时信息", text, f"{name} 缺时效降级规则")
            self.assertIn("需要检索的具体关键词", text, f"{name} 缺检索关键词要求")


if __name__ == "__main__":
    unittest.main(verbosity=2)
