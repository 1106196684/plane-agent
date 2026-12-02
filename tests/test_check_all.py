"""CI-1 自检脚本单测：凭据扫描豁免、锚点核对、参数互斥。

注意：本文件在 check_all.py 的扫描范围内，所有"命中样例"均用拼接构造，
避免自身被扫描器当成真实密钥（否则 check_all 全量扫描无法全绿）。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.check_all import (  # noqa: E402
    ROOT,
    SECRET_RE,
    _is_placeholder,
    main,
    scan_secrets,
    step_anchors,
    step_ast,
)


class TestSecretScan(unittest.TestCase):
    def test_real_ghp_key_is_detected(self):
        sample = "ghp_" + "A" * 24
        self.assertIsNotNone(SECRET_RE.search(sample))

    def test_real_sk_key_is_detected(self):
        sample = "sk-" + "B" * 20
        self.assertIsNotNone(SECRET_RE.search(sample))

    def test_real_api_key_assignment_is_detected(self):
        sample = "api_" + "key" + ': "' + "realvalue123" + '"'
        self.assertIsNotNone(SECRET_RE.search(sample))

    def test_placeholders_are_exempt(self):
        for value in ("<your-key>", "", "lm-" + "studio", "changeme", "DUMMY"):
            self.assertTrue(_is_placeholder(value), value)

    def test_non_placeholder_not_exempt(self):
        self.assertFalse(_is_placeholder("realvalue123"))

    def test_existing_repo_scans_clean(self):
        ok, summary, raw = scan_secrets()
        self.assertTrue(ok, f"{summary}\n{raw}")


class TestAnchorCheck(unittest.TestCase):
    def test_chinese_and_regex_anchors(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "anchors.txt"
            f.write_text(
                "# 注释行\n"
                "plane_agent/core/router.py|realtime_signal\n"
                "plane_agent/core/worker.py|re:_repeat_conclusion\n"
                "tests/eval_cases.json|case-015\n",
                encoding="utf-8",
            )
            ok, summary, raw = step_anchors(f)
            self.assertTrue(ok, f"{summary}\n{raw}")

    def test_missing_anchor_fails(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "anchors.txt"
            f.write_text("plane_agent/core/router.py|不存在的锚点XYZ\n", encoding="utf-8")
            ok, summary, raw = step_anchors(f)
            self.assertFalse(ok)
            self.assertIn("锚点缺失", raw)

    def test_missing_file_fails(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "anchors.txt"
            f.write_text("no/such/file.py|anything\n", encoding="utf-8")
            ok, summary, raw = step_anchors(f)
            self.assertFalse(ok)
            self.assertIn("文件不存在", raw)


class TestArgContract(unittest.TestCase):
    def test_only_and_anchors_file_mutually_exclusive(self):
        self.assertEqual(main(["--only", "ast", "--anchors-file", "x.txt"]), 2)

    def test_only_anchors_requires_file(self):
        self.assertEqual(main(["--only", "anchors"]), 2)

    def test_step_ast_ok(self):
        ok, summary, raw = step_ast()
        self.assertTrue(ok, f"{summary}\n{raw}")
        self.assertIn("files parsed", summary)

    def test_root_is_repo_root(self):
        self.assertEqual((ROOT / "plane_agent").is_dir(), True)
        self.assertEqual((ROOT / "scripts" / "check_all.py").is_file(), True)


if __name__ == "__main__":
    unittest.main()
