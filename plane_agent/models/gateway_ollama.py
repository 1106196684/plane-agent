"""Ollama 网关实现：生命周期走原生 API，聊天仍走 providers.py 的兼容端点。

- `/api/ps`       → 已加载模型（JSON，含 expires_at / size_vram）
- `/api/chat`     → keep_alive 加载 / 续租 / 卸载；agent 看不到原生端点
- `/v1/chat/...`  → 聊天与工具调用，由 providers.py 统一负责
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

from .gateway_base import ModelGateway
from .gateway_common import (
    _match_agent_model,
    agent_model_ids,
    is_cloud_model,
    is_local_endpoint,
    same_model_id,
)

log = logging.getLogger("plane-agent")


def _native_base(cfg: dict) -> str:
    explicit = str(cfg.get("local_model", {}).get("ollama_base_url") or "").strip()
    if explicit:
        return explicit.rstrip("/")
    base = str(cfg.get("llm", {}).get("base_url") or "http://127.0.0.1:11434/v1").rstrip("/")
    return base[:-3].rstrip("/") if base.endswith("/v1") else base


def _keep_alive(cfg: dict) -> str:
    ttl = int(cfg.get("local_model", {}).get("ttl_seconds", 900) or 0)
    if ttl <= 0:
        return "0"
    if ttl >= 3600 and ttl % 3600 == 0:
        return f"{ttl // 3600}h"
    if ttl >= 60 and ttl % 60 == 0:
        return f"{ttl // 60}m"
    return f"{ttl}s"


def _get_json(url: str, timeout: int = 10) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def _post_json(url: str, payload: dict, timeout: int = 60) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def _chat_keep_alive(base: str, model: str, keep_alive: str, timeout: int = 60) -> bool:
    """短请求触发模型加载/续租/卸载，避免启动额外的 CLI 进程。"""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "stream": False,
        "keep_alive": keep_alive,
        "options": {"num_predict": 1},
    }
    try:
        _post_json(base + "/api/chat", payload, timeout=timeout)
        return True
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
        log.warning("Ollama keep_alive=%s 失败 model=%s: %s", keep_alive, model, type(exc).__name__)
        return False


def _loaded_ps(base: str) -> list[dict]:
    """/api/ps 原始条目；查询失败返回空列表，供 name / vram 两个消费方共用。"""
    try:
        data = _get_json(base + "/api/ps")
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError) as exc:
        log.warning("Ollama /api/ps 失败: %s", type(exc).__name__)
        return []
    return [m for m in (data.get("models") or []) if isinstance(m, dict)]


def _loaded_names(base: str) -> list[str]:
    return [str(m.get("name") or "") for m in _loaded_ps(base) if m.get("name")]


class OllamaGateway(ModelGateway):
    def is_available(self, cfg: dict) -> bool:
        try:
            _get_json(_native_base(cfg) + "/api/tags", timeout=5)
            return True
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
            return False

    def ensure_model(self, cfg: dict, model: str) -> bool:
        lm_cfg = cfg.get("local_model", {})
        if not lm_cfg.get("enabled", True):
            return True
        if is_cloud_model(cfg, model):
            log.info("模型 %s 属云端 provider，跳过本地加载", model)
            return True
        base = _native_base(cfg)
        loaded = _loaded_names(base)
        keep_alive = _keep_alive(cfg)
        if any(same_model_id(model, name) for name in loaded):
            # 已加载也要续租，否则 TTL 到期后下一轮才被动发现。
            return _chat_keep_alive(base, model, keep_alive)
        self.unload_agent_models(cfg, keep=model)
        log.info("Ollama 加载 %s（keep_alive=%s）", model, keep_alive)
        return _chat_keep_alive(base, model, keep_alive)

    def loaded_agent_models(self, cfg: dict) -> list[str]:
        ids = agent_model_ids(cfg)
        return [name for name in _loaded_names(_native_base(cfg)) if _match_agent_model(name, ids)]

    def loaded_agent_vram_mb(self, cfg: dict) -> int:
        """GATE-2c：/api/ps 的 size_vram（字节→MB 向下取整），只累计 agent-owned。"""
        ids = agent_model_ids(cfg)
        if not ids:
            return 0
        total_bytes = 0
        for item in _loaded_ps(_native_base(cfg)):
            name = str(item.get("name") or "")
            if not name or not _match_agent_model(name, ids):
                continue
            try:
                size = int(item.get("size_vram") or 0)
            except (TypeError, ValueError):
                continue
            if size > 0:
                total_bytes += size
        return total_bytes // (1024 * 1024)

    def unload_agent_models(self, cfg: dict, keep: str | None = None) -> list[str]:
        lm_cfg = cfg.get("local_model", {})
        if not lm_cfg.get("enabled", True):
            return []
        ids = agent_model_ids(cfg)
        if not ids:
            return []
        base = _native_base(cfg)
        attempted: list[str] = []
        for name in _loaded_names(base):
            match = _match_agent_model(name, ids)
            if not match:
                continue
            if keep and (same_model_id(name, keep) or _match_agent_model(name, [keep])):
                continue
            if _chat_keep_alive(base, name, "0"):
                attempted.append(name)
                log.info("Ollama 定向卸载 %s (match=%s)", name, match)
        return attempted

    def unload_all(self, cfg: dict) -> list[str]:
        base = _native_base(cfg)
        attempted: list[str] = []
        for name in _loaded_names(base):
            if _chat_keep_alive(base, name, "0"):
                attempted.append(name)
        return attempted

    def model_ids(self, cfg: dict) -> list[str]:
        return agent_model_ids(cfg)

    def local_endpoint(self, cfg: dict) -> bool:
        return is_local_endpoint(str(cfg.get("llm", {}).get("base_url", "")))
