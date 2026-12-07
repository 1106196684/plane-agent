"""LM Studio 网关实现：原 gateway.py 逻辑原样保留，仅接入 ModelGateway 接口。"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Optional

from .gateway_base import ModelGateway
from .gateway_common import (
    _match_agent_model,
    agent_model_ids,
    is_cloud_model,
    is_cloud_route,
    is_local_endpoint,
)

log = logging.getLogger("plane-agent")

CREATE_NO_WINDOW = 0x08000000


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


# lms ps 表格边框/表头行，解析时跳过；identifier 允许字母数字与 . _ / - : 。
_PS_BORDER_RE = re.compile(r"^\s*[╭╰┌└├┼┤╮╯│┬┴┼+\-=]+")
_PS_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/\-:]*")
_PS_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?\s*[KMGT]i?B?$", re.I)
_PS_NOISE = {
    "MODEL", "STATE", "STATUS", "SIZE", "PID", "KEY", "ID", "IDENTIFIER",
    "LOADED", "RUNNING", "MODELID", "CONTEXT",
}


def _size_to_mb(token: str) -> int:
    """把 lms ps 的 size token（如 `5.2GiB` / `4096MiB`）转 MB，失败返回 0。"""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]i?)B?", token.strip(), re.I)
    if not match:
        return 0
    value = float(match.group(1))
    unit = match.group(2).upper().rstrip("I")
    factor = {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}.get(unit, 0)
    return int(value * factor)


def _parse_loaded_vram(stdout: str, agent_ids: list[str]) -> int:
    """GATE-2c：按行解析 lms ps，累计 agent-owned 行的 size 列（MB）。

    与 _parse_loaded_identifiers 共用 token 化规则；size token 由 _PS_SIZE_RE
    识别，只认同一行的第一个 size。格式无法解析或全无 size 时返回 0（退化为
    裸 free 判），绝不 fallback 到 unload --all 或阻断 agent。
    """
    if not agent_ids:
        return 0
    total = 0
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line or _PS_BORDER_RE.match(line):
            continue
        tokens = _PS_TOKEN_RE.findall(line)
        size_mb = 0
        for token in tokens:
            if _PS_SIZE_RE.match(token):
                size_mb = _size_to_mb(token)
                break
        if size_mb <= 0:
            continue
        if any(
            _match_agent_model(token, agent_ids)
            for token in tokens
            if token.upper() not in _PS_NOISE and len(token) >= 4
            and not token.isdigit() and not _PS_SIZE_RE.match(token)
        ):
            total += size_mb
    return total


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


class LmsGateway(ModelGateway):
    """把原有模块级函数原样包装成接口实现，逻辑零改动。"""

    def is_available(self, cfg: dict) -> bool:
        return find_lms(cfg) is not None

    def ensure_model(self, cfg: dict, model: str) -> bool:
        return ensure_model(cfg, model)

    def loaded_agent_models(self, cfg: dict) -> list[str]:
        return loaded_agent_models(cfg)

    def loaded_agent_vram_mb(self, cfg: dict) -> int:
        """GATE-2c：lms ps 的 agent-owned 占用；lms 缺失/ps 失败返回 0。LMS 真机未验。"""
        lms = find_lms(cfg)
        if lms is None:
            return 0
        try:
            proc = _lms_run(lms, ["ps"], timeout=60)
            if proc.returncode != 0:
                return 0
            return _parse_loaded_vram(proc.stdout or "", agent_model_ids(cfg))
        except Exception as exc:  # noqa: BLE001
            log.warning("读取 lms 显存占用失败: %s", type(exc).__name__)
            return 0

    def unload_agent_models(self, cfg: dict, keep: str | None = None) -> list[str]:
        return unload_agent_models(cfg, keep=keep)

    def unload_all(self, cfg: dict) -> list[str]:
        lms = find_lms(cfg)
        if lms is None:
            return []
        unload_all(lms)
        return ["*"]

    def model_ids(self, cfg: dict) -> list[str]:
        return agent_model_ids(cfg)

    def local_endpoint(self, cfg: dict) -> bool:
        return is_local_endpoint(str(cfg.get("llm", {}).get("base_url", "")))
