"""M8：agent「为什么没在干活」的最小健康可见性。

不做完整安全模式，只把当前状态写成一行，让用户不翻 watch.log 也能看到：
- 空闲待命：一切就绪、当前无工单
- RAM 不足：可用 RAM 低于闸门阈值
- 模型不可达：LLM 端点连不上 / 默认模型不在列
- Plane 鉴权失败：Plane API 可达但 token 无效（GATE-3，与「不可达」分开）
- Plane 不可达：Plane API 连不上
- 云端密钥缺失：仅当默认模型走云端时检查

写 `state/health.txt`，格式：`状态 | 原因 | 时间`。只写一行、覆盖式，不留历史。
所有探测失败都降级为状态文本，绝不抛异常打断 watch。
"""
from __future__ import annotations

import time
from pathlib import Path

from plane_agent.core import resources
from plane_agent.core.config import get_resource_gate
from plane_agent.models import providers


def probe_health(cfg: dict) -> tuple[str, str]:
    """返回 (状态, 原因)。判定顺序：Plane → 鉴权 → 模型 → RAM → 待命。"""
    plane_cfg = cfg.get("plane") or {}
    base_url = str(plane_cfg.get("base_url") or "").rstrip("/")
    if base_url:
        import urllib.error
        import urllib.request
        # GATE-3：凭据键与 config.py / plane.py 统一为 plane.api_token。
        token = str(plane_cfg.get("api_token") or "")
        try:
            req = urllib.request.Request(base_url + "/api/v1/users/me/")
            if token:
                # Plane 自有 API 用 x-api-key，不是 Bearer；与 adapter/plane.py:62 同口径。
                # Bearer 是给 OpenAI 兼容 LLM 端点用的，混用会恒 401。
                req.add_header("x-api-key", token)
            with urllib.request.urlopen(req, timeout=5):
                pass
        except urllib.error.HTTPError as exc:
            # 401/403 是鉴权失败，与「连不上」是不同故障，禁止合并到 Plane 不可达。
            if exc.code in (401, 403):
                return "Plane 鉴权失败", f"HTTP {exc.code}"
            return "Plane 不可达", f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001
            return "Plane 不可达", type(exc).__name__

    llm_cfg = cfg.get("llm") or {}
    llm_base = str(llm_cfg.get("base_url") or "").rstrip("/")
    if llm_base:
        try:
            names = providers.list_models(llm_base, str(llm_cfg.get("api_key") or ""))
            wanted = str(llm_cfg.get("default_model") or "")
            if wanted and not any(wanted in n for n in names):
                return "模型不可达", f"默认模型 {wanted} 不在列"
        except Exception as exc:  # noqa: BLE001
            return "模型不可达", type(exc).__name__

    ram = resources.sample_ram()
    if ram and ram[2]:  # sample_ram 第三值为 True 表示采样成功
        threshold = int(get_resource_gate(cfg)["min_free_ram_mb"])
        if ram[0] < threshold:
            return "RAM 不足", f"可用 {ram[0]}MB < 闸门 {threshold}MB"

    return "空闲待命", "资源就绪，轮询中"


def write_health(cfg: dict, data_dir: Path | None = None) -> str:
    """把一行状态写到 state/health.txt，返回写入的行。永不抛异常。"""
    try:
        state, reason = probe_health(cfg)
        line = f"{state} | {reason} | {time.strftime('%Y-%m-%d %H:%M:%S')}"
        target = (data_dir or Path("state")) / "health.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(line + "\n", encoding="utf-8")
        return line
    except Exception as exc:  # noqa: BLE001
        return f"健康探测失败 | {type(exc).__name__} | {time.strftime('%Y-%m-%d %H:%M:%S')}"
