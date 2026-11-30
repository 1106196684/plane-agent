"""命令执行器：跑本地命令，工单信息通过环境变量传入。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from ..core.text import issue_to_text
from .base import ExecutionContext, Executor


class CommandExecutor(Executor):
    name = "command"

    def run(self, issue: dict, ctx: ExecutionContext) -> str:
        template = (self.cfg.get("command") or "").strip()
        if not template:
            raise RuntimeError("executor=command 但 config.command 为空")
        fmt = {
            "title": issue["name"],
            "desc": issue_to_text(issue),
            "id": issue["id"],
            "seq": str(issue.get("sequence_id", "")),
        }
        cmd = template.format(**fmt)
        env = os.environ.copy()
        env.update(
            {
                "ISSUE_ID": issue["id"],
                "ISSUE_TITLE": issue["name"],
                "ISSUE_DESC": issue_to_text(issue),
                "ISSUE_SEQ": str(issue.get("sequence_id", "")),
            }
        )
        proc = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=900,
            env=env,
            cwd=str(Path.cwd()),
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0:
            raise RuntimeError(f"命令退出码 {proc.returncode}\n{err[-500:] or out[-500:]}")
        return out or f"命令执行成功（退出码 0），无标准输出。\n\n```\n{err[-300:]}\n```"
