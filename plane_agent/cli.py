"""plane-agent 统一入口：doctor / status / once / watch / trace / unload。"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .adapter.plane import PlaneClient
from .core.config import load_config, validate
from .core import resources
from .core.state import StateStore
from .core.worker import Worker
from .executors import available as available_executors
from .models import gateway, providers
from .models.gateway import get_gateway


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")


def _data_dir(cfg: dict) -> Path:
    d = Path(os.environ.get("PLANE_AGENT_DATA_DIR", Path.cwd() / "state"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _probe_llm(cfg: dict, *, base_url: str | None = None, api_key: str | None = None,
               model: str | None = None) -> dict:
    """探测一个 LLM 端点的连通性与模型在列状态（永不抛异常）。

    NET-4：新增可选端点参数以探测云端 provider；不传时完全沿用全局 llm 配置，
    保持既有 doctor / test_cli_observability 行为不变。
    """
    llm_cfg = cfg.get("llm", {})
    base = (base_url if base_url is not None else llm_cfg.get("base_url", "")).rstrip("/")
    key = api_key if api_key is not None else llm_cfg.get("api_key", "")
    wanted = model if model is not None else llm_cfg.get("default_model", "")
    try:
        names = providers.list_models(base, key)
        return {
            "reachable": True,
            "base_url": base,
            "models": names,
            "configured_model": wanted,
            "model_available": any(gateway.same_model_id(wanted, name) for name in names),
        }
    except Exception as exc:  # noqa: BLE001
        return {"reachable": False, "base_url": base, "error": str(exc)[:200]}


def _cloud_probe(cfg: dict) -> dict | None:
    """NET-4：从配置推断 DeepSeek 云端端点并返回探测结果；未配置则返回 None。

    key 优先级：route.api_key > providers.deepseek_api_key（环境变量注入）。
    不打印/不返回任何 key，仅返回端点、模型与在列状态。
    """
    api_key = ""
    base = ""
    model = ""
    for route in cfg.get("routes", []) or []:
        if isinstance(route, dict) and gateway.is_cloud_route(route):
            base = str(route.get("base_url") or "").strip()
            model = str(route.get("model") or "").strip()
            api_key = str(route.get("api_key") or "").strip()
            break
    agent = cfg.get("agent") or {}
    if not base:
        base = str(agent.get("research_fallback_base_url") or "").strip()
        model = model or str(agent.get("research_fallback_model") or "").strip()
        api_key = api_key or str(agent.get("research_fallback_api_key") or "").strip()
    if not base:
        # 没有显式云端路由时，仍探测已通过环境变量注入的 DeepSeek key。
        key_env = str((cfg.get("providers") or {}).get("deepseek_api_key") or "").strip()
        if key_env:
            base = "https://api.deepseek.com"
            model = "deepseek-flash"
            api_key = key_env
    if not base:
        return None
    result = _probe_llm(cfg, base_url=base, api_key=api_key, model=model)
    result["key_configured"] = bool(api_key)
    return result


def trace(cfg: dict, run_id: int | None) -> None:
    """OPT-4：按时序打印某次 run 的事件；无 id 时列最近 5 次 run。"""
    store = StateStore(_data_dir(cfg) / "agent.db")
    if run_id is None:
        runs = store.recent_runs(5)
        if not runs:
            print("暂无 run 记录。")
            return
        print("最近 run：")
        for r in runs:
            print(
                f"  #{r['id']} {r.get('created_at') or ''} "
                f"{r.get('status') or ''} {r.get('error_kind') or ''} "
                f"issue={str(r.get('issue_id') or '')[:12]}"
            )
        print("用法：plane-agent trace <run_id> 查看该次事件。")
        return

    events = store.events(run_id)
    print(f"run #{run_id} 事件（{len(events)} 条）：")
    for e in events:
        extra = []
        if e.get("model"):
            extra.append(f"model={e['model']}")
        if e.get("prompt_ver"):
            extra.append(f"pv={e['prompt_ver']}")
        suffix = (" " + " ".join(extra)) if extra else ""
        print(
            f"  [{e['id']}] {e.get('created_at') or ''} {e['kind']}{suffix} "
            f"issue={str(e.get('issue_id') or '')[:12]} {e.get('payload') or ''}"
        )
    # MEM-7：资源/模型事件没有 run_id，单独列出，便于排障"为什么这轮没动"。
    RESOURCE_KINDS = ("resource_defer", "model_unload", "model_load", "model_load_failed")
    res_events = store.events_by_kinds(RESOURCE_KINDS, limit=30)
    if res_events:
        print(f"\n资源/模型事件（最近 {len(res_events)} 条）：")
        for e in res_events:
            print(
                f"  [{e['id']}] {e.get('created_at') or ''} {e['kind']} "
                f"{e.get('payload') or ''}"
            )


def _gate_config_report(cfg: dict) -> dict:
    """GATE-1：报告当前生效阈值及每项是显式配置还是隐式默认。"""
    from plane_agent.core.config import _default_cfg, get_resource_gate, get_idle_unload

    effective = get_resource_gate(cfg)
    defaults = _default_cfg()["agent"]["resource_gate"]
    explicit = ((cfg.get("agent") or {}).get("resource_gate") or {})
    sources = {k: ("explicit" if k in explicit else "default") for k in effective}
    idle = get_idle_unload(cfg)
    idle_defaults = _default_cfg()["local_model"]["idle_unload"]
    idle_explicit = ((cfg.get("local_model") or {}).get("idle_unload") or {})
    return {
        "resource_gate": {
            "effective": effective,
            "source": sources,
            "note": "source=default 表示未在 config 显式配置，取 _default_cfg 默认值",
        },
        "idle_unload": {
            "effective": idle,
            "source": {k: ("explicit" if k in idle_explicit else "default") for k in idle},
        },
        "vram_threshold_basis": (
            "min_free_vram_mb = 模型权重 + 上下文 KV cache + 安全余量；"
            f"当前 {effective['min_free_vram_mb']}MB"
        ),
    }


def _safe_loaded_vram_mb(cfg: dict) -> int:
    """GATE-2c：doctor/status 读占用量的防御包装，异常一律按 0，不阻断自检。"""
    try:
        return int(get_gateway(cfg).loaded_agent_vram_mb(cfg) or 0)
    except Exception:  # noqa: BLE001
        return 0


# P1（STATUS-1）：defer 事件作为「当前原因」的时效窗口。超过窗口只当历史，不进状态行。
DEFER_FRESH_WINDOW_SEC = 600
# 时钟回拨容差：事件时间略晚于 now 仍视为新鲜，避免 NTP 校时把刚写的事件判成未来。
_DEFER_FUTURE_TOLERANCE_SEC = 60
# LOCK-3：连续抢锁失败达到该次数后，INFO 升级为 WARNING，让沉默停摆可见。
SKIP_WARN_THRESHOLD = 10
# LOCK-1：陈旧锁超时阈值单一来源，_FileLock 默认值与 status 展示共用。
LOCK_MAX_AGE_SEC = 900


def _defer_event_freshness(
    event: dict | None, now: datetime | None = None,
) -> tuple[bool, str | None]:
    """返回 (事件是否在时效窗口内, 事件本地时间字符串)。

    created_at 由 SQLite datetime('now') 写入，是 UTC；必须按 UTC 解析，
    与本地时间直接比较会差 8 小时，导致全部事件被误判为未来而永不展示。
    解析失败一律按过期处理：宁可不标历史原因，也不拿坏时间戳误导用户。

    now 仅供测试注入，须为 aware datetime；生产不传取当前 UTC。
    """
    if not event:
        return False, None
    try:
        raw = str(event.get("created_at") or "")[:19]
        dt_utc = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return False, None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    age = (now - dt_utc).total_seconds()
    fresh = -_DEFER_FUTURE_TOLERANCE_SEC <= age <= DEFER_FRESH_WINDOW_SEC
    return fresh, dt_utc.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def doctor(cfg: dict) -> None:
    plane = PlaneClient(
        cfg["plane"]["base_url"],
        cfg["plane"]["workspace_slug"],
        cfg["plane"]["api_token"],
    )
    me = plane.me()
    projects = plane.projects(cfg.get("agent", {}).get("project_ids"))
    store = StateStore(_data_dir(cfg) / "agent.db")
    bot_id = cfg["plane"]["agent_user_id"]

    rows = []
    for project in projects:
        states = plane.states(project["id"])
        issues = plane.issues(project["id"])
        mine = [i for i in issues if bot_id in (i.get("assignees") or [])]
        group_by_state = {s["id"]: s.get("group") for s in states}
        pending = [
            i
            for i in mine
            if group_by_state.get(i.get("state")) in {"backlog", "unstarted"}
            and not (store.get_issue(i["id"]) or {}).get("done")
        ]
        rows.append(
            {
                "project": f"{project.get('identifier')} {project['name']}",
                "issues_total": len(issues),
                "assigned_to_agent": len(mine),
                "pending": [
                    f"{project.get('identifier')}-{i.get('sequence_id')} {i['name']}" for i in pending
                ],
            }
        )

    # MEM-7：资源快照 + 闸门判定 + 当前 agent-owned 模型，便于排障"为什么没领工单"。
    snapshot = resources.take_snapshot(cfg)
    gate_state = resources.gate_state_from_json(store.meta_get("resource_gate_state"))
    decision, _ = resources.evaluate_gate(snapshot, cfg, state=gate_state, now=time.time())
    result = {
        "version": __version__,
        "agent": {
            "name": cfg.get("agent", {}).get("name"),
            "user_id": bot_id,
            "email": me.get("email"),
        },
        "executor": cfg.get("executor"),
        "model": cfg.get("llm", {}).get("default_model") if cfg.get("executor") == "llm" else None,
        "llm_endpoint": _probe_llm(cfg) if cfg.get("executor") == "llm" else None,
        # NET-4：云端端点并列输出；未配置时为 null，不影响既有字段。
        "cloud_endpoint": _cloud_probe(cfg) if cfg.get("executor") == "llm" else None,
        "poll_seconds": cfg.get("agent", {}).get("poll_seconds"),
        "resources": {
            "snapshot": {
                "ram_free_mb": snapshot.ram_free_mb,
                "ram_total_mb": snapshot.ram_total_mb,
                "vram_free_mb": snapshot.vram_free_mb,
                "vram_total_mb": snapshot.vram_total_mb,
                "available_ram": snapshot.available_ram,
                "available_vram": snapshot.available_vram,
                "reason": snapshot.reason,
            },
            "gate": {"allowed": decision.allowed, "reason": decision.reason},
            # GATE-1：打印当前生效阈值 + 隐式默认/显式配置标记，避免"不知道有门槛"。
            "gate_config": _gate_config_report(cfg),
            "loaded_agent_models": get_gateway(cfg).loaded_agent_models(cfg),
            # GATE-2c：agent 已加载占用 + 判定净余量，供 trace/doctor 对账。
            # int() 归一：占用查询异常/非整数返回值不得让 doctor 崩溃。
            "agent_loaded_vram_mb": _safe_loaded_vram_mb(cfg),
            "net_free_vram_mb": (
                (snapshot.vram_free_mb or 0) + _safe_loaded_vram_mb(cfg)
                if snapshot.vram_available and snapshot.vram_free_mb is not None
                else None
            ),
        },
        "projects": rows,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


def status(cfg: dict, *, now: datetime | None = None) -> None:
    """GATE-6 + P1：三行内人话状态，不新建业务判定逻辑。

    P1（STATUS-1）一致性口径：
    - 第三行数字一律取「同一次实时采样」的裸显存/占用/净余量，不再从 defer 事件取；
      旧事件 payload 缺 net_free_mb 会触发「事件裸显存 + 实时占用」的口径混用，
      同屏出现「显存不足」与「净余量够」的矛盾即源于此。
    - defer 事件只作第二行的历史标注，且必须在时效窗口内；过期不显示。
    - created_at 是 UTC，按 UTC 解析后转本地时间展示，禁止与本地时间直接比较。

    now 仅供测试注入；生产调用不传。
    """
    from plane_agent.core.config import get_resource_gate
    from plane_agent.core.health import probe_health
    from plane_agent.core.state import StateStore

    state, reason = probe_health(cfg)
    gate = get_resource_gate(cfg)
    store = StateStore(_data_dir(cfg) / "agent.db")
    defer_events = store.events_by_kinds(("model_deferred_vram",), limit=1)
    last_defer = defer_events[-1] if defer_events else None
    fresh, event_local_time = _defer_event_freshness(last_defer, now=now)

    # 同一次实时采样：三个数字来自同一时刻、同一口径，互不拼凑。
    snap = resources.take_snapshot(cfg)
    vram_free = snap.vram_free_mb
    owned_vram = _safe_loaded_vram_mb(cfg)
    net_free = (
        int(vram_free) + owned_vram
        if snap.available_vram and vram_free is not None
        else None
    )

    # 第一行：实时健康状态（Plane / 模型 / RAM / 待命）。
    print(f"状态: {state} | {reason}")
    # 第二行：仅时效窗口内的显存后置才标注，并明确写出「最近一次」与时间。
    if fresh and last_defer:
        try:
            payload = json.loads(last_defer.get("payload") or "{}")
            print(
                f"原因: 最近一次显存后置 {event_local_time}"
                f"（当时裸显存 {payload.get('vram_free_mb')}MB"
                f" / 需 {payload.get('required_mb')}MB）"
            )
        except (ValueError, TypeError):
            print(f"原因: {reason}")
    else:
        print(f"原因: {reason}")
    # 第三行：实时资源三值，标签带「当前」与第二行的「当时」区分时间维度。
    print(
        f"阈值: 显存需 {gate['min_free_vram_mb']}MB"
        f" / RAM 门槛 {gate['min_free_ram_mb']}MB"
        f" | 当前裸显存 {vram_free}MB + agent占用 {owned_vram}MB = 净 {net_free}MB"
    )
    # LOCK-3：锁状态行——复用 LOCK-1 的活性判定，不新建第二套口径。
    lock_path = _data_dir(cfg) / "agent.lock"
    lock_pid = _read_lock_pid(lock_path) if lock_path.exists() else None
    if lock_pid is not None:
        try:
            lock_age = int(time.time() - lock_path.stat().st_mtime)
        except OSError:  # 展示瞬间锁被释放：按 0 秒，不中断 status
            lock_age = 0
        alive = _pid_alive(lock_pid)
        print(
            f"锁: PID {lock_pid}（{'存活' if alive else '已退出，陈旧'}）"
            f" | 锁龄 {lock_age}s / 超时 {LOCK_MAX_AGE_SEC}s"
            f" | {'正常持有' if alive else '下轮自动接管'}"
        )
    else:
        print("锁: 空闲（无有效持锁 PID）")


# LOCK-1：锁活性校验。锁文件内容是持锁进程 PID；旧实现只看 mtime，
# 进程被强杀/崩溃后残留锁会让整个系统沉默停摆至 max_age（默认 15 分钟）。
def _read_lock_pid(path: Path) -> int | None:
    """读锁内 PID；坏内容/无权限一律返回 None，按陈旧锁处理。"""
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


def _pid_alive(pid: int) -> bool:
    """判断 PID 是否存活。查询失败保守按「存活」处理，避免误抢活锁造成双跑。

    Windows 不可用 os.kill(pid, 0)：该调用会走 TerminateProcess(pid, 0)，
    真的把目标进程结束掉。用 OpenProcess + GetExitCodeProcess 只读判定。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not handle:
                # ERROR_ACCESS_DENIED=5：进程存在但无权限，保守当存活；
                # 其余（含 INVALID_PARAMETER=87）视为不存在。
                return ctypes.get_last_error() == 5
            try:
                code = ctypes.c_ulong()
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                return bool(ok) and code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:  # 含 PermissionError：保守当存活
        return True


