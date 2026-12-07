"""资源采样与准入闸门（MEM-1 / MEM-2）。

设计边界：
- 采样只读配置白名单，不读取环境变量值，不打印任何敏感信息。
- RAM 用标准库 ctypes 调 GlobalMemoryStatusEx；非 Windows 平台直接降级。
- VRAM 用 argv 列表调 nvidia-smi（shell=False）；失败一律降级，不阻断 agent。
- 闸门判定是纯函数：状态由调用方持久化（worker 用 StateStore.meta），本模块不碰 IO 之外的东西。
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
from dataclasses import dataclass

log = logging.getLogger("plane-agent")
_CREATE_NO_WINDOW = 0x08000000
_MB = 1024 * 1024


@dataclass(frozen=True)
class ResourceSnapshot:
    ram_free_mb: int
    ram_total_mb: int
    vram_free_mb: int | None
    vram_total_mb: int | None
    available_ram: bool
    available_vram: bool
    reason: str = ""


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reason: str
    snapshot: ResourceSnapshot


@dataclass(frozen=True)
class GateState:
    """闸门跨轮状态：first_free_at 用于持续空闲判定，deferred_at 用于 cooldown 日志。"""

    first_free_at: float | None = None
    deferred_at: float | None = None


def gate_state_to_json(state: GateState) -> str:
    return json.dumps(
        {"first_free_at": state.first_free_at, "deferred_at": state.deferred_at},
        ensure_ascii=False,
    )


def gate_state_from_json(raw: str | None) -> GateState:
    if not raw:
        return GateState()
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return GateState()
        return GateState(
            first_free_at=float(obj["first_free_at"]) if obj.get("first_free_at") is not None else None,
            deferred_at=float(obj["deferred_at"]) if obj.get("deferred_at") is not None else None,
        )
    except (ValueError, TypeError, KeyError):
        return GateState()


def _ram_status() -> tuple[int, int] | None:
    """返回 (可用 MB, 总 MB)；非 Windows 或调用失败返回 None。"""
    if os.name != "nt":
        return None

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    stat = MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
    if not ok:
        return None
    return int(stat.ullAvailPhys // _MB), int(stat.ullTotalPhys // _MB)


def sample_ram() -> tuple[int, int, bool]:
    """采样 RAM；失败返回 (0, 0, False)，只告警一次。"""
    try:
        status = _ram_status()
        if status is not None:
            return status[0], status[1], True
    except Exception as exc:  # noqa: BLE001
        log.warning("RAM 采样失败，闸门 fail-open: %s", type(exc).__name__)
    return 0, 0, False


def sample_vram(cfg: dict) -> tuple[int | None, int | None, bool]:
    """采样指定 GPU 的显存；任何失败都降级为 (None, None, False)。"""
    rc = cfg.get("resources", {})
    bin_name = str(rc.get("nvidia_smi_bin") or "").strip() or "nvidia-smi"
    gpu_index = int(rc.get("gpu_index", 0))
    timeout = int(rc.get("nvidia_smi_timeout_seconds", 5))
    args = [
        bin_name,
        f"--id={gpu_index}",
        "--query-gpu=memory.used,memory.total",
        "--format=csv,noheader,nounits",
    ]
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"nvidia-smi exit={proc.returncode}")
        first = (proc.stdout or "").strip().splitlines()
        if not first:
            raise ValueError("nvidia-smi empty output")
        used_s, total_s = [p.strip() for p in first[0].split(",")[:2]]
        used, total = int(used_s), int(total_s)
        if total <= 0:
            raise ValueError("nvidia-smi invalid total")
        return max(0, total - used), total, True
    except Exception as exc:  # noqa: BLE001
        # 只记异常类型，不带路径/输出，避免泄露本机布局或命令参数中的敏感值。
        log.warning("VRAM 采样失败，降级为 RAM-only: %s", type(exc).__name__)
        return None, None, False


def take_snapshot(cfg: dict) -> ResourceSnapshot:
    """采集一次资源快照；采样失败不抛异常。"""
    ram_free, ram_total, ram_ok = sample_ram()
    vram_free, vram_total, vram_ok = sample_vram(cfg)
    reasons: list[str] = []
    if not ram_ok:
        reasons.append("ram_unavailable")
    if not vram_ok:
        reasons.append("vram_unavailable")
    return ResourceSnapshot(
        ram_free_mb=ram_free,
        ram_total_mb=ram_total,
        vram_free_mb=vram_free if vram_ok else None,
        vram_total_mb=vram_total if vram_ok else None,
        available_ram=ram_ok,
        available_vram=vram_ok,
        reason="+".join(reasons),
    )


def evaluate_gate(
    snapshot: ResourceSnapshot, cfg: dict, *, state: GateState, now: float
) -> tuple[GateDecision, GateState]:
    """按快照与配置判定是否允许本轮执行。

    返回 (decision, new_state)。new_state 由调用方持久化；本函数不写磁盘。

    判定顺序：disabled → RAM fail-open → RAM 阈值 → 持续空闲。

    GATE-2a：VRAM 判定已从本函数移除，改到 worker._ensure_model 加载前。
    原因：此处是每轮 run 开头，agent 模型可能仍加载着（keep_alive），读到的是
    被自身占用后的余量；加载前判才能拿到真实余量，与「加载后仍留够工作空间」
    的门槛口径一致。RAM 与是否加载模型无关，仍在此提前拦截。

    资源不达标会清 first_free_at；仅「达标但持续时间不足」保留 first_free_at。
    拒绝时不改 deferred_at，由调用方写完 defer 事件后再打点。
    """
    from .config import get_resource_gate

    gc = get_resource_gate(cfg)
    if not gc.get("enabled", True):
        return GateDecision(True, "disabled", snapshot), GateState()

    min_ram = int(gc["min_free_ram_mb"])
    hold_seconds = int(gc["require_free_seconds"])

    def reject(reason: str) -> tuple[GateDecision, GateState]:
        """资源不达标：清 first_free_at，保留 deferred_at 供 cooldown 判定。"""
        return GateDecision(False, reason, snapshot), GateState(None, state.deferred_at)

    # RAM 采样失败：放行，避免 agent 永久停摆。
    if not snapshot.available_ram:
        return GateDecision(True, "ram_unavailable_fail_open", snapshot), GateState(
            state.first_free_at, None
        )

    if snapshot.ram_free_mb < min_ram:
        return reject("ram_low")

    # GATE-2a：VRAM 判定移到 worker._ensure_model 加载前；此处不再判 vram_low。
    # reason 后缀保留 vram 采样可用性标记，便于 doctor/trace 归因。
    suffix = "" if (snapshot.available_vram and snapshot.vram_free_mb is not None) else "+vram_unavailable"

    # 到这里 RAM 达标，检查持续空闲。
    if hold_seconds <= 0:
        return GateDecision(True, "free_sustained" + suffix, snapshot), GateState(
            state.first_free_at, None
        )
    if state.first_free_at is None:
        return GateDecision(False, "free_not_sustained" + suffix, snapshot), GateState(
            now, state.deferred_at
        )
    if now - state.first_free_at < hold_seconds:
        return GateDecision(False, "free_not_sustained" + suffix, snapshot), state
    return GateDecision(True, "free_sustained" + suffix, snapshot), GateState(
        state.first_free_at, None
    )


def should_log_defer(state: GateState, cfg: dict, now: float) -> bool:
    """cooldown 判定：阻塞期内按 cooldown_seconds 限流日志。"""
    from .config import get_resource_gate

    gc = get_resource_gate(cfg)
    if gc.get("log_every_check", False):
        return True
    if state.deferred_at is None:
        return True
    cooldown = int(gc["cooldown_seconds"])
    return now - state.deferred_at >= cooldown


def vram_can_load(
    cfg: dict, vram_free_mb: int | None, vram_available: bool, *,
    agent_loaded_vram_mb: int = 0,
) -> tuple[bool, int, int | None]:
    """GATE-2a + 2c：VRAM 判据（单点收口，纯函数）。

    GATE-2c 修正显存重复计算：判据值统一为
        net_free = 裸 vram_free + agent-owned 已加载占用
    可加载 ⇔ net_free >= 门槛。
    - 目标模型未加载（agent_loaded_vram_mb=0）：退化为裸 free 判，
      「显存不够就不加载、把显存让给游戏」的完整语义保留；
    - 目标模型已加载（多轮 reflection/reply keep_alive）：裸 free 里
      已扣掉自身占用，加回后得到「剔除自身后的真实外部余量」，
      避免把同一份显存既算已花掉又算剩余不足 → 自锁。

    门槛 `min_free_vram_mb` = 模型权重 + 上下文 KV cache + 安全余量，
    即「加载完仍留得下工作空间」的总余量，不是单纯权重大小。
    注意：门槛数值按权重估算，实测占用可能更高（见 GATE-2c 交付说明待定项）。

    采样失败按 fail-open 放行（与 RAM 采样失败同口径），避免 agent 永久停摆。
    返回 (是否可加载, 门槛 MB, net_free MB)；采样失败时 net_free 为 None。
    """
    from .config import get_resource_gate

    threshold = int(get_resource_gate(cfg)["min_free_vram_mb"])
    if not vram_available or vram_free_mb is None:
        return True, threshold, None
    net_free = int(vram_free_mb) + max(0, int(agent_loaded_vram_mb or 0))
    return net_free >= threshold, threshold, net_free


def mark_defer_logged(state: GateState, now: float) -> GateState:
    """写完 defer 事件后打点，供 should_log_defer 限流。"""
    return GateState(state.first_free_at, now)
