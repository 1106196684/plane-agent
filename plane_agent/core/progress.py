"""进度评论：每条工单一条、原地编辑、不刷屏。

从 worker.py 拆出（V2 架构批）。这块是纯展示逻辑——把「已收到 / 第几步 / 完成或中断」
渲染成一条可原地编辑的评论，不参与状态机、不碰 outbox、不做业务判断。

拆分理由：worker.py 原本 1900+ 行，混了编排（领取→执行→校验→回填）、展示（进度/结论）、
收尾（outbox/状态写入）三类职责。展示层没有业务依赖，是耦合最低、最该先移出的部分。

并发说明：心跳线程（say）与主线程（step/set_steps）会同时改状态并编辑同一条评论，
用一把锁把「改状态 → 渲染 → 提交」串成原子操作，避免读到半更新状态或并发 edit。
"""
from __future__ import annotations

import html as html_lib
import logging
import threading
from datetime import datetime

from ..adapter.plane import PlaneClient

log = logging.getLogger("plane-agent")


class Progress:
    """每条工单一条进度评论，原地编辑，避免刷屏。

    REQ-1：领取时首屏就给出明确"已收到"确认；每步 doing 时带一句人话说明。
    全程原地编辑，不新增独立评论。
    """

    # HTML 注释标记：用户不可见（comment_plain 会剥掉），但 API 原始 comment_html 里保留，
    # 用来精确识别「进度评论」，供领取时清理旧进度评论 + 回复评论时跳过，不依赖易变文案。
    MARKER = "<!--plane-agent-progress-->"

    def __init__(self, plane: PlaneClient, project_id: str, issue_id: str, title: str):
        self.plane = plane
        self.project_id = project_id
        self.issue_id = issue_id
        self.title = title
        self.steps: list[tuple[str, str]] = []
        self.note: str = ""  # 当前正在做什么（人话）
        # 心跳线程(say)与主线程(step/set_steps)会并发改状态并编辑同一条评论。
        # 用一把锁把「改状态→渲染→提交」串成原子操作，避免读到半更新状态或并发 edit。
        self._lock = threading.Lock()
        # P1：正文自带时间，摆脱 Plane 原地编辑不刷新 created_at 的显示错位。
        # started_at 必须在首次 render() 之前初始化；completed_at 在完成态首次渲染时打戳。
        self.started_at = datetime.now()
        self.completed_at: datetime | None = None

        # 领取新任务时清掉本工单此前遗留的旧进度评论，保证同时只有一条最新进度评论。
        # 只删进度评论（带本类产物特征的），绝不碰同事评论和交付结论评论。
        self._prune_old_progress()
        self.comment_id = plane.add_comment(project_id, issue_id, self.render())
        log.info("进度评论已创建 %s", self.comment_id[:8])

    @classmethod
    def is_progress_html(cls, html: str) -> bool:
        """判断一段评论 HTML 是否为本 agent 的进度评论（新标记 + 旧格式兜底）。"""
        if cls.MARKER in html:
            return True
        # 兼容改动前留下的旧进度评论：标题以 🤖 开头且含进度/完成/中断/实时更新特征。
        plain = html.replace("<", " <")
        return (
            "🤖" in plain
            and ("进度 " in plain or "处理完成" in plain or "处理中断" in plain)
            and ("本条评论会实时更新" in plain or "实时更新" in plain or "处理完成" in plain or "处理中断" in plain)
        )

    def _prune_old_progress(self) -> None:
        """删除本工单上的旧进度评论；失败只告警，不影响本轮执行。"""
        try:
            old = [
                c for c in self.plane.comments(self.project_id, self.issue_id)
                if self.is_progress_html(c.get("comment_html") or "")
            ]
        except Exception as exc:  # noqa: BLE001
            log.warning("扫描旧进度评论失败: %s", exc)
            return
        for c in old:
            try:
                self.plane.delete_comment(self.project_id, self.issue_id, c["id"])
                log.info("清理旧进度评论 %s", c["id"][:8])
            except Exception as exc:  # noqa: BLE001
                log.warning("清理旧进度评论失败 %s: %s", c["id"][:8], exc)

    def render(self) -> str:
        icons = {"done": "✅", "doing": "⏳", "fail": "❌", "todo": "⬜"}
        rows = "".join(
            f"<li>{icons.get(status, '⬜')} {html_lib.escape(label)}</li>"
            for label, status in self.steps
        )
        done = sum(1 for _, s in self.steps if s == "done")
        total = len(self.steps)
        failed = any(s == "fail" for _, s in self.steps)
        finished = total > 0 and done == total
        base = f"🤖 {html_lib.escape(self.title)}"
        started = self.started_at.strftime("%H:%M:%S")

        # P0：完成/失败态不再写死"已收到任务，开始处理"，也不残留 doing note。
        if finished:
            if self.completed_at is None:
                self.completed_at = datetime.now()
            ended = self.completed_at.strftime("%H:%M:%S")
            secs = max(0, int((self.completed_at - self.started_at).total_seconds()))
            dur = f"{secs // 60}m{secs % 60:02d}s" if secs >= 60 else f"{secs}s"
            headline = f"{base} · ✅ 处理完成（{done}/{total}）"
            note = (
                f"<p><strong>开始 {started} → 完成 {ended} · 耗时 {dur}</strong>；"
                "结论见下方评论。</p>"
            )
            footer = "<p><em>任务已结束，本条为最终进度。</em></p>"
        elif failed:
            if self.completed_at is None:
                self.completed_at = datetime.now()
            ended = self.completed_at.strftime("%H:%M:%S")
            headline = f"{base} · ❌ 处理中断（{done}/{total}）"
            note = (
                f"<p><strong>开始 {started} → 中断 {ended}</strong>；"
                "原因见下方评论。</p>"
            )
            footer = "<p><em>任务已结束，本条为最终进度。</em></p>"
        else:
            headline = f"{base} · 进度 {done}/{total}"
            detail = html_lib.escape(self.note) if self.note else ""
            note = (
                f"<p><strong>已收到任务，开始处理</strong> · 开始 {started}"
                + (f" · {detail}" if detail else "")
                + "</p>"
            )
            footer = "<p><em>本条评论会实时更新，无需刷新页面重看历史。</em></p>"

        return (
            self.MARKER
            + f"<p><strong>{headline}</strong></p>"
            f"{note}"
            f"<ul>{rows}</ul>"
            f"{footer}"
        )

    def say(self, note: str) -> None:
        """更新当前动作说明（人话），原地编辑。"""
        with self._lock:
            self.note = note
            self._flush_locked()

    def set_steps(self, steps: list[str]) -> None:
        with self._lock:
            self.steps = [(s, "todo") for s in steps]
            self._flush_locked()

    def step(self, index: int, status: str, note: str = "") -> None:
        with self._lock:
            if 0 <= index < len(self.steps):
                label, _ = self.steps[index]
                self.steps[index] = (label, status)
                if status == "doing" and note:
                    self.note = note
                self._flush_locked()

    def flush(self) -> None:
        """外部显式刷新入口（拿锁）。"""
        with self._lock:
            self._flush_locked()

    def _flush_locked(self) -> None:
        """真正提交编辑；调用方必须已持有 self._lock。"""
        try:
            self.plane.edit_comment(self.project_id, self.issue_id, self.comment_id, self.render())
        except Exception as exc:  # noqa: BLE001
            log.warning("进度更新失败: %s", exc)