class _FileLock:
    def __init__(self, path: Path, max_age: int = LOCK_MAX_AGE_SEC) -> None:
        self.path = path
        self.max_age = max_age

    def acquire(self) -> bool:
        try:
            if self.path.exists():
                age = time.time() - self.path.stat().st_mtime
                if age < self.max_age:
                    pid = _read_lock_pid(self.path)
                    if pid is not None and _pid_alive(pid):
                        return False
                    # 死 PID / 坏内容：陈旧锁，留痕后立即接管，不再干等超时。
                    self._record_stale_lock(pid, age)
                # 超时或陈旧：覆写接管。
            self.path.write_text(str(os.getpid()), encoding="utf-8")
            return True
        except OSError:
            return True

    def _record_stale_lock(self, dead_pid: int | None, age: float) -> None:
        """陈旧锁接管留痕；观测失败不得阻断接管（沿用 log_event 失败语义）。"""
        try:
            store = StateStore(self.path.parent / "agent.db")
            try:
                store.log_event("stale_lock_recovered", payload={
                    "dead_pid": dead_pid if dead_pid is not None else "",
                    "age_sec": round(age, 1),
                    "max_age_sec": self.max_age,
                    "new_pid": os.getpid(),
                })
            finally:
                store.close()
        except Exception:  # noqa: BLE001
            logging.getLogger("plane-agent").warning("stale_lock_recovered 事件写入失败")

    def release(self) -> None:
        try:
            self.path.unlink()
        except OSError:
            pass


