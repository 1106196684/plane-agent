"""TRUST-5：改 prompt 后必跑此脚本。

用法（在仓库根目录）：
    python scripts/check_prompt.py

依次执行评测集与两组 prompt 回归测试；任一步退出码非 0 即整体失败。
不引入第三方依赖，路径全部相对本文件推导。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STEPS = (
    ("评测集", [sys.executable, "-m", "tests.eval_agent"]),
    (
        "prompt 卫生 + 版本注释",
        [sys.executable, "-m", "unittest",
         "tests.test_prompt_hygiene", "tests.test_prompt_version"],
    ),
)


def main() -> int:
    failed: list[str] = []
    for label, cmd in STEPS:
        print(f"=== {label} ===", flush=True)
        if subprocess.run(cmd, cwd=ROOT).returncode != 0:
            failed.append(label)
    if failed:
        print("FAILED: " + "、".join(failed))
        return 1
    print("OK: 评测集与 prompt 回归测试全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
