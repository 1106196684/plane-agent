"""模型网关：按需加载本地模型（LM Studio），并为云端 provider 留出回退位。

8GB 显存装不下两个大模型，所以按「当前工单需要哪个模型」动态加载：
- 已加载 → 直接用
- 未加载 → lms load --gpu max --parallel 1 --ttl ...
云端 provider（DeepSeek 等）不经过本地加载逻辑。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Optional

log = logging.getLogger("plane-agent")

CREATE_NO_WINDOW = 0x08000000


def is_local_endpoint(base_url: str) -> bool:
    return "127.0.0.1" in base_url or "localhost" in base_url


def find_lms(cfg: dict) -> Optional[Path]:
    """定位 lms 可执行文件。显式配置优先，否则走默认路径。"""
    explicit = (cfg.get("local_model", {}).get("lms_bin") or "").strip()
    if explicit:
        p = Path(explicit)
        return p if p.exists() else None
    candidates = [
        Path(os.environ.get("USERPROFILE", "")) / ".lmstudio" / "bin" / "lms.exe",
        Path(os.environ.get("USERPROFILE", "")) / ".lmstudio" / "bin" / "lms",
        Path("/usr/local/bin/lms"),
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def _lms_run(lms: Path, args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(lms), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def model_loaded(lms: Path, model: str) -> bool:
    try:
        proc = _lms_run(lms, ["ps"], timeout=60)
        return model in (proc.stdout or "")
    except Exception as exc:  # noqa: BLE001
        log.warning("lms ps 失败: %s", exc)
        return False


def unload_all(lms: Path) -> None:
    """卸载所有已加载模型，释放显存。

    仅用于显式手动全量卸载（CLI `unload --all --yes`）或显式开启
    `local_model.unload_others_before_load`；idle/busy 路径一律走
    `unload_agent_models`，不得调用本函数。
    """
    try:
        _lms_run(lms, ["unload", "--all"], timeout=120)
    except Exception as exc:  # noqa: BLE001
        log.warning("lms unload --all 失败: %s", exc)


def is_cloud_route(route: dict) -> bool:
    """NET-5：显式配了非本地 provider 或云端 base_url 的路由 = 云端路由。

    判据取 route 自身的声明，不用全局 llm.base_url——全局保持本地、
    仅某条调研路由切云端时也必须正确识别。
    """
    if not isinstance(route, dict):
        return False
    provider = str(route.get("provider") or "").strip().casefold()
    if provider and provider != "local":
        return True
    base = str(route.get("base_url") or "").strip()
    return bool(base) and not is_local_endpoint(base)


def agent_model_ids(cfg: dict) -> list[str]:
    """返回 plane-agent 可能加载的模型 ID 集合（去重、保序）。

    来源：llm.default_model / agent.triage_model / routes[].model /
    local_model.extra_agent_models。空值忽略。

    NET-5：云端路由的 model（如 deepseek-flash）不进本地集合——它不是
    lms 能加载的本地模型，也不该被 idle/busy 定向卸载尝试。
    """
    ids: list[str] = []

    def add(value: object) -> None:
        name = str(value or "").strip()
        if name and name not in ids:
            ids.append(name)

    add(cfg.get("llm", {}).get("default_model"))
    add(cfg.get("agent", {}).get("triage_model"))
    for route in cfg.get("routes", []) or []:
        if isinstance(route, dict) and not is_cloud_route(route):
            add(route.get("model"))
    extra = cfg.get("local_model", {}).get("extra_agent_models", []) or []
    if isinstance(extra, list):
        for name in extra:
            add(name)
    return ids


def is_cloud_model(cfg: dict, model: str) -> bool:
    """NET-5：model 是否属于云端路由/兜底 provider（不该走本地 lms load）。"""
    name = str(model or "").strip()
    if not name:
        return False
    for route in cfg.get("routes", []) or []:
        if isinstance(route, dict) and is_cloud_route(route):
            if str(route.get("model") or "").strip() == name:
                return True
    agent = cfg.get("agent") or {}
    provider = str(agent.get("research_fallback_provider") or "").strip().casefold()
    if provider and provider != "local":
        return True
    base = str(agent.get("research_fallback_base_url") or "").strip()
    if base and not is_local_endpoint(base):
        return True
    return False


# lms ps 表格边框/表头行，解析时跳过；identifier 允许字母数字与 . _ / - : 。
_PS_BORDER_RE = re.compile(r"^\s*[╭╰┌└├┼┤╮╯│┬┴┼+\-=]+")
_PS_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/\-:]*")
_PS_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?\s*[KMGT]i?B?$", re.I)
_PS_NOISE = {
    "MODEL", "STATE", "STATUS", "SIZE", "PID", "KEY", "ID", "IDENTIFIER",
    "LOADED", "RUNNING", "MODELID", "CONTEXT",
}


def _parse_loaded_identifiers(stdout: str) -> list[str]:
    """从 lms ps 输出中抽取已加载模型 identifier（去重保序）。

    按 token 排除表头/状态/尺寸字段，而非整行前缀判断——后者会把 `model-a`
    这类以 model 开头的合法 identifier 误判成表头。无法解析时返回空列表，
    定向卸载走 no-op，绝不 fallback 到 unload --all。
    """
    found: list[str] = []
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line or _PS_BORDER_RE.match(line):
            continue
        for token in _PS_TOKEN_RE.findall(line):
            if token.upper() in _PS_NOISE:
                continue
            if len(token) < 4 or token.isdigit() or _PS_SIZE_RE.match(token):
                continue
            if token not in found:
                found.append(token)
    return found


def loaded_agent_models(cfg: dict) -> list[str]:
    """返回 lms ps 中可见的 agent-owned 模型 identifier（观测用，不卸载）。"""
    lms = find_lms(cfg)
    if lms is None:
        return []
    try:
        proc = _lms_run(lms, ["ps"], timeout=60)
        if proc.returncode != 0:
            return []
        agent_ids = agent_model_ids(cfg)
        return [
            ident for ident in _parse_loaded_identifiers(proc.stdout or "")
            if _match_agent_model(ident, agent_ids)
        ]
    except Exception as exc:  # noqa: BLE001
        log.warning("读取已加载模型失败: %s", type(exc).__name__)
        return []


def _match_agent_model(identifier: str, agent_ids: list[str]) -> str:
    """返回匹配类型 exact / partial / ''（未命中）。

    partial 要求配置名作为完整 segment 出现在 identifier 中（前后是边界字符），
    且配置名至少 6 字符，避免 `qwen` 这类短前缀误伤用户手动加载的模型。
    """
    if identifier in agent_ids:
        return "exact"
    for name in agent_ids:
        if len(name) < 6:
            continue
        pattern = r"(?:^|[/:\-])" + re.escape(name) + r"(?:$|[/:\-])"
        if re.search(pattern, identifier, re.I):
            return "partial"
    return ""


def unload_agent_models(cfg: dict, keep: str | None = None) -> list[str]:
    """只卸载 lms ps 中可见且属于 agent-owned 集合的模型。

    keep 非空时跳过该模型（及其 partial 命中）。返回实际尝试卸载的 identifier。
    lms ps 失败或格式无法解析时返回 []，不抛异常、不 fallback 到 unload --all。
    """
    lm_cfg = cfg.get("local_model", {})
    if not lm_cfg.get("enabled", True):
        return []
    lms = find_lms(cfg)
    if lms is None:
        log.info("未找到 lms，跳过定向卸载")
        return []
    agent_ids = agent_model_ids(cfg)
    if not agent_ids:
        return []

    try:
        proc = _lms_run(lms, ["ps"], timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(f"exit={proc.returncode}")
        loaded = _parse_loaded_identifiers(proc.stdout or "")
    except Exception as exc:  # noqa: BLE001
        log.warning("lms ps 失败，定向卸载 no-op（不执行 unload --all）: %s", type(exc).__name__)
        return []

    attempted: list[str] = []
    for identifier in loaded:
        match = _match_agent_model(identifier, agent_ids)
        if not match:
            continue
        if keep and (identifier == keep or _match_agent_model(identifier, [keep])):
            continue
        try:
            result = _lms_run(lms, ["unload", identifier], timeout=120)
            if result.returncode == 0:
                attempted.append(identifier)
                log.info("定向卸载 %s (match=%s)", identifier, match)
            else:
                log.warning("卸载 %s 失败 (exit=%d)", identifier, result.returncode)
        except Exception as exc:  # noqa: BLE001
            log.warning("卸载 %s 异常: %s", identifier, type(exc).__name__)
    return attempted


def ensure_model(cfg: dict, model: str) -> bool:
    """确保 model 已加载进显存。未启用本地加载或非本地 endpoint 时直接返回 True。

    关键：加载目标模型前先卸载其它已加载模型。8GB 显存装不下两个 7-8B 模型，
    lms load 不会自动卸载旧模型，叠加会触发 OOM/CPU offload。

    NET-5：云端路由模型（如 deepseek-flash）直接返回 True，不尝试 lms load——
    避免 600s 超时 + 虚假 model_load_failed + 无谓卸载本地模型。
    """
    lm_cfg = cfg.get("local_model", {})
    if not lm_cfg.get("enabled", True):
        return True
    if is_cloud_model(cfg, model):
        log.info("模型 %s 属云端 provider，跳过本地加载", model)
        return True
    lms = find_lms(cfg)
    if lms is None:
        log.info("未找到 lms，跳过本地模型加载（可能用云端 provider）")
        return True
    if model_loaded(lms, model):
        return True

    # 目标模型未加载 → 先卸载旧模型，再加载目标，保证单模型驻留。
    # MEM-4：默认只卸载 agent 自己加载的模型；显式开启开关才保留旧的全量卸载语义。
    if lm_cfg.get("unload_others_before_load", False):
        unload_all(lms)
    else:
        unload_agent_models(cfg, keep=model)

    context = int(lm_cfg.get("context_length", 8192))
    parallel = int(lm_cfg.get("parallel", 1))
    ttl = int(lm_cfg.get("ttl_seconds", 900))
    gpu = lm_cfg.get("gpu", "max")
    log.info("model %s 未加载，先卸载旧模型再 lms load (--gpu %s --parallel %d --ttl %d)", model, gpu, parallel, ttl)
    try:
        load = _lms_run(
            lms,
            [
                "load",
                model,
                "--gpu",
                gpu,
                "--context-length",
                str(context),
                "--parallel",
                str(parallel),
                "--ttl",
                str(ttl),
                "-y",
            ],
            timeout=600,
        )
        if load.returncode != 0:
            log.error("load 失败: %s", (load.stderr or load.stdout or "").strip()[:200])
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        log.error("ensure_model 异常: %s", exc)
        return False
