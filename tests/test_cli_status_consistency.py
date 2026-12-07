"""P1（STATUS-1）：status 数据源一致性——时效窗口、UTC 解析、同一次实时采样。

验收意见第 5 节：同屏出现「显存不足」与「净 6318MB（够）」。
根因是 status 拿历史 defer 事件的裸显存 + 实时查询的占用拼成一行，
且事件无时效、created_at（UTC）从未被正确解析。本文件用端到端场景钉死口径。
"""

from __future__ import annotations

import io
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from plane_agent import cli
from plane_agent.core.config import _default_cfg
from plane_agent.core.resources import ResourceSnapshot
from plane_agent.core.state import StateStore

UTC = timezone.utc
# 事件由 SQLite datetime('now') 写入，是 UTC；本地 13:47 对应 UTC 05:47。
EVENT_UTC = "2026-12-07 05:47:29"
NOW_FRESH = datetime(2026, 12, 7, 5, 50, 0, tzinfo=UTC)   # 事件后 151 秒：窗口内
NOW_STALE = datetime(2026, 12, 7, 6, 10, 0, tzinfo=UTC)   # 事件后 1351 秒：过期


class _StatusHarness:
    """构造一条指定时间的 defer 事件，再跑 status，返回三行输出。"""

    def __init__(self, test: unittest.TestCase):
        self.test = test
        self.dir = tempfile.mkdtemp()
        test.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.store = StateStore(Path(self.dir) / "agent.db")
        test.addCleanup(self.store.close)

    def run_status(
        self, *, payload: dict, now: datetime, created_at: str | None = EVENT_UTC,
        vram_free: int | None = 1099, owned: int = 5219, gateway_error: bool = False,
    ) -> str:
        self.store.log_event("model_deferred_vram", payload=payload)
        if created_at is not None:
            self.store._conn.execute(
                "UPDATE events SET created_at=? WHERE id=(SELECT MAX(id) FROM events)",
                (created_at,),
            )
            self.store._conn.commit()

        gw = MagicMock()
        if gateway_error:
            gw.loaded_agent_vram_mb.side_effect = RuntimeError("ps unavailable")
        else:
            gw.loaded_agent_vram_mb.return_value = owned
        # 用真实 dataclass 而非 MagicMock：否则拼错字段名（vram_available vs
        # available_vram）会被 Mock 自动造属性掩盖，测试绿而真机崩。
        snap = ResourceSnapshot(
            ram_free_mb=8000, ram_total_mb=16000,
            vram_free_mb=vram_free, vram_total_mb=8192,
            available_ram=True, available_vram=vram_free is not None,
            reason="",
        )

        buf = io.StringIO()
        # probe_health 是 status() 内的局部导入，须 patch 定义处而非 cli 命名空间
        with patch("plane_agent.core.health.probe_health",
                   return_value=("空闲待命", "资源就绪，轮询中")), \
             patch("plane_agent.cli.resources.take_snapshot", return_value=snap), \
             patch("plane_agent.cli.get_gateway", return_value=gw), \
             patch("plane_agent.core.state.StateStore", return_value=self.store), \
             patch("plane_agent.cli._data_dir", return_value=Path(self.dir)), \
             redirect_stdout(buf):
            cli.status(_default_cfg(), now=now)
        return buf.getvalue()