def run_once(cfg: dict) -> int:
    plane = PlaneClient(
        cfg["plane"]["base_url"],
        cfg["plane"]["workspace_slug"],
        cfg["plane"]["api_token"],
    )
    store = StateStore(_data_dir(cfg) / "agent.db")
    worker = Worker(cfg, plane, store)
    return worker.run_once()


def _release_token(sem: threading.BoundedSemaphore) -> None:
    """归还令牌；满额时忽略——多次 webhook 合并为一次唤醒是设计预期。"""
    try:
        sem.release()
    except ValueError:
        pass


def run_watch(
    cfg: dict,
    interval: int,
    *,
    wakeup_sem: threading.BoundedSemaphore | None = None,
    lock=None,
    runner=None,
) -> None:
    """常驻轮询循环。webhook 只提供令牌（提前 tick），不改变任何执行判据。

    WH-2 令牌语义：acquire(timeout=interval) 拿令牌 → lock.acquire() 竞争文件锁 →
    成功才跑 run_once。拿不到锁时把令牌还回去，并独立 sleep 退避，既不丢唤醒也不空转。

    API-3 空闲拉长：连续 idle_threshold 轮无处理后，等待间隔切到 idle_interval；
    webhook 令牌仍会提前唤醒（acquire 拿到令牌立即返回），有活时立即恢复基础 interval。
    """
    sem = wakeup_sem if wakeup_sem is not None else threading.BoundedSemaphore(1)
    file_lock = lock if lock is not None else _FileLock(_data_dir(cfg) / "agent.lock")
    run = runner if runner is not None else run_once
    log = logging.getLogger("plane-agent")
    skip_streak = 0
    idle_streak = 0
    agent_cfg = cfg.get("agent") or {}
    idle_interval = max(interval, int(agent_cfg.get("idle_poll_seconds", 60)))
    idle_threshold = max(1, int(agent_cfg.get("idle_poll_after_rounds", 4)))
    wait_sec = interval
    while True:
        got_token = sem.acquire(timeout=wait_sec)
        if not file_lock.acquire():
            skip_streak += 1
            # LOCK-3：前 9 次保持 INFO，第 10 次起升级 WARNING——
            # 死锁停摆最长 15 分钟，不能全程只有 INFO 沉默跳过。
            if skip_streak >= SKIP_WARN_THRESHOLD:
                log.warning("连续 %d 轮抢锁失败（持锁 PID 可能已退出），本轮跳过", skip_streak)
            else:
                log.info("另一个 worker 正在跑，本轮跳过")
            # 令牌原样归还：并发时 webhook 唤醒不丢；下一轮 acquire 会立即拿到。
            if got_token:
                _release_token(sem)
            time.sleep(wait_sec)
            continue
        skip_streak = 0
        # webhook 显式唤醒视为「可能有活」，立刻用基础间隔检查，不继承空闲拉长。
        if got_token:
            idle_streak = 0
        try:
            n = run(cfg)
            if n:
                log.info("本轮处理 %d 条", n)
                idle_streak = 0
            else:
                idle_streak += 1
        except Exception as exc:  # noqa: BLE001
            log.error("轮询异常: %s", exc)
            idle_streak = 0  # 异常时保守用基础间隔，避免故障被空闲拉长掩盖
        finally:
            file_lock.release()
        wait_sec = idle_interval if idle_streak >= idle_threshold else interval


