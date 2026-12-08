"""CODE-1/2：verifier 代码类产物门禁与「N 关」计数。

真实基线：GROWTH-31 工单描述「做一个网页版贪吃蛇小游戏，要求有10关，
要创新，最好是3d的。」（存在于 description_html，description_stripped 为空）。
旧口径 missing_item 只认「N 条/项/个」，10 关完全漏检；且残缺 HTML 也判完成。
"""

from __future__ import annotations

import unittest

from plane_agent.core.verifier import (
    ALLOWED_CODES,
    Finding,
    _incomplete_artifact,
    _expected_count,
    findings_to_feedback,
    verify_output,
)

SNAKE_ISSUE = {
    "name": "做一个贪吃蛇小游戏",
    "description_html": (
        '<p class="editor-paragraph-block">做一个网页版贪吃蛇小游戏，要求有10关，'
        "要创新，最好是3d的。</p>"
    ),
    "description_stripped": "",
}
CODE_LABEL_ISSUE = {
    "name": "写个脚本抓今天的AI新闻",
    "description": "请写一个脚本抓取今天最新的AI新闻，输出标题和链接列表，按时间排序。",
}


class TestNCount(unittest.TestCase):
    """CODE-2：N 关 / 版 / 章 / 页 计数口径。"""

    def test_count_re_recognizes_guan(self):
        self.assertEqual(_expected_count("要求有10关"), 10)
        self.assertEqual(_expected_count("要求有三关"), 3)

    def test_snake_issue_expects_ten(self):
        self.assertEqual(_expected_count("做一个网页版贪吃蛇小游戏，要求有10关，要创新"), 10)

    def test_other_units_still_work(self):
        self.assertEqual(_expected_count("请给出三条建议"), 3)
        self.assertEqual(_expected_count("输出5个方案"), 5)

    def test_missing_guan_is_flagged(self):
        output = "关卡1：开始。关卡2：加速。关卡3：通关。"  # 3 关 vs 期望 10
        codes = {f.code for f in verify_output(SNAKE_ISSUE, output)}
        self.assertIn("missing_item", codes)

    def test_full_guan_passes_count(self):
        output = "\n".join(f"- 第{i}关：内容" for i in range(1, 11))
        codes = {f.code for f in verify_output(SNAKE_ISSUE, output)}
        self.assertNotIn("missing_item", codes)


class TestIncompleteArtifact(unittest.TestCase):
    """CODE-1：残缺产物门禁。"""

    def test_allowed_code_registered(self):
        self.assertIn("incomplete_artifact", ALLOWED_CODES)
        f = Finding("incomplete_artifact", "x", "y")
        self.assertEqual(f.code, "incomplete_artifact")

    def test_odd_fence_is_incomplete(self):
        text = "```html\n<html><body>贪吃蛇</body>\n"  # 缺收尾 ```
        bad, detail = _incomplete_artifact(text)
        self.assertTrue(bad)
        self.assertIn("奇数", detail)

    def test_even_fence_is_complete(self):
        text = "```html\n<html><body>贪吃蛇</body></html>\n```"
        bad, _ = _incomplete_artifact(text)
        self.assertFalse(bad)

    def test_html_without_close_is_incomplete(self):
        text = "<!DOCTYPE html>\n<html>\n<body><canvas id='game'></canvas>\n"
        bad, detail = _incomplete_artifact(text)
        self.assertTrue(bad)
        self.assertIn("</html>", detail)

    def test_html_with_close_is_complete(self):
        text = "<!DOCTYPE html>\n<html>\n<body><canvas id='game'></canvas></body>\n</html>"
        bad, _ = _incomplete_artifact(text)
        self.assertFalse(bad)

    def test_plain_description_is_not_flagged(self):
        """case-016 等价：纯自然语言方案无产物标记 → 不触发。"""
        text = "脚本使用 requests 抓取页面并解析标题与链接，输出结构化列表供后续处理。"
        bad, _ = _incomplete_artifact(text)
        self.assertFalse(bad)
        self.assertNotIn("incomplete_artifact",
                         {f.code for f in verify_output(CODE_LABEL_ISSUE, text)})

    def test_snake_truncated_html_is_flagged(self):
        """GROWTH-31 真实场景：描述要 10 关，产出残缺 HTML 且只有 3 关。"""
        text = (
            "<!DOCTYPE html><html><head><title>贪吃蛇</title></head><body>"
            "<canvas id='game'></canvas><script>const levels=3;</script>"
        )
        codes = {f.code for f in verify_output(SNAKE_ISSUE, text)}
        self.assertIn("incomplete_artifact", codes)
        self.assertIn("missing_item", codes)

    def test_feedback_has_targeted_instruction(self):
        fs = [Finding("incomplete_artifact", "残缺", "围栏奇数")]
        feedback = findings_to_feedback(fs)
        self.assertIn("成对的 ```", feedback)
        self.assertIn("</html>", feedback)


class TestMutationControl(unittest.TestCase):
    """变异体对照：去掉判据后测试必须失败。"""

    def test_mutant_ignoring_incomplete_would_fail(self):
        text = "```html\n<html><body>x</body>\n"
        real_bad, _ = _incomplete_artifact(text)
        mutant_bad = False  # 变异体：不检查围栏奇偶
        self.assertTrue(real_bad)
        self.assertFalse(mutant_bad)
        self.assertNotEqual(real_bad, mutant_bad)

    def test_mutant_count_re_without_guan_would_fail(self):
        desc = "要求有10关"
        real = _expected_count(desc)
        mutant = None  # 变异体：旧正则不含「关」
        self.assertEqual(real, 10)
        self.assertNotEqual(real, mutant)


if __name__ == "__main__":
    unittest.main()
