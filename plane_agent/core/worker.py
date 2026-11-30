"""核心 worker：领取工单 → 路由 → 执行 → 回填状态 → 回复评论。

流程（一次 run_once）：
1. 遍历项目 → 找指派给 bot 且未处理的工单
2. 缺信息 → 留注释退回，记录 seen_updated_at 等人改完自动重试
3. 按标签路由到 executor + 模型 + prompt
4. 执行、产出过短不标完成、失败退回 Backlog
5. 回复同事的新评论
"""

from __future__ import annotations

import html as html_lib
import logging
import os
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from ..adapter.plane import PlaneClient
from ..executors import get_executor
from ..executors.base import ExecutionContext
from ..models import gateway
from . import router
from .state import StateStore
from .text import (
    comment_plain,
    description_problem,
    issue_to_text,
    md_to_html,
    result_problem,
)

log = logging.getLogger("plane-agent")

REPLY_SYSTEM = (
    "你是团队里的执行助理，正在工单评论区跟同事对话。规则：\n"
    "1. 对方要你改上次交付里的内容时，直接给出改好的那几条（保留原编号和格式），"
    "不要重贴全部，不要反问「你想怎么改」。\n"
    "2. 只有当缺少关键信息（具体数字、日期、名单）时才提问，且最多问一个问题。\n"
    "3. 对方在追问细节就补充细化；在纠正你就先接受，再给修正后的内容。\n"
    "4. 简体中文、口语化、Markdown；一般 250 字以内。\n"
    "5. 做不到的事（查某个真人的信息、读写文件、执行命令）直接说做不到，"
    "并给一条可执行的替代方案，比如请对方把材料贴进评论。\n"
    "6. 不要输出「作为AI」这类自我介绍，不要输出思考过程。\n"
    "7. 严禁任何形式的收尾确认——不写「请确认」「确认无误」「如果还有问题」「如需修改」等句子。"
    "答完即止，最后一句就是实质内容。"
)