def main(argv: list[str] | None = None) -> None:
    _setup_logging()
    parser = argparse.ArgumentParser(prog="plane-agent", description="Plane CE AI worker")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", help="配置文件路径（默认 config.yaml 或 $PLANE_AGENT_CONFIG）")
    parser.add_argument("--data-dir", help="状态库目录（默认 ./state 或 $PLANE_AGENT_DATA_DIR）")
    sub = parser.add_subparsers(dest="mode")

    sub.add_parser("doctor", help="自检配置、token、连通性与待处理工单")
    sub.add_parser("status", help="三行内查看 agent 当前状态与生效阈值")
    sub.add_parser("once", help="跑一轮就退出")
    p_watch = sub.add_parser("watch", help="持续轮询")
    p_watch.add_argument("--interval", type=int, help="轮询秒数，覆盖配置")
    p_trace = sub.add_parser("trace", help="按时序打印某次 run 的事件")
    p_trace.add_argument("run_id", nargs="?", type=int, help="run id；省略则列出最近 5 次 run")
    p_unload = sub.add_parser("unload", help="卸载模型：默认只卸 agent-owned；--all --yes 才全量")
    p_unload.add_argument("--all", dest="unload_all", action="store_true", help="卸载全部已加载模型（危险）")
    p_unload.add_argument("--yes", action="store_true", help="与 --all 同时提供才允许全量卸载")

    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.data_dir:
        os.environ["PLANE_AGENT_DATA_DIR"] = args.data_dir

    if args.mode == "doctor":
        doctor(cfg)
        return

    if args.mode == "status":
        status(cfg)
        return

    if args.mode == "trace":
        trace(cfg, args.run_id)
        return

    if args.mode == "unload":
        gw = get_gateway(cfg)
        if args.unload_all:
            if not args.yes:
                sys.exit("全量卸载需要显式 --all --yes；仅卸载 agent 模型请不带参数")
            unloaded = gw.unload_all(cfg)
            print(json.dumps({"unloaded": unloaded}, ensure_ascii=False))
        else:
            unloaded = gw.unload_agent_models(cfg)
            print(json.dumps({"unloaded": unloaded}, ensure_ascii=False))
        return

    missing = validate(cfg)
    if missing:
        sys.exit("缺少配置：\n  - " + "\n  - ".join(missing))

    if args.mode == "once":
        lock = _FileLock(_data_dir(cfg) / "agent.lock")
        if not lock.acquire():
            print("另一个 worker 正在跑，本轮跳过")
            return
        try:
            run_once(cfg)
        finally:
            lock.release()
        return

    if args.mode == "watch":
        interval = args.interval or int(cfg.get("agent", {}).get("poll_seconds", 15))
        log = logging.getLogger("plane-agent")
        log.info("worker 启动 executor=%s interval=%ds", cfg.get("executor"), interval)

        # WH-2：令牌容量 1，webhook 多次投递合并成下一轮一次 run_once。
        wakeup_sem = threading.BoundedSemaphore(1)
        receiver = None
        webhook_cfg = cfg.get("webhook") or {}
        if webhook_cfg.get("enabled"):
            from .adapter.webhook import WebhookReceiver

            def _wakeup() -> None:
                _release_token(wakeup_sem)

            try:
                receiver = WebhookReceiver(
                    cfg, _wakeup, _data_dir(cfg) / "webhook.db"
                )
                receiver.start()
            except Exception as exc:  # noqa: BLE001
                log.error("webhook 接收器启动失败，退回纯轮询: %s", exc)
                if receiver is not None:
                    receiver.stop()
                receiver = None

        try:
            run_watch(cfg, interval, wakeup_sem=wakeup_sem)
        finally:
            if receiver is not None:
                receiver.stop()


if __name__ == "__main__":
    main()
