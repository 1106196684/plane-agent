"""Windows 计划任务入口：依赖就绪才跑一轮 plane-agent。

LM Studio 与 Docker 由用户手动启动；本脚本只做三件事：
1. 探测 Plane / LM Studio 是否可达 —— 任一不可达就静默跳过，绝不污染工单
2. 补注入用户级 TAVILY_API_KEY（计划任务进程可能没刷新用户环境变量）
3. 调用 plane_agent once，日志写到 state/auto_run.log

不会启动 LM Studio / Docker，也不会改它们的任何配置。
"""
from __future__ import annotations

import logging
import os
import sys
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

_LOG_DIR = BASE / "state"
_LOG_DIR.mkdir(parents=True, exist_ok=True)
os.environ["PLANE_AGENT_DATA_DIR"] = str(_LOG_DIR)

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.FileHandler(_LOG_DIR / "auto_run.log", encoding="utf-8")],
)
log = logging.getLogger("plane-agent.auto")


def _inject_user_key() -> None:
    """计划任务进程可能没刷新用户环境变量，直接从注册表补读 key。"""
    if os.environ.get("TAVILY_API_KEY"):
        return
    try:
        import winreg  # noqa: PLC0415 - Windows 专用入口

        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ)
        try:
            val, _ = winreg.QueryValueEx(key, "TAVILY_API_KEY")
            if val:
                os.environ["TAVILY_API_KEY"] = val
                log.info("已注入 Tavily key (len=%d)", len(val))
        finally:
            winreg.CloseKey(key)
    except Exception as exc:  # noqa: BLE001
        log.warning("读取用户环境变量失败: %s", exc)


def _plane_ready(cfg: dict) -> bool:
    try:
        from plane_agent.adapter.plane import PlaneClient

        PlaneClient(
            cfg["plane"]["base_url"],
            cfg["plane"]["workspace_slug"],
            cfg["plane"]["api_token"],
        ).me()
        return True
    except Exception as exc:  # noqa: BLE001
        log.info("Plane 未就绪，跳过本轮: %s", str(exc)[:160])
        return False


def _lm_ready(cfg: dict) -> bool:
    if cfg.get("executor") != "llm":
        return True
    llm = cfg.get("llm", {})
    base = llm.get("base_url", "").rstrip("/")
    try:
        req = urllib.request.Request(
            base + "/models",
            headers={"Authorization": "Bearer " + llm.get("api_key", "")},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status == 200
    except Exception as exc:  # noqa: BLE001
        log.info("LM Studio 未就绪，跳过本轮: %s", str(exc)[:160])
        return False


def main() -> None:
    _inject_user_key()

    from plane_agent.cli import _FileLock, run_once
    from plane_agent.core.config import load_config, validate

    cfg_path = BASE / "config.json"
    cfg = load_config(cfg_path)
    missing = validate(cfg)
    if missing:
        log.error("配置缺失，跳过本轮: %s", missing)
        return
    if not _plane_ready(cfg):
        return
    if not _lm_ready(cfg):
        return

    lock = _FileLock(_LOG_DIR / "agent.lock")
    if not lock.acquire():
        log.info("另一个 worker 正在跑，跳过本轮")
        return
    try:
        n = run_once(cfg)
        log.info("本轮处理 %d 条", n)
    except Exception as exc:  # noqa: BLE001
        log.exception("本轮异常: %s", exc)
    finally:
        lock.release()


if __name__ == "__main__":
    main()
