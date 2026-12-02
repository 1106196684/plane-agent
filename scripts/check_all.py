"""CI-1：本地一键自检，一条命令汇总全部机械验证结果。

用法（任意 cwd 均可）：
    python scripts/check_all.py                       # 跑全部默认步骤（前 6 步）
    python scripts/check_all.py --anchors-file f.txt  # 追加锚点核对（第 7 步）
    python scripts/check_all.py --only ast --only secret  # CI 复用单步

行为：每步打印 === <label> ===；失败不中断，跑完后统一 FAILED 列表并返回 1。
原始输出仅在失败步骤回显。全部标准库，不读 config.json 内容。
单独改 prompt 时仍可用 check_prompt.py 快速自检（本脚本不调用它）。
"""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 步骤 key 与显示名，顺序即执行顺序。anchors 默认不跑（需 --anchors-file）。
STEPS = (
    ("ast", "AST 语法解析"),
    ("unit", "全量单测"),
    ("eval", "评测集"),
    ("prompt", "Prompt 卫生 + 版本注释"),
    ("diff", "git diff --check"),
    ("secret", "凭据扫描"),
    ("anchors", "锚点核对"),
)
DEFAULT_ONLY = tuple(k for k, _ in STEPS if k != "anchors")

# 需求给定的四条正则（大小写不敏感）；第 4 条用捕获组取键名，便于区分占位符豁免。
SECRET_RE = re.compile(
    r"ghp_[A-Za-z0-9]{20,}|"
    r"sk-[A-Za-z0-9]{16,}|"
    r"Bearer\s+[A-Za-z0-9._-]{16,}|"
    r"(password|api[_-]?key)\s*[:=]\s*[\"'][^\"'<][^\"']{6,}[\"']",
    re.I,
)

# 已知占位值：配置模板里的本地 dummy key、示例值，不是真实凭据。
# 用拼接写，避免本文件被自身扫描器当成命中样例。
PLACEHOLDER_VALUES = {
    "lm-" + "studio", "changeme", "change-me", "your-key", "yourkey",
    "your-key-here", "dummy", "placeholder", "example", "none", "test",
}

SCAN_PATTERNS = (
    "plane_agent/**/*.py",
    "config.example.yaml",
    "CHANGELOG.md",
    "README.md",
    "scripts/*.py",
    "tests/*.py",
)

SKIP_DIR_PARTS = {".git", "__pycache__", ".venv"}


def _scan_files() -> list[Path]:
    """按白名单 glob 收集待扫描文件，去重返回（不含 config.json / state/）。"""
    seen: set[Path] = set()
    out: list[Path] = []
    for pattern in SCAN_PATTERNS:
        for p in ROOT.glob(pattern):
            if p.is_file() and p not in seen:
                seen.add(p)
                out.append(p)
    return out


def _is_placeholder(value: str) -> bool:
    v = value.strip()
    if not v or v.startswith("<"):
        return True
    return v.casefold() in PLACEHOLDER_VALUES


def scan_secrets() -> tuple[bool, str, str]:
    """凭据扫描。命中片段只显示前 8 字符 + …，不回显完整值。"""
    hits: list[str] = []
    for path in _scan_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in SECRET_RE.finditer(line):
                frag = m.group(0)
                if m.group(1):  # 第 4 条：键名 = "值"
                    stripped = line.lstrip()
                    if stripped.startswith("#"):
                        continue  # 注释中的说明性字面量
                    qm = re.search(r"[\"']([^\"']*)[\"']", frag)
                    if qm and _is_placeholder(qm.group(1)):
                        continue
                shown = frag[:8] + "…"
                hits.append(f"{path.relative_to(ROOT).as_posix()}:{lineno}:{shown}")
    if hits:
        return False, f"FAILED: {len(hits)} hit(s)", "\n".join(hits)
    return True, f"OK: {len(_scan_files())} files scanned, 0 hits", ""


def step_ast() -> tuple[bool, str, str]:
    """AST 语法解析，排除 .git / __pycache__ / .venv。"""
    files = sorted(
        p for p in ROOT.rglob("*.py")
        if not any(part in SKIP_DIR_PARTS for part in p.relative_to(ROOT).parts)
    )
    errors: list[str] = []
    for p in files:
        try:
            ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        except (SyntaxError, UnicodeDecodeError) as exc:
            errors.append(f"{p.relative_to(ROOT).as_posix()}: {exc}")
    if errors:
        return False, f"FAILED: {len(errors)}/{len(files)} files", "\n".join(errors)
    return True, f"OK: {len(files)} files parsed", ""


