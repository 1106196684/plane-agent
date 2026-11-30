"""plane-agent 统一入口：doctor / once / watch。"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .adapter.plane import PlaneClient
from .core.config import load_config, validate
from .core.state import StateStore
from .core.worker import Worker
from .executors import available as available_executors
from .models import gateway, providers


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


def _probe_llm(cfg: dict) -> dict:
    llm_cfg = cfg.get("llm", {})
    base = llm_cfg.get("base_url", "").rstrip("/")
    model = llm_cfg.get("default_model", "")
    try:
        names = providers.list_models(base, llm_cfg.get("api_key", ""))
        return {
            "reachable": True,
            "base_url": base,
            "models": names,
            "configured_model": model,
            "model_available": model in names,
        }
    except Exception as exc:  # noqa: BLE001
        return {"reachable": False, "base_url": base, "error": str(exc)[:200]}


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
        "poll_seconds": cfg.get("agent", {}).get("poll_seconds"),
        "projects": rows,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


class _FileLock:
    def __init__(self, path: Path, max_age: int = 900) -> None:
        self.path = path
        self.max_age = max_age

    def acquire(self) -> bool:
        try:
            if self.path.exists() and time.time() - self.path.stat().st_mtime < self.max_age:
                return False
            self.path.write_text(str(os.getpid()), encoding="utf-8")
            return True
        except OSError:
            return True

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

    # 本地 LLM 且是 llm 执行器时，预检 + 确保模型已加载
    if cfg.get("executor") == "llm":
        llm_cfg = cfg.get("llm", {})
        base = llm_cfg.get("base_url", "")
        if gateway.is_local_endpoint(base):
            model = llm_cfg.get("default_model", "")
            if not gateway.ensure_model(cfg, model):
                logging.getLogger("plane-agent").warning("模型 %s 加载失败，仍尝试执行", model)

    return worker.run_once()


def main(argv: list[str] | None = None) -> None:
    _setup_logging()
    parser = argparse.ArgumentParser(prog="plane-agent", description="Plane CE AI worker")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", help="配置文件路径（默认 config.yaml 或 $PLANE_AGENT_CONFIG）")
    parser.add_argument("--data-dir", help="状态库目录（默认 ./state 或 $PLANE_AGENT_DATA_DIR）")
    sub = parser.add_subparsers(dest="mode")

    sub.add_parser("doctor", help="自检配置、token、连通性与待处理工单")
    sub.add_parser("once", help="跑一轮就退出")
    p_watch = sub.add_parser("watch", help="持续轮询")
    p_watch.add_argument("--interval", type=int, help="轮询秒数，覆盖配置")

    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.data_dir:
        os.environ["PLANE_AGENT_DATA_DIR"] = args.data_dir

    if args.mode == "doctor":
        doctor(cfg)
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
        lock = _FileLock(_data_dir(cfg) / "agent.lock")
        log = logging.getLogger("plane-agent")
        log.info("worker 启动 executor=%s interval=%ds", cfg.get("executor"), interval)
        while True:
            if not lock.acquire():
                log.info("另一个 worker 正在跑，本轮跳过")
                time.sleep(interval)
                continue
            try:
                n = run_once(cfg)
                if n:
                    log.info("本轮处理 %d 条", n)
            except Exception as exc:  # noqa: BLE001
                log.error("轮询异常: %s", exc)
            finally:
                lock.release()
            time.sleep(interval)


if __name__ == "__main__":
    main()
