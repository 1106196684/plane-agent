"""command 执行器安全回归测试（标准库 unittest，零第三方依赖）。

跑法：python -m unittest tests/test_command_security.py -v
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import plane_agent.executors.command as command_mod  # noqa: E402
from plane_agent.executors.command import CommandExecutor  # noqa: E402


class _FakeCompleted:
    returncode = 0
    stdout = "OK"
    stderr = ""


class _CaptureRun:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return _FakeCompleted()


MALICIOUS_TITLE = 'x"; calc.exe; echo PWNED $(whoami) `id`'
MALICIOUS_DESC = "normal task; rm -rf /tmp/pwned && echo TAKEN"


class CommandSecurityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.issue = {
            "id": "issue-123",
            "name": MALICIOUS_TITLE,
            "description_stripped": MALICIOUS_DESC,
            "sequence_id": "42",
        }
        self._orig_run = command_mod.subprocess.run
        self.cap = _CaptureRun()
        command_mod.subprocess.run = self.cap  # type: ignore[assignment]
        self.addCleanup(setattr, command_mod.subprocess, "run", self._orig_run)

        for key, val in (
            ("PLANE_AGENT_TOKEN", "secret-plane"),
            ("TAVILY_API_KEY", "secret-tavily"),
        ):
            old = os.environ.get(key)
            os.environ[key] = val
            if old is None:
                self.addCleanup(os.environ.pop, key, None)
            else:
                self.addCleanup(os.environ.__setitem__, key, old)

    def _run(self, command) -> None:
        CommandExecutor({"command": command}).run(self.issue, None)  # type: ignore[arg-type]

    def test_shell_disabled_and_injection_is_plain_argument(self) -> None:
        self._run(["python", "script.py", "--title", "{title}", "--desc", "{desc}"])
        argv, kwargs = self.cap.calls[0]
        self.assertIs(kwargs.get("shell"), False)
        self.assertEqual(argv[:4], ["python", "script.py", "--title", MALICIOUS_TITLE])
        self.assertEqual(argv[5], MALICIOUS_DESC)
        self.assertEqual(len(argv), 6)

    def test_secrets_not_inherited(self) -> None:
        self._run(["python", "script.py", "{title}"])
        env = self.cap.calls[0][1]["env"]
        self.assertNotIn("PLANE_AGENT_TOKEN", env)
        self.assertNotIn("TAVILY_API_KEY", env)
        self.assertEqual(env["ISSUE_TITLE"], MALICIOUS_TITLE)
        self.assertEqual(env["ISSUE_DESC"], MALICIOUS_DESC)
        self.assertIn("ISSUE_ID", env)

    def test_allowlist_can_opt_in(self) -> None:
        os.environ["CUSTOM_VAR"] = "custom"
        self.addCleanup(os.environ.pop, "CUSTOM_VAR", None)
        CommandExecutor(
            {
                "command": ["python", "{title}"],
                "command_env_allowlist": ["CUSTOM_VAR"],
            }
        ).run(self.issue, None)  # type: ignore[arg-type]
        self.assertEqual(self.cap.calls[0][1]["env"]["CUSTOM_VAR"], "custom")

    def test_program_name_rejects_placeholder(self) -> None:
        with self.assertRaises(RuntimeError):
            self._run(["{title}", "--foo"])
        self.assertEqual(self.cap.calls, [])

    def test_string_template_is_parsed_without_shell(self) -> None:
        self._run('python script.py --title "{title}"')
        argv, kwargs = self.cap.calls[0]
        self.assertIs(kwargs.get("shell"), False)
        self.assertEqual(argv, ["python", "script.py", "--title", MALICIOUS_TITLE])


if __name__ == "__main__":
    unittest.main(verbosity=2)
