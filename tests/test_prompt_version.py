"""TRUST-5 回归测试：prompt 文件带设计意图注释块，且版本可区分。

改 prompt 后必跑 `python scripts/check_prompt.py`。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.worker import _prompt_version  # noqa: E402

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "plane_agent" / "prompts"
REQUIRED_FIELDS = ("用途:", "关联评测:")
EXPECTED_FILES = {"default.md", "code.md", "research.md"}


class TestPromptVersion(unittest.TestCase):
    def test_every_prompt_has_design_intent_block(self):
        files = sorted(PROMPTS_DIR.glob("*.md"))
        self.assertEqual({p.name for p in files}, EXPECTED_FILES)
        for p in files:
            text = p.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("<!--"), f"{p.name} 缺少头部注释块")
            head = text.split("-->", 1)[0]
            for field in REQUIRED_FIELDS:
                self.assertIn(field, head, f"{p.name} 注释块缺少字段 {field}")
            self.assertIn("最后评审:", head, f"{p.name} 注释块缺少最后评审字段")

    def test_design_block_avoids_fences_and_dates(self):
        # 由 test_prompt_hygiene 全量兜底，这里单独锁定注释块本身。
        for p in PROMPTS_DIR.glob("*.md"):
            head = p.read_text(encoding="utf-8").split("-->", 1)[0]
            self.assertNotIn("```", head)
            self.assertNotIn("$", head)

    def test_prompt_versions_are_stable_and_distinct(self):
        versions = {name: _prompt_version(name, {}) for name in ("default", "code", "research")}
        self.assertEqual(len(set(versions.values())), 3)
        for name, ver in versions.items():
            self.assertEqual(len(ver), 8)
            self.assertEqual(ver, _prompt_version(name, {}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