class TestStatusFreshness(unittest.TestCase):
    """场景 1/2/3：事件新鲜标注历史，过期退回实时原因，三值恒实时。"""

    OLD_PAYLOAD = {"vram_free_mb": 1248, "required_mb": 5120}

    def test_fresh_defer_is_labeled_history_with_realtime_numbers(self):
        out = _StatusHarness(self).run_status(payload=self.OLD_PAYLOAD, now=NOW_FRESH)
        self.assertIn("最近一次显存后置", out)
        self.assertIn("当时裸显存 1248MB", out)
        # 旧矛盾文案必须消失：不再声称「当前显存不足」
        self.assertNotIn("显存不足，模型未加载", out)
        # 第三行是同一次实时采样，不与事件的 1248 混用
        self.assertIn("当前裸显存 1099MB + agent占用 5219MB = 净 6318MB", out)

    def test_expired_defer_falls_back_to_current_reason(self):
        out = _StatusHarness(self).run_status(payload=self.OLD_PAYLOAD, now=NOW_STALE)
        self.assertIn("原因: 资源就绪，轮询中", out)
        self.assertNotIn("显存后置", out)
        self.assertIn("当前裸显存 1099MB + agent占用 5219MB = 净 6318MB", out)

    def test_utc_created_at_is_not_mistaken_for_local_time(self):
        """若把 UTC 05:47 当本地时间，与 now=UTC 05:50 比会差 8 小时判为未来。"""
        out = _StatusHarness(self).run_status(payload=self.OLD_PAYLOAD, now=NOW_FRESH)
        self.assertIn("最近一次显存后置", out)
        # 展示给本地用户的时间必须是 UTC+8 换算后的 13:47:29
        local = datetime(2026, 12, 7, 5, 47, 29, tzinfo=UTC).astimezone()
        self.assertIn(local.strftime("%Y-%m-%d %H:%M:%S"), out)


class TestStatusSingleSnapshot(unittest.TestCase):
    """场景 4/5：变异体对照——数字永不取事件；占用查询失败降级不崩。"""

    FULL_PAYLOAD = {
        "vram_free_mb": 1248,
        "agent_loaded_vram_mb": 100,
        "net_free_mb": 1348,
        "required_mb": 5120,
    }

    def test_numbers_never_come_from_event_payload(self):
        """变异体：若第三行改回取事件里的 net_free_mb=1348，本例立即变红。"""
        out = _StatusHarness(self).run_status(payload=self.FULL_PAYLOAD, now=NOW_FRESH)
        self.assertIn("当前裸显存 1099MB + agent占用 5219MB = 净 6318MB", out)
        self.assertNotIn("净 1348MB", out)

    def test_owned_vram_query_failure_degrades_to_zero(self):
        out = _StatusHarness(self).run_status(
            payload=self.FULL_PAYLOAD, now=NOW_FRESH, gateway_error=True,
        )
        self.assertIn("当前裸显存 1099MB + agent占用 0MB = 净 1099MB", out)

    def test_vram_unavailable_shows_none_without_crash(self):
        out = _StatusHarness(self).run_status(
            payload=self.FULL_PAYLOAD, now=NOW_FRESH, vram_free=None,
        )
        self.assertIn("当前裸显存 NoneMB + agent占用 5219MB = 净 NoneMB", out)


class TestDeferEventFreshnessHelper(unittest.TestCase):
    """纯函数边界：窗口两端、未来容差、坏时间戳。"""

    def test_window_boundaries(self):
        ev = {"created_at": EVENT_UTC}
        base = datetime(2026, 12, 7, 5, 47, 29, tzinfo=UTC)
        self.assertTrue(cli._defer_event_freshness(ev, base + timedelta(seconds=600))[0])
        self.assertFalse(cli._defer_event_freshness(ev, base + timedelta(seconds=601))[0])

    def test_future_tolerance(self):
        ev = {"created_at": EVENT_UTC}
        base = datetime(2026, 12, 7, 5, 47, 29, tzinfo=UTC)
        self.assertTrue(cli._defer_event_freshness(ev, base - timedelta(seconds=30))[0])
        self.assertFalse(cli._defer_event_freshness(ev, base - timedelta(seconds=120))[0])

    def test_bad_timestamp_treated_as_expired(self):
        for bad in ("", "not-a-time", None):
            fresh, when = cli._defer_event_freshness({"created_at": bad}, NOW_FRESH)
            self.assertFalse(fresh)
            self.assertIsNone(when)
        self.assertEqual(cli._defer_event_freshness(None, NOW_FRESH), (False, None))


if __name__ == "__main__":
    unittest.main()
