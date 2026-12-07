"""LOCK-1/3/4：锁活性校验、陈旧接管、status 锁状态行、连续跳过告警。

真实故障：进程被强杀后 state/agent.lock 残留死 PID，旧实现只看 mtime，
系统沉默停摆 15 分钟。本文件用端到端场景钉死「死 PID 立即接管」，
并用变异体对照确认测试不是假绿。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from plane_agent import cli
from plane_agent.core.config import _default_cfg
from plane_agent.core.resources import ResourceSnapshot
from plane_agent.core.state import StateStore

DEAD_PID = 999999  # 本机不可能存在的 PID


class TestFileLockLiveness(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.lock_path = Path(self.dir) / "agent.lock"

    def _write_lock(self, pid: int | str, age_sec: int = 0) -> None:
        self.lock_path.write_text(str(pid), encoding="utf-8")
        if age_sec:
            old = time.time() - age_sec
            os.utime(self.lock_path, (old, old))

    def test_dead_pid_lock_is_taken_over_immediately(self):
        """端到端：持锁进程已退出 → 新 worker 立即接管，不等 900s。"""
        self._write_lock(DEAD_PID, age_sec=5)
        lock = cli._FileLock(self.lock_path)
        self.assertTrue(lock.acquire())
        self.assertEqual(cli._read_lock_pid(self.lock_path), os.getpid())
        lock.release()
        self.assertFalse(self.lock_path.exists())

    def test_live_pid_lock_is_respected(self):
        """活锁不得被抢：用当前测试进程 PID，模拟另一个活跃 worker。"""
        self._write_lock(os.getpid(), age_sec=5)
        lock = cli._FileLock(self.lock_path)
        self.assertFalse(lock.acquire())
        self.assertEqual(cli._read_lock_pid(self.lock_path), os.getpid())

    def test_expired_lock_still_taken_over(self):
        """旧语义保留：超过 max_age 的锁无条件接管。"""
        self._write_lock(os.getpid(), age_sec=cli.LOCK_MAX_AGE_SEC + 10)
        self.assertTrue(cli._FileLock(self.lock_path).acquire())

    def test_malformed_pid_treated_as_stale(self):
        self._write_lock("not-a-pid", age_sec=5)
        self.assertTrue(cli._FileLock(self.lock_path).acquire())

    def test_stale_recovery_event_written(self):
        self._write_lock(DEAD_PID, age_sec=5)
        lock = cli._FileLock(self.lock_path)
        lock.acquire()
        store = StateStore(Path(self.dir) / "agent.db")
        self.addCleanup(store.close)
        events = store.events_by_kinds(("stale_lock_recovered",))
        self.assertEqual(len(events), 1)
        # _safe_payload 把值统一转成字符串存储
        payload = json.loads(events[0]["payload"])
        self.assertEqual(payload["dead_pid"], str(DEAD_PID))
        self.assertEqual(payload["new_pid"], str(os.getpid()))
        self.assertEqual(payload["max_age_sec"], str(cli.LOCK_MAX_AGE_SEC))
        lock.release()

    def test_event_write_failure_does_not_block_takeover(self):
        """观测失败不得阻断主流程（沿用 log_event 失败语义）。"""
        self._write_lock(DEAD_PID, age_sec=5)
        with patch("plane_agent.cli.StateStore", side_effect=RuntimeError("db down")):
            self.assertTrue(cli._FileLock(self.lock_path).acquire())
        cli._FileLock(self.lock_path).release()

    def test_variant_without_liveness_check_degrades_to_wait(self):
        """变异体对照：PID 恒判存活 → 死 PID 锁不再被接管，退化为等超时。"""
        self._write_lock(DEAD_PID, age_sec=5)
        with patch("plane_agent.cli._pid_alive", return_value=True):
            self.assertFalse(cli._FileLock(self.lock_path).acquire())


class TestStatusLockLine(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _run_status(self) -> str:
        snap = ResourceSnapshot(
            ram_free_mb=8000, ram_total_mb=16000,
            vram_free_mb=1000, vram_total_mb=8192,
            available_ram=True, available_vram=True, reason="",
        )
        gw = MagicMock()
        gw.loaded_agent_vram_mb.return_value = 0
        store = MagicMock()
        store.events_by_kinds.return_value = []
        buf = io.StringIO()
        with patch("plane_agent.cli._data_dir", return_value=Path(self.dir)), \
             patch("plane_agent.core.health.probe_health",
                   return_value=("空闲待命", "资源就绪，轮询中")), \
             patch("plane_agent.cli.resources.take_snapshot", return_value=snap), \
             patch("plane_agent.cli.get_gateway", return_value=gw), \
             patch("plane_agent.core.state.StateStore", return_value=store), \
             redirect_stdout(buf):
            cli.status(_default_cfg())
        return buf.getvalue()

    def test_status_shows_stale_pid_as_takeover_pending(self):
        (Path(self.dir) / "agent.lock").write_text(str(DEAD_PID), encoding="utf-8")
        out = self._run_status()
        self.assertIn(f"锁: PID {DEAD_PID}（已退出，陈旧）", out)
        self.assertIn("下轮自动接管", out)

    def test_status_shows_live_pid_as_held(self):
        (Path(self.dir) / "agent.lock").write_text(str(os.getpid()), encoding="utf-8")
        out = self._run_status()
        self.assertIn(f"锁: PID {os.getpid()}（存活）", out)
        self.assertIn("正常持有", out)

    def test_status_shows_idle_without_lock(self):
        out = self._run_status()
        self.assertIn("锁: 空闲（无有效持锁 PID）", out)


class TestWatchSkipWarning(unittest.TestCase):
    def test_consecutive_skips_escalate_to_warning(self):
        class _StopLoop(Exception):
            pass

        busy_lock = MagicMock()
        busy_lock.acquire.return_value = False
        sem = MagicMock()
        sem.acquire.return_value = True
        runner = MagicMock()
        sleeps = [None] * (cli.SKIP_WARN_THRESHOLD + 1) + [_StopLoop()]
        with patch("plane_agent.cli.time.sleep", side_effect=sleeps):
            with self.assertLogs("plane-agent", level="WARNING") as captured:
                with self.assertRaises(_StopLoop):
                    cli.run_watch(
                        _default_cfg(), 1,
                        wakeup_sem=sem, lock=busy_lock, runner=runner,
                    )
        self.assertTrue(any("连续" in line and "抢锁失败" in line for line in captured.output))
        runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
