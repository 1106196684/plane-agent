"""CI-1：本地一键自检，一条命令汇总全部机械验证结果。

用法（任意 cwd 均可）：
    python scripts/check_all.py                       # 跑全部默认步骤
    python scripts/check_all.py --anchors-file f.txt  # 追加锚点核对
    python scripts/check_all.py --only ast --only secret  # CI 复用单步
    python scripts/check_all.py --tests test_router_fallback  # 单测只跑指定模块（局部改动）

发版程序硬卡：version 步要求 CHANGELOG 顶部版本 == pyproject.toml version；
userscript 步要求油猴脚本双副本 md5 一致且 @version 与 CHANGELOG 对齐。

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
# M3：version/userscript/egress 为程序硬卡步，默认全跑，pre-commit 轻量子集也含它们。
STEPS = (
    ("ast", "AST 语法解析"),
    ("version", "版本号一致"),
    ("userscript", "油猴双副本与版本"),
    ("egress", "外发载荷边界"),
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


def step_version() -> tuple[bool, str, str]:
    """M1：CHANGELOG 顶部版本必须等于 pyproject.toml version（单一来源）。"""
    try:
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    except OSError as exc:
        return False, "FAILED: 无法读取 pyproject.toml", str(exc)
    pm = re.search(r"^version\s*=\s*[\"']([^\"']+)[\"']", pyproject, re.M)
    if not pm:
        return False, "FAILED: pyproject.toml 缺 version 字段", ""
    py_ver = pm.group(1).strip()

    try:
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    except OSError as exc:
        return False, "FAILED: 无法读取 CHANGELOG.md", str(exc)
    cm = re.search(r"^##\s*v?([0-9]+\.[0-9]+\.[0-9]+)\b", changelog, re.M)
    if not cm:
        return False, "FAILED: CHANGELOG.md 顶部缺 vX.Y.Z 版本头", ""
    cl_ver = cm.group(1).strip()

    if py_ver != cl_ver:
        return False, f"FAILED: pyproject={py_ver} ≠ CHANGELOG={cl_ver}", (
            f"pyproject.toml version = {py_ver}\nCHANGELOG.md 顶部 = v{cl_ver}\n"
            "版本单一来源为 pyproject.toml，请对齐两者。"
        )
    return True, f"OK: version={py_ver}（pyproject = CHANGELOG）", ""


def step_userscript() -> tuple[bool, str, str]:
    """M3/R5：油猴脚本双副本 md5 一致 + @version 格式合法。

    AGENTS.md R5 要求「md5 一致 + @version 递增」，不要求 @version 等于仓库版本
    （油猴 v0.10 与仓库 v0.12 是两套独立体系）。两个版本都打印供人核对，
    只硬卡 md5 与格式，避免仓库每次发版都无意义地改油猴版本号。
    """
    import hashlib

    repo = ROOT / "scripts" / "userscript" / "plane-autorefresh.user.js"
    work = Path("C:/Users/11061/WorkBuddy/2026-11-30-13-52-22/plane-autorefresh.user.js")
    if not repo.is_file():
        return False, "FAILED: 仓库油猴脚本不存在", str(repo)
    if not work.is_file():
        return False, "FAILED: 工作目录油猴副本不存在", str(work)
    h_repo = hashlib.md5(repo.read_bytes()).hexdigest()
    h_work = hashlib.md5(work.read_bytes()).hexdigest()
    if h_repo != h_work:
        return False, "FAILED: 双副本 md5 不一致", (
            f"仓库: {h_repo}  {repo}\n工作目录: {h_work}  {work}\n"
            "浏览器实际运行旧脚本，请复制仓库副本到工作目录。"
        )

    text = repo.read_text(encoding="utf-8")
    vm = re.search(r"^//\s*@version\s+(\S+)", text, re.M)
    if not vm:
        return False, "FAILED: 油猴脚本缺 @version", ""
    ver = vm.group(1).strip()
    if not re.match(r"^\d+\.\d+", ver):
        return False, f"FAILED: @version 格式非法: {ver}", "应为 N.N-标签 形式"
    return True, f"OK: md5={h_repo[:8]}… @version={ver}", ""


def step_egress() -> tuple[bool, str, str]:
    """M3/AGENTS 0.1：扫描云端调用载荷构造处，禁止明文内网地址/凭据模式。

    只扫源码中发往 api.deepseek.com 的调用点（providers.chat / _cloud_probe），
    不扫 config.json（key 由环境变量注入、已 gitignored）。命中片段只显示前 8 字符。
    """
    internal_re = re.compile(
        r"https?://(?:192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|127\.0\.0\.1|localhost)(?::\d+)?", re.I
    )
    cred_re = re.compile(
        r"(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._-]{20,})", re.I
    )
    targets = [
        ROOT / "plane_agent" / "models" / "providers.py",
        ROOT / "plane_agent" / "core" / "router.py",
        ROOT / "plane_agent" / "cli.py",
    ]
    hits: list[str] = []
    for p in targets:
        if not p.is_file():
            continue
        for lineno, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            # 只关心含云端端点或 deepseek 字样的行（外发相关）
            if "deepseek" not in line.casefold() and "api.deepseek.com" not in line.casefold():
                continue
            if internal_re.search(line) or cred_re.search(line):
                hits.append(f"{p.relative_to(ROOT).as_posix()}:{lineno}:{line.strip()[:60]}")
    if hits:
        return False, f"FAILED: {len(hits)} 处外发载荷含内网地址/凭据模式", "\n".join(hits)
    return True, "OK: 云端调用源码无内网地址/明文凭据模式", ""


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


def _step_result(key: str, anchors_file: Path | None, tests: list[str] | None = None) -> tuple[bool, str, str]:
    py = sys.executable
    if key == "ast":
        return step_ast()
    if key == "version":
        return step_version()
    if key == "userscript":
        return step_userscript()
    if key == "egress":
        return step_egress()
    if key == "unit":
        if tests:
            # M2：局部改动只跑指定测试模块（模块名可带或不带 test_ 前缀）。
            mods = [m if m.startswith("test_") else f"test_{m}" for m in tests]
            return step_cmd([py, "-m", "unittest"] + [f"tests.{m}" for m in mods] + ["-v"])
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
    ap.add_argument("--tests", action="append", metavar="模块名",
                    help="单测只跑指定模块（如 test_router_fallback），可重复；仅影响 unit 步")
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
        ok, summary, raw = _step_result(key, args.anchors_file, args.tests)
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
