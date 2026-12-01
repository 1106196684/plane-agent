"""OPT-1 回归测试：prompt hygiene——生成侧不含代码围栏/LaTeX/动态时间戳。

背景：prompt 里出现 ```json 围栏会让部分本地模型（如 Gemma）结构化输出成功率
骤降；system prompt 里放时间戳会让 KV cache 每轮失效。本测试锁定清理成果，
防止以后有人把围栏或动态值写回生成侧 prompt。

注意：解析侧（triage._extract_json）对围栏的容忍是历史数据兼容，不在本测试范围。
跑法：python -m unittest tests.test_prompt_hygiene -v
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core.triage import TRIAGE_SYSTEM  # noqa: E402
from plane_agent.executors.llm import DEFAULT_SYSTEM, LLMExecutor  # noqa: E402

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "plane_agent" / "prompts"


def _all_system_prompts() -> dict[str, str]:
    out = {
        "DEFAULT_SYSTEM": DEFAULT_SYSTEM,
        "TRIAGE_SYSTEM": TRIAGE_SYSTEM,
    }
    for p in sorted(PROMPTS_DIR.glob("*.md")):
        out[p.name] = p.read_text(encoding="utf-8")
    return out


class TestPromptHygiene(unittest.TestCase):
    def test_no_code_fences_in_generation_prompts(self):
        """生成侧 prompt 不得含 ``` 围栏（解析侧容忍逻辑另算）。"""
        for name, text in _all_system_prompts().items():
            self.assertNotIn("```", text, f"{name} 含代码围栏")

    def test_no_latex_math_markers(self):
        """不得含 LaTeX 行内/行间公式标记，避免部分模型输出退化。"""
        for name, text in _all_system_prompts().items():
            self.assertNotIn("$", text, f"{name} 含 LaTeX $ 符号")

    def test_no_dynamic_timestamp_or_date(self):
        """system prompt 不得含动态时间戳或具体日期（KV cache 失效 + 语义漂移）。"""
        patterns = [
            r"20\d{2}[-/年]\d{1,2}[-/月]\d{1,2}",  # 具体日期
            r"\d{1,2}:\d{2}(:\d{2})?",  # 时钟时间
            r"\{[a-zA-Z_]*(now|time|date)[a-zA-Z_]*\}",  # 模板占位的时间变量
        ]
        for name, text in _all_system_prompts().items():
            for pat in patterns:
                self.assertIsNone(re.search(pat, text), f"{name} 命中动态时间模式 {pat}")

    def test_default_system_matches_default_md(self):
        """DEFAULT_SYSTEM 与 prompts/default.md 保持一致。"""
        md = (PROMPTS_DIR / "default.md").read_text(encoding="utf-8").strip()
        # default.md 用空行分段，DEFAULT_SYSTEM 用 \n；统一空白后比对语义行。
        norm = lambda s: [ln.strip() for ln in s.splitlines() if ln.strip()]
        self.assertEqual(norm(DEFAULT_SYSTEM), norm(md))

    def test_triage_system_still_forbids_markdown_codeblock(self):
        """TRIAGE_SYSTEM 第一句仍明确禁止 markdown 代码块——这是正向约束，不能删。"""
        self.assertIn("不要 markdown 代码块", TRIAGE_SYSTEM)

    def test_load_system_returns_static_template(self):
        """_load_system 加载模板后内容稳定（两次调用一致，无插值注入）。"""
        ex = LLMExecutor({})
        from plane_agent.executors.base import ExecutionContext

        ctx = ExecutionContext(prompt_template="default")
        self.assertEqual(ex._load_system(ctx), ex._load_system(ctx))


if __name__ == "__main__":
    unittest.main(verbosity=2)