def step_cmd(cmd: list[str]) -> tuple[bool, str, str]:
    """跑子进程命令；成功只取最后一行摘要，失败回显完整输出。"""
    proc = subprocess.run(
        cmd, cwd=ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=900,
    )
    raw = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode == 0:
        # unittest 把 "Ran N tests" / "OK" 写到 stderr，CLI 测试打印的 JSON 在 stdout。
        # 从合并输出里挑信号行做摘要，避免 JSON 抢走最后一行。
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        ran = [ln for ln in lines if ln.startswith("Ran ")]
        signals = [ln for ln in lines if ln == "OK" or "passed" in ln or ln.startswith("OK:")]
        # Ran 行含测试数与耗时，信息最全；其余按信号行取最后一条。
        summary = ((ran[-1] + (" · " + signals[-1] if signals else "")) if ran
                   else (signals[-1] if signals else (lines[-1] if lines else "no output")))[:120]
        return True, f"OK: {summary}", ""
    return False, f"FAILED: exit={proc.returncode}", raw[-8000:]


def step_anchors(path: Path | None) -> tuple[bool, str, str]:
    """锚点核对：每行 相对路径|锚点字符串，# 注释，re: 前缀启用正则。"""
    if path is None:
        return False, "FAILED: 锚点核对需要 --anchors-file", ""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return False, "FAILED: 无法读取锚点文件", str(exc)

    entries: list[tuple[str, str, bool]] = []
    for lineno, line in enumerate(raw.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if "|" not in s:
            return False, f"FAILED: 锚点文件第 {lineno} 行格式错误", s
        rel, anchor = (x.strip() for x in s.split("|", 1))
        is_re = anchor.startswith("re:")
        if is_re:
            anchor = anchor[3:]
        entries.append((rel, anchor, is_re))

    missing: list[str] = []
    for rel, anchor, is_re in entries:
        p = ROOT / rel
        if not p.is_file():
            missing.append(f"{rel}: 文件不存在")
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        found = bool(re.search(anchor, text)) if is_re else anchor in text
        if not found:
            missing.append(f"{rel}: 锚点缺失 {anchor[:40]}")
    if missing:
        return False, f"FAILED: {len(missing)}/{len(entries)} anchors", "\n".join(missing)
    return True, f"OK: {len(entries)} anchors", ""


def _step_result(key: str, anchors_file: Path | None) -> tuple[bool, str, str]:
    py = sys.executable
    if key == "ast":
        return step_ast()
    if key == "unit":
        return step_cmd([py, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-t", "."])
    if key == "eval":
        return step_cmd([py, "-m", "tests.eval_agent"])
    if key == "prompt":
        return step_cmd([py, "-m", "unittest", "tests.test_prompt_hygiene", "tests.test_prompt_version", "-v"])
    if key == "diff":
        return step_cmd(["git", "-C", str(ROOT), "diff", "--check"])
    if key == "secret":
        return scan_secrets()
    if key == "anchors":
        return step_anchors(anchors_file)
    return False, f"FAILED: 未知步骤 {key}", ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="本地一键自检（零第三方依赖）")
    ap.add_argument("--anchors-file", type=Path, help="追加锚点核对文件")
    ap.add_argument("--only", action="append", choices=[k for k, _ in STEPS],
                    help="只跑指定步骤，可重复；与 --anchors-file 互斥")
    args = ap.parse_args(argv)

    if args.only and args.anchors_file:
        print("参数错误：--only 与 --anchors-file 互斥", file=sys.stderr)
        return 2
    if args.only and "anchors" in args.only:
        print("参数错误：anchors 步骤需配合 --anchors-file", file=sys.stderr)
        return 2

    selected = set(args.only) if args.only else set(DEFAULT_ONLY)
    if args.anchors_file:
        selected.add("anchors")

    failed: list[str] = []
    for key, label in STEPS:
        if key not in selected:
            continue
        print(f"=== {label} ===", flush=True)
        ok, summary, raw = _step_result(key, args.anchors_file)
        print(summary, flush=True)
        if not ok:
            if raw:
                print(raw, flush=True)
            failed.append(label)

    if failed:
        print("FAILED: " + "、".join(failed))
        return 1
    print("OK: 全部步骤通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
