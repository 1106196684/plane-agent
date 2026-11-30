"""模型网关：按需加载本地模型（LM Studio），并为云端 provider 留出回退位。

8GB 显存装不下两个大模型，所以按「当前工单需要哪个模型」动态加载：
- 已加载 → 直接用
- 未加载 → lms load --gpu max --parallel 1 --ttl ...
云端 provider（DeepSeek 等）不经过本地加载逻辑。
"""

from __future__ import annotations

import logging
import os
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
    """卸载所有已加载模型，释放显存。"""
    try:
        _lms_run(lms, ["unload", "--all"], timeout=120)
    except Exception as exc:  # noqa: BLE001
        log.warning("lms unload --all 失败: %s", exc)


def ensure_model(cfg: dict, model: str) -> bool:
    """确保 model 已加载进显存。未启用本地加载或非本地 endpoint 时直接返回 True。

    关键：加载目标模型前先卸载其它已加载模型。8GB 显存装不下两个 7-8B 模型，
    lms load 不会自动卸载旧模型，叠加会触发 OOM/CPU offload。
    """
    lm_cfg = cfg.get("local_model", {})
    if not lm_cfg.get("enabled", True):
        return True
    lms = find_lms(cfg)
    if lms is None:
        log.info("未找到 lms，跳过本地模型加载（可能用云端 provider）")
        return True
    if model_loaded(lms, model):
        return True

    # 目标模型未加载 → 先卸载所有其它模型，再加载目标，保证单模型驻留
    unload_all(lms)

    context = int(lm_cfg.get("context_length", 8192))
    parallel = int(lm_cfg.get("parallel", 1))
    ttl = int(lm_cfg.get("ttl_seconds", 28800))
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
