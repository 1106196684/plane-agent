"""命令执行器：跑本地命令，工单信息通过环境变量 / 独立参数传入。

安全约束（v0.2.1）：
- 绝不 shell=True：模板按 argv 解析，工单内容只作为独立参数传入，
  标题/描述里的 `;` `$(...)` 反引号等只是普通字符，不会变成命令。
- 不继承父进程环境变量：默认只透传白名单系统变量 + ISSUE_*，
  PLANE_AGENT_TOKEN / TAVILY_API_KEY 等密钥不会泄露给子进程。
- 程序名（argv[0]）禁止使用占位符，避免工单内容决定执行哪个程序。
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

from ..core.text import issue_to_text
from .base import ExecutionContext, Executor

# 子进程默认可见的最小环境变量白名单（不含任何 token / key）
_SAFE_ENV_KEYS = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "LANG",
    "LC_ALL",
    "PYTHONIOENCODING",
)

# 防止超长工单把命令行撑爆
_MAX_TITLE_CHARS = 2000
_MAX_DESC_CHARS = 12000
_PLACEHOLDERS = ("title", "desc", "id", "seq")


def _split_template(template: str) -> list[str]:
    """把命令模板切成 argv 片段，不做任何 shell 解释。

    Windows 下 posix=False 保留路径里的反斜杠，再去掉包裹整个 token 的引号；
    POSIX 下用默认模式正常处理引号与转义。
    """
    if os.name == "nt":
        parts = shlex.split(template, posix=False)
        cleaned: list[str] = []
        for part in parts:
            if len(part) >= 2 and part[0] == part[-1] and part[0] in ("'", '"'):
                part = part[1:-1]
            cleaned.append(part)
        return cleaned
    return shlex.split(template, posix=True)


def _build_argv(parts: list[str], fmt: dict[str, str]) -> list[str]:
    """工单内容按参数替换，不参与 shell 解析。"""
    if not parts:
        raise RuntimeError("command 模板解析后为空")

    program = parts[0]
    if any("{" + p + "}" in program for p in _PLACEHOLDERS):
        raise RuntimeError(
            "command 模板的程序名不能包含工单占位符（{title}/{desc}/{id}/{seq}）"
        )

    argv: list[str] = []
    for part in parts:
        # 只替换已知占位符；其它形如 {xxx} 的文本原样保留，避免 format 误伤 JSON 模板
        for key, value in fmt.items():
            part = part.replace("{" + key + "}", value)
        argv.append(part)
    return argv


def _child_env(issue_vars: dict[str, str], extra_allowlist: list[str]) -> dict[str, str]:
    """只传白名单系统变量 + 工单变量 + 用户显式放行的变量。"""
    env = {k: os.environ[k] for k in _SAFE_ENV_KEYS if os.environ.get(k)}
    for key in extra_allowlist:
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(issue_vars)
    return env


class CommandExecutor(Executor):
    name = "command"

    def run(self, issue: dict, ctx: ExecutionContext) -> str:
        raw = self.cfg.get("command") or ""
        if isinstance(raw, list):
            # 推荐写法：直接给 argv 列表，彻底绕开字符串解析
            parts = [str(x) for x in raw]
        elif isinstance(raw, str) and raw.strip():
            parts = _split_template(raw.strip())
        else:
            raise RuntimeError("executor=command 但 config.command 为空")

        fmt = {
            "title": str(issue.get("name") or "")[:_MAX_TITLE_CHARS],
            "desc": issue_to_text(issue)[:_MAX_DESC_CHARS],
            "id": str(issue.get("id") or ""),
            "seq": str(issue.get("sequence_id") or ""),
        }
        argv = _build_argv(parts, fmt)

        allowlist = [str(k) for k in (self.cfg.get("command_env_allowlist") or [])]
        env = _child_env(
            {
                "ISSUE_ID": fmt["id"],
                "ISSUE_TITLE": fmt["title"],
                "ISSUE_DESC": fmt["desc"],
                "ISSUE_SEQ": fmt["seq"],
            },
            allowlist,
        )
        timeout = int(self.cfg.get("command_timeout") or 900)
        proc = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=str(Path.cwd()),
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0:
            raise RuntimeError(f"命令退出码 {proc.returncode}\n{err[-500:] or out[-500:]}")
        return out or f"命令执行成功（退出码 0），无标准输出。\n\n```\n{err[-300:]}\n```"
