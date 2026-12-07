"""MEM-7 补齐：model_load 成功事件写入点与 trace 可见性。

验收意见第 1/5 节指出：CLI 声明了 model_load 可显示，但全仓无写入点。
本测试锁定统一入口 _ensure_model 的成功/失败事件，以及四条调用路径不被回退。
"""

from __future__ import annotations

import inspect
import re
import unittest
from unittest.mock import MagicMock, patch

from plane_agent.core.config import _default_cfg
from plane_agent.core.worker import Worker


class TestEnsureModelEvents(unittest.TestCase):
    def setUp(self):
        # _ensure_model 只依赖 cfg / store，绕过 __init__ 避免触发 Plane 连接。
        self.worker = Worker.__new__(Worker)
        self.worker.cfg = _default_cfg()
        # 本测试只锁 model_load 事件写入，不依赖真机显存；关闸门跳过 VRAM 判据。
        self.worker.cfg["agent"]["resource_gate"]["enabled"] = False
        self.worker.store = MagicMock()
        self.worker.gateway = MagicMock()

    def test_success_writes_model_load(self):
        model = "qwen2.5-coder-7b-instruct"
        with patch.object(self.worker.gateway, "ensure_model", return_value=True) as ensure:
            ok = self.worker._ensure_model("reply", model, "issue-1")
        self.assertTrue(ok)
        ensure.assert_called_once_with(self.worker.cfg, model)
        self.worker.store.log_event.assert_called_once_with(
            "model_load",
            issue_id="issue-1",
            payload={"path": "reply", "model": model},
        )

    def test_failure_writes_model_load_failed(self):
        with patch.object(self.worker.gateway, "ensure_model", return_value=False):
            ok = self.worker._ensure_model("triage", "m2", "issue-2")
        self.assertFalse(ok)
        self.worker.store.log_event.assert_called_once_with(
            "model_load_failed",
            issue_id="issue-2",
            payload={"path": "triage", "model": "m2"},
        )

    def test_payload_has_no_credentials(self):
        with patch.object(self.worker.gateway, "ensure_model", return_value=True):
            self.worker._ensure_model("handle", "m3", "issue-3")
        payload = self.worker.store.log_event.call_args.kwargs["payload"]
        self.assertEqual(set(payload), {"path", "model"})
        self.assertNotIn("api_key", str(payload))
        self.assertNotIn("base_url", str(payload))

    def test_all_four_paths_route_through_helper(self):
        """防止后续改动把某条路径改回 ensure_model 直调、再次丢掉成功事件。"""
        src = inspect.getsource(Worker)
        for path in ("handle", "reflection", "triage", "reply"):
            self.assertRegex(src, r'self\._ensure_model\(\s*"' + path + r'"')
        self.assertEqual(src.count("gateway.ensure_model("), 1)  # 仅 helper 内部


if __name__ == "__main__":
    unittest.main()
