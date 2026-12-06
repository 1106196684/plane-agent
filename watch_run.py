"""Windows 计划任务入口：常驻 watch + 内嵌 webhook 接收器。

与 auto_run.py 同源约定：
- 计划任务进程可能没刷新用户环境变量，直接从注册表补读 secret / token；
- 不启动 LM Studio / Docker，不改任何外部配置；
- 依赖就绪探测：Plane 不可达时仍启动 watch（watch 内部会兜底轮询），
  但 webhook 接收器需要 secret，缺失时 cli.py 会退回纯轮询。

用法：pythonw watch_run.py
"""
from __future__ import annotations

import logging
import os
import sys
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
    handlers=[logging.FileHandler(_LOG_DIR / "watch.log", encoding="utf-8")],
)
log = logging.getLogger("plane-agent.watch")

# 从 HKCU\Environment 补读的键（不回显值）
_ENV_KEYS = (
    "TAVILY_API_KEY",
    "PLANE_WEBHOOK_SECRET",
    "PLANE_AGENT_SSE_TOKEN",
)


def _inject_user_env() -> None:
    try:
        import winreg  # noqa: PLC0415 - Windows 专用入口

        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ)
        try:
            for name in _ENV_KEYS:
                if os.environ.get(name):
                    continue
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                except FileNotFoundError:
                    log.warning("用户环境变量缺失: %s", name)
                    continue
                if val:
                    os.environ[name] = val
                    log.info("已注入用户环境变量 %s (len=%d)", name, len(val))
        finally:
            winreg.CloseKey(key)
    except Exception as exc:  # noqa: BLE001
        log.warning("读取用户环境变量失败: %s", exc)


def _start_health_reporter(cfg: dict) -> None:
    """M8：每 60 秒把「为什么没在干活」写成一行 state/health.txt。

    独立于 watch 主循环，探测失败只降级为文本，不打断 watch。
    """
    import threading

    from plane_agent.core.health import write_health

    def loop() -> None:
        while True:
            line = write_health(cfg, _LOG_DIR)
            log.info("health: %s", line)
            threading.Event().wait(60)

    try:
        write_health(cfg, _LOG_DIR)  # 启动即写一行，用户无需等第一个 60s
        threading.Thread(target=loop, name="health", daemon=True).start()
    except Exception as exc:  # noqa: BLE001
        log.warning("健康状态线程启动失败: %s", type(exc).__name__)


def main() -> None:
    _inject_user_env()
    from plane_agent.cli import load_config
    from plane_agent.cli import main as cli_main

    try:
        _start_health_reporter(load_config())
    except Exception as exc:  # noqa: BLE001
        log.warning("健康状态初始化失败: %s", type(exc).__name__)
    cli_main(["watch"])


if __name__ == "__main__":
    main()