class SkipIssue(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class Progress:
    """每条工单一条进度评论，原地编辑，避免刷屏。"""

    def __init__(self, plane: PlaneClient, project_id: str, issue_id: str, title: str):
        self.plane = plane
        self.project_id = project_id
        self.issue_id = issue_id
        self.title = title
        self.steps: list[tuple[str, str]] = []
        self.comment_id = plane.add_comment(project_id, issue_id, self.render())
        log.info("进度评论已创建 %s", self.comment_id[:8])

    def render(self) -> str:
        icons = {"done": "✅", "doing": "⏳", "fail": "❌", "todo": "⬜"}
        rows = "".join(
            f"<li>{icons.get(status, '⬜')} {label}</li>" for label, status in self.steps
        )
        done = sum(1 for _, s in self.steps if s == "done")
        total = len(self.steps)
        return (
            f"<p><strong>🤖 {self.title} · 进度 {done}/{total}</strong></p>"
            f"<ul>{rows}</ul>"
            f"<p><em>本条评论会实时更新，无需刷新页面重看历史。</em></p>"
        )

    def set_steps(self, steps: list[str]) -> None:
        self.steps = [(s, "todo") for s in steps]
        self.flush()

    def step(self, index: int, status: str) -> None:
        if 0 <= index < len(self.steps):
            label, _ = self.steps[index]
            self.steps[index] = (label, status)
            self.flush()

    def flush(self) -> None:
        try:
            self.plane.edit_comment(self.project_id, self.issue_id, self.comment_id, self.render())
        except Exception as exc:  # noqa: BLE001
            log.warning("进度更新失败: %s", exc)


def _pick_state(states: list[dict], group: str) -> dict | None:
    for st in states:
        if st.get("group") == group:
            return st
    return None


def _state_map(states: list[dict]) -> dict[str, str]:
    return {s["id"]: s.get("group") for s in states}


def _parse_iso(value: str) -> datetime | None:
    """解析 Plane 的 ISO 时间戳（兼容 Z 后缀与无时区的旧数据）。"""
    v = (value or "").strip().replace("Z", "+00:00")
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class Worker:
    def __init__(self, cfg: dict, plane: PlaneClient, store: StateStore) -> None:
        self.cfg = cfg
        self.plane = plane
        self.store = store
        self.agent_cfg = cfg.get("agent", {})
        self.bot_id = cfg["plane"]["agent_user_id"]
        self._label_cache: dict[str, dict[str, str]] = {}
        # 租约超时（分钟）：state=started 但你迟迟没回填，就判定执行中断并退回重跑。
        self.lease_timeout_min = int(self.agent_cfg.get("lease_timeout_minutes", 30))

    def _label_names(self, project: dict) -> dict[str, str]:
        """项目标签 id → name 映射（缓存，避免每条工单都拉一次）。"""
        pid = project["id"]
        if pid not in self._label_cache:
            mapping: dict[str, str] = {}
            try:
                for lb in self.plane.labels(pid):
                    mapping[lb["id"]] = lb.get("name", "")
            except Exception as exc:  # noqa: BLE001
                log.warning("拉取项目标签失败: %s", exc)
            self._label_cache[pid] = mapping
        return self._label_cache[pid]

    # ---- 单条工单 ----

    def handle_issue(self, project: dict, issue: dict, states: list[dict]) -> None:
        seq = f"{project.get('identifier', '?')}-{issue.get('sequence_id', '?')}"
        log.info("领取 %s %s", seq, issue["name"])

        problem = description_problem(issue)
        if problem:
            log.info("跳过 %s：描述%s", seq, "为空" if problem == "empty" else "过短")
            self.plane.add_comment(
                project["id"],
                issue["id"],
                md_to_html(
                    "## ⚠️ 这条工单还缺信息\n\n"
                    "只有标题我判断不出要交付什么，所以先不动手、也不标完成。请补充：\n\n"
                    "1. **要什么产物**（清单 / 方案 / 文案 / 表格 / 结论）\n"
                    "2. **格式要求**（有没有固定结构、示例、条数）\n"
                    "3. **可参考的素材**（有就贴进描述，我按它加工）\n\n"
                    "改完描述我会自动接手，不需要重新指派。"
                ),
            )
            raise SkipIssue("need_description")

        in_progress = _pick_state(states, "started") or _pick_state(states, "unstarted")
        done = _pick_state(states, "completed")
        backlog = _pick_state(states, "backlog")

        progress = Progress(self.plane, project["id"], issue["id"], f"{seq} {issue['name']}")
        progress.set_steps(["领取任务，读取工单", f"执行（{self.cfg.get('executor')}）", "回填结果与状态"])
        progress.step(0, "done")

        if in_progress:
            self.plane.patch_issue(project["id"], issue["id"], {"state": in_progress["id"]})
            log.info("状态 → %s", in_progress["name"])

        # 路由：决定 executor 用哪个模型 / prompt
        label_names = self._label_names(project)
        ctx: ExecutionContext = router.resolve_context(issue, self.cfg, label_names)
        executor = get_executor(self.cfg.get("executor", "llm"), self.cfg)

        # 按工单实际路由到的模型确保已加载（调研等路由会切到非默认模型）
        if self.cfg.get("executor") == "llm" and ctx.model:
            if not gateway.ensure_model(self.cfg, ctx.model):
                log.warning("模型 %s 加载失败，仍尝试执行", ctx.model)

        progress.step(1, "doing")
        started = time.monotonic()
        try:
            output = executor.run(issue, ctx)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            self.store.log_run(issue["id"], ctx.model or "", ctx.prompt_template or "", "ok", len(output), elapsed_ms)
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = int((time.monotonic() - started) * 1000)
            self.store.log_run(issue["id"], ctx.model or "", ctx.prompt_template or "", "error", 0, elapsed_ms)
            progress.step(1, "fail")
            self.plane.add_comment(
                project["id"],
                issue["id"],
                md_to_html(f"## ❌ 执行失败\n\n```\n{str(exc)[:800]}\n```\n\n工单已退回 Backlog，等待人工处理后重新指派。"),
            )
            if backlog:
                self.plane.patch_issue(project["id"], issue["id"], {"state": backlog["id"]})
            log.error("失败: %s", exc)
            raise

        progress.step(1, "done")

        quality = result_problem(output)
        if quality:
            log.warning("产出过短（%d 字），不标完成", len(output.replace(" ", "")))
            self.plane.add_comment(project["id"], issue["id"], md_to_html(output))
            self.plane.add_comment(
                project["id"],
                issue["id"],
                md_to_html(
                    "## ⚠️ 产出不合格，没标完成\n\n"
                    "模型只回了一句、没有实质交付。常见原因：工单信息不足，或者这件事需要联网查资料"
                    "（本地模型不能上网，只能基于你给的素材加工）。\n\n"
                    "工单已退回 Backlog。请把**要什么产物 / 什么格式 / 可参考的素材**写进描述，"
                    "改完我会自动再试一次。"
                ),
            )
            if backlog:
                self.plane.patch_issue(project["id"], issue["id"], {"state": backlog["id"]})
            raise SkipIssue("low_quality", output[:200])

        self.plane.add_comment(project["id"], issue["id"], md_to_html(output))
        progress.step(2, "done")

        if done:
            self.plane.patch_issue(project["id"], issue["id"], {"state": done["id"]})
            log.info("状态 → %s", done["name"])

        self.plane.add_comment(
            project["id"],
            issue["id"],
            f"<p>🤖 已由 <strong>{self.agent_cfg.get('name', 'AI Agent')}</strong> 处理完毕"
            f"（{datetime.now().strftime('%m-%d %H:%M')}）。"
            f"如需返工：直接改工单描述（或把状态改回 Todo），我会自动重跑一次。</p>",
        )
        log.info("完成 %s", seq)

    # ---- 租约自愈 ----

    def lease_expired(self, issue: dict) -> bool:
        """判断「处理中」租约是否超时。

        租约起点 = 领取时 PATCH state→started 后 Plane 写的 `updated_at`。
        执行期间 worker 只发/改进度评论（不改 issue），所以 updated_at 停在领取时刻；
        完成后 PATCH state→done 会刷新它。因此 started + updated_at 过老 = 执行中断。
        """
        started = _parse_iso(issue.get("updated_at") or "")
        if started is None:
            return False  # 没有时间戳，保守不回收，避免误杀
        age_min = (datetime.now(timezone.utc) - started).total_seconds() / 60
        return age_min > self.lease_timeout_min

    def recover_lease(self, project: dict, issue: dict, states: list[dict]) -> None:
        """租约超时自愈：退回 Todo + 清本地去重标记 + 留说明评论。

        清掉本地记录后，下一轮这个工单就是干净的 backlog 工单，会被正常重新领取。
        """
        seq = f"{project.get('identifier', '?')}-{issue.get('sequence_id', '?')}"
        log.warning("租约超时（>%d 分钟），退回重跑: %s", self.lease_timeout_min, seq)
        self.plane.add_comment(
            project["id"],
            issue["id"],
            md_to_html(
                f"## ♻️ 上次执行中断，自动重新排队\n\n"
                f"这条工单在处理中状态停留超过 **{self.lease_timeout_min} 分钟**没有回填，"
                "判定 worker 崩溃或被强制退出。已自动退回 Todo，下一轮会重新领取并从头执行。\n\n"
                "如果工单执行本来就需要更久，请把 `agent.lease_timeout_minutes` 调大。"
            ),
        )
        backlog = _pick_state(states, "backlog") or _pick_state(states, "unstarted")
        if backlog:
            self.plane.patch_issue(project["id"], issue["id"], {"state": backlog["id"]})
        # 清掉本地 done/failed/skipped 与评论水位线，让它成为一条干净的新工单
        self.store.delete_issue(issue["id"])
        self._mark_reply_seen(project["id"], issue["id"])

    # ---- 状态回读 ----

    def issue_updated_at(self, project: dict, issue_id: str) -> str:
        try:
            fresh = self.plane.issue(project["id"], issue_id)
            return fresh.get("updated_at") or ""
        except Exception:  # noqa: BLE001
            return ""

    # ---- 评论回复 ----

    def _mark_reply_seen(self, project_id: str, issue_id: str) -> None:
        """把当前评论的最新时间记为水位线，避免把自己刚发的交付当成同事新消息。

        Plane v1 用 API token 发的评论，actor 记成 token 所有者（admin）而非
        bot 成员，所以不能靠 `actor != bot` 区分自己与同事。改用时间水位线：
        工单处理完时记录此刻最新评论时间，之后只回复晚于该时间的评论。
        """
        try:
            comments = self.plane.comments(project_id, issue_id)
            latest = max(
                (max(c.get("created_at") or "", c.get("edited_at") or "") for c in comments),
                default="",
            )
            if latest:
                self.store.set_reply(
                    issue_id, latest, datetime.now(timezone.utc).isoformat(timespec="seconds")
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("标记评论水位线失败: %s", exc)

    def reply_to_comments(self, project: dict, issue: dict) -> bool:
        comments = self.plane.comments(project["id"], issue["id"])
        if not comments:
            return False

        # 水位线是主判据：Plane v1 把 API token 发的评论 actor 记成 admin 而非 bot，
        # 故不能用 actor 区分自己/同事。_mark_reply_seen 在工单处理完时记录评论水位线，
        # 这里只回复水位线之后真正新增、且非系统通知的评论。
        marker = (self.store.get_reply(issue["id"]) or {}).get("last") or ""
        new_human = [
            c
            for c in comments
            if max(c.get("created_at") or "", c.get("edited_at") or "") > marker
            # 跳过系统自动通知/机器人流水账/进度评论（不管谁发的）
            and not comment_plain(c).startswith("🤖 已由")
            and "本条评论会实时更新" not in comment_plain(c)
        ]
        if not new_human:
            return False

        seq = f"{project.get('identifier')}-{issue.get('sequence_id')}"
        # 取水位线之前、非流水账/非进度、长度>80 的最后一条评论作为「上次交付」。
        # 同样不依赖 actor（Plane v1 记成 admin）。
        deliveries = [
            (max(c.get("created_at") or "", c.get("edited_at") or ""), comment_plain(c))
            for c in comments
            if len(comment_plain(c)) > 80
            and "本条评论会实时更新" not in comment_plain(c)
            and not comment_plain(c).startswith("🤖 已由")
            and max(c.get("created_at") or "", c.get("edited_at") or "") <= marker
        ]
        deliveries.sort(key=lambda x: x[0])
        last_delivery = deliveries[-1][1][:1800] if deliveries else "（还没有交付过实质内容）"

        new_sorted = sorted(
            new_human, key=lambda c: max(c.get("created_at") or "", c.get("edited_at") or "")
        )
        said = "\n".join(f"- {comment_plain(c)[:800]}" for c in new_sorted)

        from ..models import providers

        llm_cfg = self.cfg.get("llm", {})
        model = llm_cfg.get("default_model", "")
        messages = [
            {"role": "system", "content": REPLY_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"工单：{seq} {issue['name']}\n"
                    f"工单描述：\n{issue_to_text(issue)[:1200]}\n\n"
                    f"我上次交付的内容：\n{last_delivery}\n\n"
                    f"同事新发来的消息（按时间从旧到新）：\n{said}"
                ),
            },
        ]
        try:
            data = providers.chat(
                llm_cfg.get("base_url", "http://127.0.0.1:1234/v1"),
                llm_cfg.get("api_key", "lm-studio"),
                model,
                messages,
                max_tokens=int(llm_cfg.get("max_tokens", 900)),
                timeout=300,
            )
            reply = (data["choices"][0]["message"].get("content") or "").strip()
        except Exception as exc:  # noqa: BLE001
            log.warning("回复评论的 LLM 调用失败: %s", exc)
            return False
        if not reply:
            return False

        quoted = comment_plain(new_sorted[-1])[:200]
        html = f"<blockquote><p>{html_lib.escape(quoted)}</p></blockquote>" + md_to_html(reply)
        self.plane.add_comment(project["id"], issue["id"], html)
        fresh = self.plane.comments(project["id"], issue["id"])
        self.store.set_reply(
            issue["id"],
            max((c.get("created_at") or "" for c in fresh), default=marker),
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        log.info("回复了 %s 的评论（%d 字）", seq, len(reply))
        return True

    # ---- 一轮 ----

    def run_once(self) -> int:
        handled = 0
        for project in self.plane.projects(self.agent_cfg.get("project_ids")):
            states = self.plane.states(project["id"])
            group_by_state = _state_map(states)
            for issue in self.plane.issues(project["id"]):
                if self.bot_id not in (issue.get("assignees") or []):
                    continue
                if issue.get("archived_at"):
                    continue
                state_group = group_by_state.get(issue.get("state"))
                entry = self.store.get_issue(issue["id"])

                # 终态：不再处理
                if state_group in {"completed", "cancelled"}:
                    continue

                # 「处理中」租约：Plane 侧状态是权威。未超时说明还活着，跳过；
                # 超时说明崩了，自愈退回 Todo。本地 done 标记不参与这条判断——
                # 崩溃时它根本来不及写，靠它只会永久卡住。
                if state_group == "started":
                    if self.lease_expired(issue):
                        self.recover_lease(project, issue, states)
                    continue

                # 到这里只可能是 backlog / unstarted：正常的可领取工单。
                # 本地 done 仅在这里用作「用户没改过的需求不重复跑」去重；
                # 用户改了描述/状态（updated_at 漂移）就清掉标记重跑。
                if entry and entry["done"]:
                    seen = entry["seen_updated_at"]
                    if (
                        seen
                        and issue.get("updated_at")
                        and issue["updated_at"] != seen
                        and state_group in {"backlog", "unstarted"}
                    ):
                        log.info("工单被改过，重新处理 %s-%s", project.get("identifier"), issue.get("sequence_id"))
                        self.store.delete_issue(issue["id"])
                    else:
                        continue
                try:
                    self.handle_issue(project, issue, states)
                    self.store.set_issue(
                        issue_id=issue["id"],
                        project_id=project["id"],
                        seq=f"{project.get('identifier')}-{issue.get('sequence_id')}",
                        done=1,
                        seen_updated_at=self.issue_updated_at(project, issue["id"]),
                    )
                    handled += 1
                except SkipIssue as skip:
                    log.info("跳过（%s），等用户补充后再试", skip.reason)
                    self.store.set_issue(
                        issue_id=issue["id"],
                        project_id=project["id"],
                        done=1,
                        skipped=skip.reason,
                        seen_updated_at=self.issue_updated_at(project, issue["id"]),
                    )
                except Exception:  # noqa: BLE001
                    log.error(traceback.format_exc(limit=2))
                    self.store.set_issue(
                        issue_id=issue["id"],
                        project_id=project["id"],
                        done=1,
                        failed=1,
                        seen_updated_at=self.issue_updated_at(project, issue["id"]),
                    )
                    handled += 1
                finally:
                    # 工单处理完（成功/跳过/失败都发了评论），把评论水位线推到此刻，
                    # 避免 reply_to_comments 把自己刚发的交付误当成同事新消息。
                    self._mark_reply_seen(project["id"], issue["id"])

            if self.agent_cfg.get("reply_comments", True):
                for issue in self.plane.issues(project["id"]):
                    if self.bot_id not in (issue.get("assignees") or []):
                        continue
                    if issue.get("archived_at"):
                        continue
                    try:
                        if self.reply_to_comments(project, issue):
                            handled += 1
                    except Exception as exc:  # noqa: BLE001
                        log.warning("回复评论失败: %s", exc)
        return handled
