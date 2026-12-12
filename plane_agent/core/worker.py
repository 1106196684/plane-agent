"""核心 worker：领取工单 → 路由 → 执行 → 回填状态 → 回复评论。

流程（一次 run_once）：
1. 遍历项目 → 找指派给 bot 且未处理的工单
2. 缺信息 → 留注释退回，记录 seen_updated_at 等人改完自动重试
3. 按标签路由到 executor + 模型 + prompt
4. 执行、产出过短不标完成、失败退回可领取态（真值表 state_machine.py）
5. 回复同事的新评论
"""

from __future__ import annotations

import hashlib
import html as html_lib
import logging
import re
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from ..adapter.plane import PlaneClient, PlaneError
from ..executors import get_executor
from ..executors.base import ExecutionContext
from ..models import gateway
from ..models.gateway import get_gateway
from ..models.gateway_common import local_provider
from . import notify, resources, router
from . import dod as dod_engine
from .conclusion import (
    DEFAULT_SHORT_NEXT as _DEFAULT_SHORT_NEXT,
    DEFAULT_VERIFY_NEXT as _DEFAULT_VERIFY_NEXT,
    EXTERNAL_LINK_NEXT as _EXTERNAL_LINK_NEXT,
    FREE_FORMAT_HANDOFF_BODY as _FREE_FORMAT_HANDOFF_BODY,
    FREE_FORMAT_HANDOFF_NEXT as _FREE_FORMAT_HANDOFF_NEXT,
    abstention_copy,
    conclusion_fingerprint,
    conclusion_html,
    conclusion_marker,
    conclusion_text_fingerprint,
)
from .outcome import Outcome
from .progress import Progress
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
    "5. 区分两类再答：① 确实需要真人信息或私有材料（具体数字、名单、内部文件）→ "
    "只问一个最关键问题或请对方提供；② 本轮/上次搜索已有来源链接但交付漏标 → "
    "直接把链接补在对应结论后，禁止说做不到，禁止让用户贴材料。\n"
    "6. 禁止自述「我没有联网能力」；research 与评论回复路径可用 web_search 现场查证。\n"
    "7. 不要输出「作为AI」这类自我介绍，不要输出思考过程。\n"
    "8. 严禁任何形式的收尾确认——不写「请确认」「确认无误」「如果还有问题」「如需修改」等句子。"
    "答完即止，最后一句就是实质内容。"
)


class SkipIssue(Exception):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class ModelDeferred(Exception):
    """GATE-2a：本地显存不足，模型不加载、工单整轮后置。

    与「加载失败」区分：deferred 是主动让路（游戏占显存），不是故障，
    不写 model_load_failed、不写任何 Plane 字段、不重置空闲卸载计时。
    """

    def __init__(
        self, vram_free_mb: int | None, required_mb: int, *,
        agent_loaded_vram_mb: int = 0, net_free_mb: int | None = None,
    ) -> None:
        detail = (
            f"显存 {vram_free_mb}MB + agent 占用 {agent_loaded_vram_mb}MB "
            f"= 净 {net_free_mb}MB < 门槛 {required_mb}MB"
        )
        super().__init__(detail)
        self.vram_free_mb = vram_free_mb
        self.required_mb = required_mb
        # GATE-2c：对账字段，供 _on_model_deferred 日志与 trace 使用。
        self.agent_loaded_vram_mb = agent_loaded_vram_mb
        self.net_free_mb = net_free_mb


def _pick_state(states: list[dict], group: str) -> dict | None:
    for st in states:
        if st.get("group") == group:
            return st
    return None


def _state_by_name(states: list[dict], name: str) -> dict | None:
    """按状态名精确匹配（大小写不敏感）。REQ-3 的状态闸门用名字做判据。"""
    target = (name or "").strip().casefold()
    if not target:
        return None
    for st in states:
        if (st.get("name") or "").strip().casefold() == target:
            return st
    return None


def _resolve_review_state(states: list[dict], review_name: str) -> dict | None:
    """B4：review 状态只按名字精确匹配，绝不回退到 completed 组。

    原实现找不到 Human Review 时回退任意 completed 状态（Plane 默认 Done），
    静默违反「agent 绝不自己标 Done」。宁可不交付也不误标——返回 None 后
    调用方拒绝 patch，工单停在 developing 由人工处理。
    """
    return _state_by_name(states, review_name)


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


def readable_error(exc: Exception) -> str:
    """REQ-5：把异常翻译成用户能看懂的一句话原因，不贴堆栈/技术细节。"""
    text = str(exc)
    low = text.casefold()
    if "连不上" in text or "connection" in low:
        return "本地模型服务连不上，可能没启动或刚重启。"
    if "http 4" in low or "http 5" in low:
        return "调用模型服务时出错了，服务可能还没就绪。"
    if "timeout" in low or "timed out" in low:
        return "模型这次响应太慢，超过了等待时间。"
    if "空内容" in text or "reasoning" in low:
        return "模型这次没产出正文，换一个非思考型模型再试。"
    if "tavily" in low or "搜索" in text:
        return "联网搜索这一步没成功，可能网络或搜索额度有问题。"
    return "执行时遇到了一个内部错误。完整信息已记在本地日志，不会贴到工单里。"


def error_kind_of(exc: Exception) -> str:
    """ADV-2：把异常归类，供 runs.error_kind 统计「哪类失败最多」。"""
    if isinstance(exc, SkipIssue):
        return "skip"
    if isinstance(exc, PlaneError):
        return "plane"
    name = type(exc).__name__.casefold()
    if "llm" in name or "openai" in name or "provider" in name:
        return "llm"
    if "timeout" in name:
        return "timeout"
    return "other"


def _prompt_version(prompt_template: str | None, cfg: dict) -> str:
    """OPT-4：prompt 内容短 hash（8 位），用于事件归因。"""
    import hashlib

    text = ""
    if prompt_template:
        try:
            from pathlib import Path

            name = prompt_template if prompt_template.endswith(".md") else prompt_template + ".md"
            p = Path(__file__).resolve().parent.parent / "prompts" / name
            if p.exists():
                text = p.read_text(encoding="utf-8")
        except OSError:
            pass
    if not text:
        text = str(__import__("plane_agent.executors.llm", fromlist=["DEFAULT_SYSTEM"]).DEFAULT_SYSTEM)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


class StateMismatch(Exception):
    """OPT-2：Plane 返回 200 但回读状态与目标不一致，不能当成功。"""


def _outbox_error(exc: Exception) -> str:
    """outbox 发送失败的可读原因——这里的对象是 Plane 服务，不是本地模型。"""
    from ..adapter.plane import PlaneError

    text = str(exc)
    low = text.casefold()
    if isinstance(exc, StateMismatch):
        return f"状态写入未生效（回读不符），稍后自动重试：{text}"
    if isinstance(exc, PlaneError) or "http " in low:
        if "429" in text:
            return "Plane 触发了限流，稍后会自动重试。"
        status = "服务暂时不可用" if "http 5" in low else "请求被拒绝"
        return f"Plane {status}，稍后会自动重试。"
    if "connection" in low or "连不上" in text:
        return "连不上 Plane 服务，可能没启动或网络有问题。"
    return "同步到 Plane 时出错，稍后会自动重试。"


class Worker:
    def __init__(self, cfg: dict, plane: PlaneClient, store: StateStore) -> None:
        self.cfg = cfg
        self.plane = plane
        self.store = store
        self.gateway = get_gateway(cfg)
        self.agent_cfg = cfg.get("agent", {})
        self.bot_id = cfg["plane"]["agent_user_id"]
        self._label_cache: dict[str, dict[str, str]] = {}
        # 租约超时（分钟）：state=developing 但你迟迟没回填，就判定执行中断并退回重跑。
        self.lease_timeout_min = int(self.agent_cfg.get("lease_timeout_minutes", 30))
        # REQ-3 人工状态闸门：默认开启，只有状态名 == ready_state 才领取。
        self.require_ready_gate = bool(self.agent_cfg.get("require_ready_gate", True))
        self.ready_state = (self.agent_cfg.get("ready_state") or "Ready for AI").strip()
        self.developing_state = (self.agent_cfg.get("developing_state") or "AI Developing").strip()
        self.review_state = (self.agent_cfg.get("review_state") or "Human Review").strip()
        self.clarifying_state = (self.agent_cfg.get("clarifying_state") or "Clarifying").strip()
        # REQ-4 心跳间隔（秒），至少 10 秒避免刷屏
        self._heartbeat_seconds = max(10, int(self.agent_cfg.get("heartbeat_seconds", 60)))
        # OPT-2 状态回查：写入后回读 Plane 确认状态真的变了，默认开；关闭退回只信 API 返回码。
        self.verify_state_after_write = bool(self.agent_cfg.get("verify_state_after_write", True))
        # OPT-3 语义级熔断：状态不符累计到这个次数转 needs_human，停止自动重试。
        self.max_state_mismatches = max(1, int(self.agent_cfg.get("max_state_mismatches", 2)))
        # GATE-1：资源闸门配置走统一收口，整轮准入在 run_once 的 flush_outbox 之后判定。
        from .config import get_resource_gate

        self.resource_gate_cfg = get_resource_gate(self.cfg)
        # L2 DoD 生成器 + 证据核验器（实验特性，默认关闭）。关闭时 run_once 完全
        # 走旧路径；开启后 Ready for AI 只写 DoD 评论、不执行正文，Human Review
        # 按 DoD 逐条核验证据。开关只影响这两条新增分支，不改既有状态语义。
        self.dod_enabled = bool(self.agent_cfg.get("dod_enabled", False))
        self.dod_min_items = max(1, int(self.agent_cfg.get("dod_min_items", 3)))
        self.dod_trigger_label = (self.agent_cfg.get("dod_trigger_label") or "").strip()

    def _issue_has_dod_label(self, project_id: str, issue: dict) -> bool:
        """L2：只对挂了 dod_trigger_label 的工单执行 DoD 处理。

        空 = 向后兼容：所有工单触发；有值 = 只对该标签名的工单触发，
        无标签的存量 Human Review / Ready for AI 工单跳过 DoD 核验/生成。
        """
        trigger = self.dod_trigger_label
        if not trigger:
            return True
        labels = self.plane.labels(project_id)
        label_by_id = {lb["id"]: lb.get("name", "") for lb in labels}
        for lb_id in issue.get("labels") or []:
            if isinstance(lb_id, str):
                if label_by_id.get(lb_id, "").strip().casefold() == trigger.casefold():
                    return True
            elif isinstance(lb_id, dict):
                if (lb_id.get("name") or "").strip().casefold() == trigger.casefold():
                    return True
        return False

    def _backoff_target(self, states: list[dict], backlog: dict | None) -> dict | None:
        """SM-1：5 条失败回退分支的唯一目标解析入口——从真值表派生。

        gate=True → ready_state（可领取），找不到才回退 backlog 并 log.error；
        gate=False → backlog。禁止在分支里内联 _pick_state("backlog")。
        """
        from .state_machine import retry_target

        target = retry_target(
            gate=self.require_ready_gate, ready_state=self.ready_state,
            states=states, backlog=backlog,
        )
        if self.require_ready_gate:
            from .state_machine import TARGET_RETRY, resolve_target

            exact = resolve_target(
                TARGET_RETRY, gate=True, ready_state=self.ready_state,
                review_state="", clarifying_state="", states=states, backlog=None,
            )
            if exact is None:
                log.error(
                    "回退目标 %s 在项目中不存在，已回退 backlog——该状态在闸门下不可领取，"
                    "工单会卡住，请检查 ready_state 配置", self.ready_state,
                )
        return target

    @staticmethod
    def _patch_key(issue_id: str, state_name: str, run_id: int | None, key_suffix: str | None = None) -> str:
        """状态 patch 幂等键单一来源；无 run 的事件型写入带 UTC 微秒戳避免键固定。

        B2：recover_lease 等无 run 路径原先用 run:None 固定键，outbox 行 sent 后
        永久占位，同一工单第二次崩溃时 INSERT OR IGNORE 吞掉 patch——卡死。
        事件型写入用时间戳使每次成为独立事件；run 粒度写入键不变，幂等语义保留。

        `key_suffix` 供无 run 上下文的新路径（DoD 澄清/退回）进一步区分轮次。
        """
        base = f"{issue_id}:patch_issue:{state_name.casefold()}"
        if run_id is not None:
            key = f"{base}:run:{run_id}"
        else:
            key = f"{base}:event:{datetime.now(timezone.utc).isoformat(timespec='microseconds')}"
        if key_suffix:
            key = f"{key}:{key_suffix}"
        return key

    def _write_state(
        self,
        project_id: str,
        issue_id: str,
        target: dict | None,
        *,
        event: str,
        run_id: int | None = None,
        key_suffix: str | None = None,
    ) -> bool:
        """SM-3：状态写入的唯一收口——入 outbox（run 粒度键）+ 同步 flush + 回读校验。

        成功→review 与 5 条失败回退都走这里；领取→developing 保持直写
        （执行前必须先看到 developing，异步/延迟发出会导致重复领取）。
        返回 outbox 里该 op 是否真的 sent（B3）：入队成功但 flush 失败一律 False，
        调用方据此拒绝标 done，不再把「入队」当「发出」。

        `key_suffix` 供无 run 上下文的新路径（DoD 澄清/退回）区分轮次：同一工单可
        反复澄清/退回，若都落到 `run:None` 会撞同一幂等键，第二次 patch 被吞。
        """
        if not target:
            return False
        from .state_machine import lookup

        lookup(self.require_ready_gate, event)  # 未知 event 在此即抛，保持原语义
        key = self._patch_key(issue_id, target["name"], run_id, key_suffix=key_suffix)
        _, enqueued = self.store.enqueue_many_keys([(
            issue_id, "patch_issue",
            {"project_id": project_id, "issue_id": issue_id, "body": {"state": target["id"]}},
            key,
        )])
        self.flush_outbox()
        status = self.store.op_status_by_key(key)
        if status == "sent":
            log.info("状态 → %s（已发出，event=%s）", target["name"], event)
            return True
        # 入队被吞（键重复）或 flush 失败（pending/dead）都不算交付成功。
        if key not in enqueued:
            log.warning("状态 → %s 入队被跳过（幂等键重复，event=%s）", target["name"], event)
            self.store.log_event(
                "outbox", issue_id=issue_id, run_id=run_id,
                payload={"stage": "op_dropped", "op": "patch_issue", "event": event, "result": "dropped"},
            )
        else:
            log.warning("状态 → %s 已入队但未发出（status=%s，event=%s）", target["name"], status, event)
        return False

    def _settle(
        self,
        project: dict,
        issue: dict,
        states: list[dict],
        backlog: dict | None,
        outcome: Outcome,
        *,
        run_id: int | None = None,
        window: int = 5,
        progress: "Progress | None" = None,
    ) -> None:
        """V2：失败/移交路径的唯一收尾出口。

        把原本散落在 handle_issue 六处的「写摘要 → 发评论 → 回退状态 → 抛出」
        收敛成一份。顺序固定为 摘要 → 评论 → 状态 → 抛出，与历史行为一致：
        - 摘要先写，保证 trace 里先有"未交付"记录；
        - 评论再发，用户先看到人话；
        - 状态最后改，保证评论已落地才放开重试；
        - 抛出在最后，调用方（run_once）据此累计失败次数。

        `guard_state` 仅供异常分支用：状态写入失败不能盖掉正在传播的原始异常。
        """
        if outcome.memory_status or outcome.memory_error:
            self._save_run_memory(
                issue["id"], issue, outcome.output,
                window=window, status=outcome.memory_status, error=outcome.memory_error,
            )

        if outcome.progress_fail and progress is not None:
            progress.step(1, "fail")

        if outcome.comment_html:
            if outcome.direct_comment:
                # 缺信息分支发生在领取前，没有结论指纹上下文，直发。
                self.plane.add_comment(project["id"], issue["id"], outcome.comment_html)
            else:
                self._send_conclusion(project["id"], issue["id"], outcome.comment_html)

        if outcome.state_event:
            target = self._backoff_target(states, backlog)
            if outcome.guard_state:
                try:
                    self._write_state(
                        project["id"], issue["id"], target,
                        event=outcome.state_event, run_id=run_id,
                    )
                except Exception as write_exc:  # noqa: BLE001
                    log.warning("异常回退状态写入失败（不影响原异常）: %s", write_exc)
            else:
                self._write_state(
                    project["id"], issue["id"], target,
                    event=outcome.state_event, run_id=run_id,
                )

        if outcome.skip_reason:
            raise SkipIssue(outcome.skip_reason, outcome.output[:200])

    def _record_failure(
        self,
        project: dict,
        issue: dict,
        entry: dict | None,
        *,
        is_agent_failure: bool,
        skipped: str | None = None,
    ) -> None:
        """V2：失败计数的唯一收口——SkipIssue 与 Exception 两条路径共用。

        两条路径原本各写一遍约 20 行的 fail_count / needs_human / set_issue，
        只有两处真实差异，参数化后不再重复：

        - `is_agent_failure`：agent 自身失误（弃答/过短/校验失败/异常）计失败并自动重领；
          等用户补信息类（need_description / capability）不算失败，done=1 等 updated_at 漂移。
        - `skipped`：仅 SkipIssue 路径记录跳过原因。

        语义保持与原两分支逐字一致：
        - done=1 条件 = exhausted or not is_agent_failure（异常路径 is_agent_failure=True 时等价于 exhausted）
        - seen_updated_at 清空条件 = is_agent_failure and not exhausted（异常路径同理）
        """
        prior = (entry.get("fail_count") or 0) if entry else 0
        fail_count = int(prior) + (1 if is_agent_failure else 0)
        max_retries = max(1, int(self.agent_cfg.get("max_fail_retries", 3)))
        exhausted = is_agent_failure and fail_count >= max_retries

        fields: dict = {
            "issue_id": issue["id"],
            "project_id": project["id"],
            "done": 1 if (exhausted or not is_agent_failure) else 0,
            "failed": 1 if is_agent_failure else 0,
            "fail_count": fail_count,
            "needs_human": 1 if exhausted else 0,
            "seen_updated_at": "" if (is_agent_failure and not exhausted)
            else self.issue_updated_at(project, issue["id"]),
        }
        if skipped is not None:
            fields["skipped"] = skipped
        self.store.set_issue(**fields)

        if exhausted:
            log.warning(
                "工单 %s 连续失败 %d 次达上限，转 needs_human 等待人工介入",
                issue.get("sequence_id"), fail_count,
            )

    def _reversibility_note(self, runtime: dict | None) -> str:
        """TRUST-3：按本次 run 实际调用过的写工具给出可撤销性提示；无记录则不输出。"""
        from ..tools import registry as tool_registry

        done = set((runtime or {}).get("tool_calls_done") or [])
        parts: list[str] = []
        if "set_state" in done and tool_registry.reversibility_of("set_state") == "reversible":
            parts.append(f"本次状态变更可改回：把工单拖回 {self.ready_state}")
        if "add_comment" in done and tool_registry.reversibility_of("add_comment") == "irreversible":
            parts.append("本次评论已发出，无法撤回；如需更正请追加评论说明")
        return " " + "；".join(parts) + "。" if parts else ""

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

    def _log_execution_events(
        self, issue_id: str, run_id: int | None, ctx, status: str,
        elapsed_ms: int, prompt_ver: str, err: str = "",
    ) -> None:
        """OPT-4：执行前后各一条事件；payload 只记 id/短摘要，不记完整描述。"""
        model = ctx.model or ""
        self.store.log_event(
            "prompt", issue_id=issue_id, run_id=run_id, model=model, prompt_ver=prompt_ver,
            payload={"template": ctx.prompt_template or "default", "status": status},
        )
        self.store.log_event(
            "conclusion", issue_id=issue_id, run_id=run_id, model=model, prompt_ver=prompt_ver,
            payload={"status": status, "elapsed_ms": elapsed_ms, "error": err[:120]},
        )

    def _vram_decision(self, path: str, model: str, issue_id: str | None = None) -> None:
        """GATE-2a + 2c：显存决策唯一收口。两个判据点都调本函数，禁止散写采样+加回。

        判据值 = net_free = 裸 free + agent-owned 已加载占用：
        - 未加载时 owned=0，退化为裸 free 判（让路给游戏的语义保留）；
        - 已加载时加回自身占用，消除「同一份显存重复计算」的自锁。
        云端模型不占本地显存，免采样免加回；采样/占用查询失败按 fail-open / 0。
        不足则写 model_deferred_vram 事件并抛 ModelDeferred，由 run_once 统一后置。
        """
        from ..models.gateway_common import is_cloud_model
        from .config import get_resource_gate

        if model and is_cloud_model(self.cfg, model):
            return
        # 闸门显式关闭（评测/离线 harness）：不采样真机显存，避免测试结果随
        # 开发机当前显存占用波动（实测裸 free 1400 时评测全军覆没）。
        # 生产配置 enabled=true，本分支不生效。
        if not get_resource_gate(self.cfg).get("enabled", True):
            return
        free, _total, available = resources.sample_vram(self.cfg)
        try:
            owned = int(self.gateway.loaded_agent_vram_mb(self.cfg) or 0)
        except Exception:  # noqa: BLE001 - 占用查询失败按 0，不得阻断 agent
            owned = 0
        can_load, required, net = resources.vram_can_load(
            self.cfg, free, available, agent_loaded_vram_mb=owned,
        )
        if can_load:
            return
        self.store.meta_set(
            "last_model_deferred",
            (
                f"vram_free={free} agent_loaded={owned} net_free={net} "
                f"required={required} at={int(time.time())}"
            ),
        )
        self.store.log_event(
            "model_deferred_vram",
            issue_id=issue_id,
            payload={
                "path": path, "model": model,
                "vram_free_mb": free, "agent_loaded_vram_mb": owned,
                "net_free_mb": net, "required_mb": required,
            },
        )
        raise ModelDeferred(
            free, required, agent_loaded_vram_mb=owned, net_free_mb=net,
        )

    def _assert_vram_for_issue(self, issue_id: str | None = None) -> None:
        """GATE-2a + 2c：工单处理前的显存关卡，只保留「写 Plane 字段前调用」的位置语义。

        判据实现全部在 _vram_decision；此处决定判哪个模型（默认模型）与调用时机，
        必须在 _open_progress / _preflight 写评论或改状态之前调用。
        """
        model = str(
            self.cfg.get("llm", {}).get("default_model")
            or self.agent_cfg.get("triage_model")
            or ""
        )
        self._vram_decision("preflight", model, issue_id)

    def _ensure_model(
        self, path: str, model: str, issue_id: str | None = None,
    ) -> bool:
        """MEM-7 + GATE-2a：统一模型保障入口。

        GATE-2a 结构性修正：在调用 gateway.ensure_model **之前**判真实显存余量。
        此时模型尚未加载（空闲已卸载），裸 vram_free 即真实余量——不像旧版在
        run 开头判（模型可能仍 keep_alive 着，读到被自身占用后的值）。

        - 云端模型不占本地显存，直接放行。
        - 显存不足：不加载，_vram_decision 写 model_deferred_vram 事件并抛
          ModelDeferred，由 run_once 统一收口为「整轮后置」。
        - 判据实现（net_free = 裸 free + agent-owned 占用）统一在 _vram_decision，
          此处不重复采样与加回。

        - 加载真失败：仍写 model_load_failed，返回 False，保持既有语义。

        path 取 handle / reflection / triage / reply；payload 只记路径与模型名，
        不含 URL、token 等敏感字段。
        """
        self._vram_decision(path, model, issue_id)
        ok = self.gateway.ensure_model(self.cfg, model)
        self.store.log_event(
            "model_load" if ok else "model_load_failed",
            issue_id=issue_id,
            payload={"path": path, "model": model},
        )
        return ok

    def _save_run_memory(
        self, issue_id: str, issue: dict, output: str, *,
        window: int = 5, status: str = "", error: str = "",
    ) -> None:
        """OPT-5 / G21-3：写三段式摘要。

        status 非空 = 本轮未交付（too_short / abstention / verification_failed），
        overview 写「未交付（原因）」；成功校验通过后才写「已完成」。
        写 memory 事件带 status，便于从 trace 区分弃答与正常产出。
        """
        from .memory import build_summary

        summary = build_summary(issue, output, error=error, status=status)
        self.store.save_memory(
            issue_id, summary["overview"], summary["steps"], summary["todos"],
            max(1, window),
        )
        if status or error:
            self.store.log_event(
                "memory", issue_id=issue_id,
                payload={"status": status, "error": error[:80], "delivered": False},
            )

    def _repeat_conclusion(self, project_id: str, issue_id: str, html: str) -> bool:
        """G21-4：跨 run 重复结论评论判定。返回 True 表示本次应抑制新评论。

        复用 P2-1 的 conclusion_marker / conclusion_fingerprint：所有结论评论
        都打隐藏指纹标记，发送前扫描同一 issue 最近 N 条历史结论评论，
        核心文本指纹相同就不再发新评论（记 repeat_comment 事件供 trace 观测）。
        N = agent.repeat_comment_window，0 = 关闭抑制。扫描失败 fail-open。
        """
        window = max(0, int(self.agent_cfg.get("repeat_comment_window", 3)))
        if window == 0:
            return False
        fp = conclusion_text_fingerprint(html)
        try:
            existing = self.plane.comments(project_id, issue_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("跨 run 重复评论扫描失败，照常发送: %s", exc)
            return False  # fail-open：漏抑制可修复，漏发不可挽回
        recent: list[str] = []
        for c in existing or []:
            cfp = conclusion_fingerprint(c.get("comment_html") or "")
            if cfp is not None:
                recent.append(cfp)
        recent = recent[-window:]
        if fp not in recent:
            return False
        self.store.log_event(
            "repeat_comment", issue_id=issue_id,
            payload={"fingerprint": fp, "window": window,
                     "count": recent.count(fp) + 1, "suppressed": True},
        )
        log.info(
            "跨 run 重复结论评论被抑制 %s (%s，近 %d 条中第 %d 次)",
            issue_id[:8], fp, window, recent.count(fp) + 1,
        )
        return True

    def _send_conclusion(self, project_id: str, issue_id: str, html: str) -> bool:
        """G21-4：失败路径直发一条结论评论。返回 True 表示已发送、False 表示被抑制。"""
        if self._repeat_conclusion(project_id, issue_id, html):
            return False
        fp = conclusion_text_fingerprint(html)
        self.plane.add_comment(project_id, issue_id, conclusion_marker(fp) + html)
        return True

    @staticmethod
    def _verify_kwargs(ctx, has_search: bool) -> dict:
        """四处校验调用统一取 runtime 证据，避免漏传/各写一份。

        src_urls 与 tool_calls_done 都由 llm.py 在一次执行里填充；
        纯函数 verify_output 不反查 ctx，保证可测、可复用。
        """
        rt = ctx.runtime or {}
        return {
            "has_search_capability": has_search,
            "source_urls": rt.get("source_urls"),
            "tool_calls_done": rt.get("tool_calls_done"),
        }

    def _reflection_loop(
        self, issue: dict, output: str, ctx, run_id: int | None, prompt_ver: str,
        *, has_search: bool = True,
    ) -> tuple[str, bool]:
        """OPT-6：verifier-grounded reflection——拿机器判定结果定向修正，上限 1 轮。

        返回 (最终产出, 是否通过)。二次仍失败返回 False，由调用方走失败路径。
        不采信模型自称完成，只认 verify_output 的确定性结果。
        """
        from .verifier import findings_to_feedback, verify_output, verify_observability
        from ..models import providers

        rounds = max(0, int(self.agent_cfg.get("reflection_rounds", 1)))
        min_findings = max(1, int(self.agent_cfg.get("reflection_min_findings", 1)))
        if rounds == 0:
            return output, True  # 设 0 完全退回旧行为

        findings = verify_output(issue, output, **self._verify_kwargs(ctx, has_search))

        def log_verify(
            findings_list, stage: str, abstained: bool = False,
            *, observed_output: str | None = None,
        ) -> None:
            # Finding 对象与本模块的异常路径字符串都能记：只取 code 字段。
            codes = [getattr(f, "code", f) for f in findings_list]
            payload = {
                "stage": stage,
                "codes": codes,
                "count": len(codes),
                "model": ctx.model or "",
                "prompt_ver": prompt_ver,
            }
            # B-1：判据可观测字段走同一出口。二次校验必须传 revised，
            # 否则事件里记录的还是修正前 output，无法对账「判据为什么没命中」。
            payload.update(verify_observability(
                issue, output if observed_output is None else observed_output,
            ))
            # TRUST-2：仅弃答（校验未通过）路径标 abstained，供后续统计弃答率。
            if abstained:
                payload["abstained"] = True
            self.store.log_event(
                "verify", issue_id=issue["id"], run_id=run_id, payload=payload,
            )

        log_verify(findings, "initial")
        if not findings or len(findings) < min_findings:
            return output, True

        llm_cfg = self.cfg.get("llm", {})
        base = str(llm_cfg.get("base_url", "http://127.0.0.1:1234/v1")).rstrip("/")
        api_key = str(llm_cfg.get("api_key", "lm-studio"))
        model = ctx.model or str(llm_cfg.get("default_model", ""))
        budget = int(llm_cfg.get("max_tokens", 1600))
        # 修正轮：调低 temperature（默认 0.3 → 0.1），不挂工具，只做定向修改。
        messages = [
            {"role": "system", "content": (
                "你是严格的交付物修订器。只按用户列出的具体问题修改内容，"
                "不要道歉、不要解释改动、不要新增未要求的内容。"
            )},
            {"role": "user", "content": (
                findings_to_feedback(findings) + "\n\n【原产出】\n" + output
            )},
        ]
        try:
            # MEM-6：修正轮也走本地模型保障；失败不留半截产出，交回调用方走失败路径。
            if self.cfg.get("executor") == "llm" and not self._ensure_model(
                "reflection", model, issue["id"]
            ):
                log.error("修正轮模型 %s 加载失败，放弃修正", model)
                log_verify(["model_load_failed"], "reflection_model_load_failed", abstained=True)
                return output, False
            self.store.mark_llm_activity()
            data = providers.chat(
                base, api_key, model, messages,
                max_tokens=budget, temperature=0.1, enable_thinking=False,
                provider=local_provider(self.cfg),
            )
            revised = str(
                (data.get("choices", [{}])[0].get("message", {}).get("content") or "")
            ).strip()
        except Exception as exc:  # noqa: BLE001
            # 只传字符串 code，不构造 Finding（模块未导入该类，构造会抛 NameError）。
            log_verify(["reflection_error"], "reflection_error", abstained=True)
            log.warning("修正轮调用失败: %s", exc)
            return output, False

        if not revised:
            log_verify(["reflection_empty"], "reflection_empty", abstained=True)
            return output, False

        findings2 = verify_output(issue, revised, **self._verify_kwargs(ctx, has_search))
        log_verify(
            findings2, "after_reflection", abstained=bool(findings2),
            observed_output=revised,
        )
        if findings2:
            return revised, False  # 二次仍失败 → 交回人类，不采信自称完成
        return revised, True

    # ---- 单条工单 ----

    # ---- 工单处理流水线（V2：由单个 400 行方法拆成 5 个阶段）----

    def handle_issue(self, project: dict, issue: dict, states: list[dict]) -> bool:
        """工单处理主流程：前置检查 → 准备 → 执行 → 评估 → 交付。

        返回交付是否确认发出（B3）；run_once 只在 True 时标 done=1。

        原为一个约 400 行的方法，把五个阶段平铺在同一层，任何一处失败都要在
        当场重复「写摘要/发评论/改状态/抛出」。V2 按职责拆成阶段方法：
        - 每个阶段只依赖显式入参，可单独测试；
        - 所有失败统一走 `_settle()`（结局模型的唯一收尾出口）；
        - 主流程只剩顺序编排，读起来就是一句话的流程图。
        """
        seq = f"{project.get('identifier', '?')}-{issue.get('sequence_id', '?')}"
        log.info("领取 %s %s", seq, issue["name"])

        # GATE-2a：显存不足必须在写任何 Plane 字段（进度评论 / 状态）之前拦住。
        # _ensure_model 内仍有判据，此处前置是为了满足「整轮撤销、零 Plane 写入」。
        self._assert_vram_for_issue(issue["id"])

        backlog = self._preflight(project, issue, states, seq)
        developing, review = self._resolve_flow_states(states)
        if review is None:
            # B4：Human Review 状态缺失——在写任何 Plane 字段前拒绝交付，
            # 避免发"已完成"评论却停在 developing 的假完成。工单留原地等人工修配置。
            raise SkipIssue("review_state_missing", "待人工复核状态缺失，拒绝交付以免误标 Done")
        progress = self._open_progress(project, issue, seq, developing)

        ctx, executor, has_search, memory_window = self._prepare_execution(
            project, issue, states, progress
        )
        output, run_id, prompt_ver = self._execute(
            project, issue, states, backlog, ctx, executor, progress, seq, memory_window
        )
        output, link_next = self._evaluate(
            project, issue, states, backlog, ctx, output, run_id, prompt_ver,
            progress, seq, memory_window, has_search,
        )
        return self._deliver(project, issue, ctx, output, run_id, review, seq, link_next)

    def _preflight(self, project: dict, issue: dict, states: list[dict], seq: str) -> dict | None:
        """前置检查：描述是否够、是否超出能力边界。不过即移交并抛 SkipIssue。

        返回 backlog 状态（供后续回退目标解析），供流水线复用。
        """
        problem = description_problem(issue)
        if problem:
            log.info("跳过 %s：描述%s", seq, "为空" if problem == "empty" else "过短")
            self._settle(
                project, issue, states, None,
                Outcome(
                    kind="need_description",
                    direct_comment=True,
                    comment_html=md_to_html(
                        "## ⚠️ 这条工单还缺信息\n\n"
                        "只有标题我判断不出要交付什么，所以先不动手、也不标完成。请补充：\n\n"
                        "1. **要什么产物**（清单 / 方案 / 文案 / 表格 / 结论）\n"
                        "2. **格式要求**（有没有固定结构、示例、条数）\n"
                        "3. **可参考的素材**（有就贴进描述，我按它加工）\n\n"
                        "改完描述我会自动接手，不需要重新指派。"
                    ),
                    skip_reason="need_description",
                ),
            )

        # SM-5：能力边界检查——工单要求下载/上传/贴附件等外部动作但 worker 无此工具，
        # 移交而非执行，避免 too_short 死路或陈述式弃答假完成。advisory 口径：
        # 只拦显式外部动作，不拦普通文本任务。
        from .capability import issue_capability_gap

        gap = issue_capability_gap(issue)
        if gap:
            log.info("能力不足移交 %s：%s", seq, gap)
            backlog = _pick_state(states, "backlog") or _pick_state(states, "unstarted")
            self._settle(
                project, issue, states, backlog,
                Outcome(
                    kind="capability_out_of_scope",
                    output=gap,
                    direct_comment=True,
                    comment_html=conclusion_html(
                        "这项要求超出当前能力",
                        f"工单要求「{gap}」，但当前 worker 只具备联网检索、读取工单、改状态和发评论的能力，"
                        "没有下载文件、上传附件或写本地文件的工具，因此没有执行。",
                        f"工单已退回可重试状态。若要我处理，请把材料正文贴进描述；"
                        f"改完会自动再试。",
                    ),
                    state_event="capability_out_of_scope",
                    skip_reason="capability_out_of_scope",
                ),
            )

        return _pick_state(states, "backlog") or _pick_state(states, "unstarted")

    def _resolve_flow_states(self, states: list[dict]) -> tuple[dict | None, dict | None]:
        """解析本轮的「处理中」与「待人工复核」两个状态。

        B4：review 只走 _resolve_review_state 精确匹配，两处分支都不再回退
        completed。gate=False 分支原先无条件取 completed，等于每次交付都自标
        Done——同样禁止，找不到 review_state 就返回 None 拒绝交付。
        """
        if self.require_ready_gate:
            developing = _state_by_name(states, self.developing_state) or _pick_state(states, "started")
        else:
            developing = _pick_state(states, "started") or _pick_state(states, "unstarted")
        review = _resolve_review_state(states, self.review_state)
        if review is None:
            log.error(
                "配置的 review_state=%s 在项目中找不到，拒绝交付——禁止回退到 completed 自标 Done。"
                "请检查项目状态名或 agent.review_state 配置", self.review_state,
            )
            self.store.log_event(
                "state_error", payload={
                    "stage": "review_state_missing", "review_state": self.review_state,
                    "reason": "refuse_to_mark_done",
                },
            )
        return developing, review

    def _open_progress(
        self, project: dict, issue: dict, seq: str, developing: dict | None
    ) -> Progress:
        """建进度评论 + 直写「处理中」状态。

        领取→developing 直写不进 outbox：执行前必须先看到 developing，
        延迟发出会导致重复领取（见 _write_state 文档说明）。
        """
        progress = Progress(self.plane, project["id"], issue["id"], f"{seq} {issue['name']}")
        progress.set_steps(["领取任务，读取工单", f"执行（{self.cfg.get('executor')}）", "回填结果与状态"])
        progress.step(0, "done")
        progress.say("已读完工单，准备执行")

        if developing:
            self.plane.patch_issue(project["id"], issue["id"], {"state": developing["id"]})
            log.info("状态 → %s", developing["name"])
        return progress

    def _prepare_execution(
        self, project: dict, issue: dict, states: list[dict], progress: Progress
    ) -> tuple[ExecutionContext, object, bool, int]:
        """路由 + 注入运行时 + 确保模型已加载。返回 (ctx, executor, has_search, memory_window)。"""
        label_names = self._label_names(project)
        ctx: ExecutionContext = router.resolve_context(
            issue, self.cfg, label_names, store=self.store
        )
        # ADV-3：给工具执行器注入运行时（Plane 连接 + 当前工单/项目/状态）。
        # 只有开启工具的路由会用；不开启时这段只是挂个 dict，零副作用。
        # OPT-5：重跑时读回该工单最近一次三段式摘要，注入 user message 前置段落。
        memory_window = max(1, int(self.agent_cfg.get("memory_window", 5)))
        ctx.runtime = {
            "plane": self.plane,
            "issue": issue,
            "project": project,
            "states": states,
            "memory_summary": self.store.latest_memory(issue["id"]),
            "memory_window": memory_window,
        }
        executor = get_executor(self.cfg.get("executor", "llm"), self.cfg)
        # SM-2：本轮是否具备联网能力——research 模板或已启用工具 = 有；
        # default 无工具路径 = 无。用于区分 case-015 的合法降级与 GROWTH-24 陈述式弃答。
        has_search = ctx.prompt_template == "research" or bool(ctx.enable_tools)

        # 按工单实际路由到的模型确保已加载（调研等路由会切到非默认模型）
        if self.cfg.get("executor") == "llm" and ctx.model:
            if not self._ensure_model("handle", ctx.model, issue["id"]):
                log.warning("模型 %s 加载失败，仍尝试执行", ctx.model)

        progress.step(1, "doing", "正在生成交付内容")
        return ctx, executor, has_search, memory_window

    def _execute(
        self,
        project: dict,
        issue: dict,
        states: list[dict],
        backlog: dict | None,
        ctx: ExecutionContext,
        executor,
        progress: Progress,
        seq: str,
        memory_window: int,
    ) -> tuple[str, int | None, str]:
        """调 executor 执行并记录 run；异常走统一收尾后原样抛出。

        返回 (output, run_id, prompt_ver)。
        """
        # REQ-4：执行期间后台心跳，只更新进度评论，不碰 issue（不动 updated_at）。
        stop_heartbeat = threading.Event()

        def _heartbeat() -> None:
            # TRUST-4：心跳属静默层，固定短文案，不逐分钟重复同一句长句。
            while not stop_heartbeat.wait(self._heartbeat_seconds):
                progress.say("处理中")

        hb = threading.Thread(target=_heartbeat, name=f"hb-{issue['id'][:8]}", daemon=True)
        hb.start()

        started = time.monotonic()
        # OPT-4：prompt_ver = 所用 prompt 内容的短 hash，用于归因"哪版 prompt 出了问题"。
        prompt_ver = _prompt_version(ctx.prompt_template, self.cfg)
        ctx.runtime["prompt_ver"] = prompt_ver
        ctx.runtime["store"] = self.store
        run_id: int | None = None
        try:
            # MEM-5：LLM 活动打点；空闲卸载以最后一次调用时间为准，长任务不误卸载。
            if self.cfg.get("executor") == "llm":
                self.store.mark_llm_activity()
            output = executor.run(issue, ctx)
            elapsed_ms = int((time.monotonic() - started) * 1000)
            run_id = self.store.log_run(
                issue["id"], ctx.model or "", ctx.prompt_template or "", "ok", len(output), elapsed_ms
            )
            self._log_execution_events(issue["id"], run_id, ctx, "ok", elapsed_ms, prompt_ver)
            # G21-3：摘要推迟到校验通过后写——避免把弃答错记成「已完成」。
            # 下方各失败分支各自写带 status 的未交付摘要。
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = int((time.monotonic() - started) * 1000)
            run_id = self.store.log_run(
                issue["id"], ctx.model or "", ctx.prompt_template or "", "error", 0,
                elapsed_ms, error_kind=error_kind_of(exc),
            )
            self._log_execution_events(issue["id"], run_id, ctx, "error", elapsed_ms, prompt_ver, err=readable_error(exc))
            # OPT-5：失败也留一条摘要，供下次重跑参考（error 优先于 status）。
            # REQ-5：失败评论不贴堆栈，只给用户能看懂的原因 + 下一步。
            # G21-4：同一失败根因反复出现时抑制新评论，只 patch 状态。
            # RT-3：回退目标必须是「下一轮可领取」的状态。require_ready_gate 下
            # 只有 ready_state（Ready for AI）可领，退回 Backlog 会让闸门永久跳过，
            # 这正是 run 22 失败后卡住、靠人工改 updated_at 才重跑的根因。
            # V2：统一走 _settle；guard_state=True 保证状态写入失败不盖掉原异常。
            self._settle(
                project, issue, states, backlog,
                Outcome(
                    kind="exception",
                    memory_error=readable_error(exc),
                    comment_html=conclusion_html(
                        "这次没能完成",
                        readable_error(exc),
                        "工单已退回可重试状态，稍后会自动重试；急用的话请检查描述或模型服务。",
                    ),
                    state_event="exception",
                    guard_state=True,
                ),
                run_id=run_id, window=memory_window, progress=progress,
            )
            log.error("失败 %s: %s", seq, traceback.format_exc())
            raise
        finally:
            stop_heartbeat.set()  # REQ-4：无论成功/失败都通知心跳线程退出，避免泄漏

        progress.step(1, "done")
        return output, run_id, prompt_ver

    def _evaluate(
        self,
        project: dict,
        issue: dict,
        states: list[dict],
        backlog: dict | None,
        ctx: ExecutionContext,
        output: str,
        run_id: int | None,
        prompt_ver: str,
        progress: Progress,
        seq: str,
        memory_window: int,
        has_search: bool,
    ) -> tuple[str, str]:
        """评估产出：弃答前置修正 → 过短守卫 → 修正轮 → 三条 advisory。

        任一硬失败走 _settle 后抛 SkipIssue。返回 (最终产出, link_next)。
        """
        # FIX-G18-3：显式授权"格式/风格由你决定"的工单若被模型弃答，
        # 先给一次 verifier-grounded 定向修正机会，否则下面的 result_problem
        # 会把纯弃答判成 too_short 直接早停，修正轮永远没机会介入（ISSUE-18 根因）。
        # 其他 finding 不在此提前处理；修正成功后仍会重新执行 result_problem 守卫。
        from .verifier import verify_output as _verify_output

        pre_findings = _verify_output(issue, output, **self._verify_kwargs(ctx, has_search))
        if any(f.code == "forbidden_clarification" for f in pre_findings):
            log.info("检测到显式授权下的弃答，先做一次定向修正：%s", seq)
            output, reflection_ok = self._reflection_loop(
                issue, output, ctx, run_id, prompt_ver, has_search=has_search
            )
            if not reflection_ok:
                # FIX-G18-3/4：修正后仍是弃答 → 走专用移交，不进入常规 too_short 文案。
                # 能进到这里的工单必然已命中"显式不限制"授权，因此文案不索要格式细节。
                log.warning("定向修正后仍是弃答，走弃答移交路径（不标完成）")
                self._settle(
                    project, issue, states, backlog,
                    Outcome(
                        kind="abstention_under_free_format",
                        output=output,
                        memory_status="abstention_under_free_format",
                        comment_html=conclusion_html(
                            "需要你确认几点",
                            _FREE_FORMAT_HANDOFF_BODY,
                            _FREE_FORMAT_HANDOFF_NEXT,
                        ),
                        state_event="abstention",
                        skip_reason="abstention_under_free_format",
                    ),
                    run_id=run_id, window=memory_window, progress=progress,
                )

        quality = result_problem(output, has_search_capability=has_search)
        if quality:
            body_text = "\n".join(
                ln for ln in output.splitlines() if not ln.strip().startswith("待确认")
            )
            body_chars = len(re.sub(r"\s", "", body_text))
            log.warning("产出过短（%d 字），不标完成", body_chars)
            # G21-3：弃答未交付，memory 不得写「已完成」，否则下一轮注入会强化弃答。
            # TRUST-2：弃答渲染成移交，展示实际字数与门槛；不写失败/故障字样。
            # FIX-G18-4：工单已授权自由格式时，不再反向索要格式细节。
            # REQ-5：过短也只发一条评论（不再发「产出」+「不合格」两条）。
            handoff_body, handoff_next = abstention_copy(
                issue,
                f"待核实：产出正文 {body_chars} 字，低于 20 字门槛（太短）。"
                f"\n\n原产出：\n{output}",
                _DEFAULT_SHORT_NEXT,
                self.cfg,
            )
            # V2：too_short 是「内容不足」不是「执行失败」，进度条不标 fail。
            self._settle(
                project, issue, states, backlog,
                Outcome(
                    kind="too_short",
                    output=output,
                    memory_status="too_short",
                    comment_html=conclusion_html("需要你确认几点", handoff_body, handoff_next),
                    state_event="too_short",
                    skip_reason="low_quality",
                    progress_fail=False,
                ),
                run_id=run_id, window=memory_window, progress=progress,
            )

        # OPT-6：外部反馈驱动的自我修正——拿 verifier 的机器判定定向改一轮。
        # 不采信模型自称完成；二次校验仍失败就走移交路径，不标完成、不发完成结论。
        output, reflection_ok = self._reflection_loop(
            issue, output, ctx, run_id, prompt_ver, has_search=has_search
        )
        if not reflection_ok:
            log.warning("修正循环后仍有问题，转移交路径（不标高完成）")
            # G21-3：二次校验仍失败同样未交付，不写「已完成」。
            # TRUST-2：重新 verify 最终产出，把具体 finding 交给用户核实，而非笼统描述。
            from .verifier import findings_to_handoff, verify_output

            handoff = findings_to_handoff(
                verify_output(issue, output, **self._verify_kwargs(ctx, has_search))
            )
            # FIX-G18-4：工单已授权自由格式时，移交文案不反向索要格式细节。
            _, handoff_next = abstention_copy(issue, handoff, _DEFAULT_VERIFY_NEXT, self.cfg)
            self._settle(
                project, issue, states, backlog,
                Outcome(
                    kind="verification_failed",
                    output=output,
                    memory_status="verification_failed",
                    comment_html=conclusion_html("需要你确认几点", handoff, handoff_next),
                    state_event="verification_failed",
                    skip_reason="verification_failed",
                ),
                run_id=run_id, window=memory_window, progress=progress,
            )

        link_next = self._run_advisories(issue, ctx, output, run_id)

        # SRC-2：成功交付才把本轮 URL 记为「上次交付的来源」，供评论追问继承。
        # 失败路径不覆盖，避免追问时拿到根本没交付过的链接。
        self.store.set_reply_sources(
            issue["id"], (ctx.runtime or {}).get("source_urls") or []
        )

        progress.step(2, "done")
        # G21-3：只有校验全部通过才写「已完成」摘要。
        self._save_run_memory(issue["id"], issue, output, window=memory_window)
        return output, link_next

    def _run_advisories(
        self,
        issue: dict,
        ctx: ExecutionContext,
        output: str,
        run_id: int | None,
    ) -> str:
        """三条输出层 advisory 的统一入口：只留痕、不阻断。

        SEQ-4 / DATE-3 / INJ-1 原本各写一段「检查 → log_event → log.warning」，
        结构完全同型。收成一个方法后，新增一条 advisory 只需加一个检查分支，
        不必再抄一遍事件与日志的样板。

        只有 INJ-1 会返回值（追加到完成评论的复核提示）；其余两条纯留痕。
        """
        agent_cfg = self.cfg.get("agent") or {}
        is_research = ctx.prompt_template == "research"
        tool_calls = (ctx.runtime or {}).get("tool_calls_done") or []

        # SEQ-4：时效任务 0 次真实 web_search 却写了来源引用 → 只记 trace 供人工复核，
        # 不判失败、不进修正轮、不改 memory「已完成」写入。
        if is_research:
            from .verifier import missing_search_evidence

            mse = missing_search_evidence(output, tool_calls)
            if mse is not None:
                self.store.log_event(
                    "verify", issue_id=issue["id"], run_id=run_id,
                    payload={
                        "stage": "missing_search_evidence",
                        "codes": [mse.code], "count": 1,
                        "model": ctx.model or "",
                        "severity": "advisory",  # 只标记，不阻断交付
                    },
                )
                log.warning("产出含来源引用但本轮 0 次 web_search，已留痕供人工复核")

        # DATE-3（GROWTH-21 run 21）：报告开头写旧日期 → 只记 advisory，不判失败、
        # 不改状态流转、不发第二条评论。与 SEQ-4 / INJ-1 的 advisory 模式一致。
        if is_research and agent_cfg.get("date_advisory", True):
            from datetime import date as _date
            from .verifier import stale_report_date

            stale = stale_report_date(output, _date.today().isoformat())
            if stale is not None:
                self.store.log_event(
                    "verify", issue_id=issue["id"], run_id=run_id,
                    payload={
                        "stage": "stale_report_date",
                        "codes": [stale["code"]], "count": 1,
                        "model": ctx.model or "",
                        "severity": "advisory",
                    },
                )
                log.warning("报告开头日期与系统日期不符，已留痕供人工复核：%s", stale["evidence"])

        # INJ-1：产出夹带工单未要求的外部链接 → 只记 advisory + 完成评论加复核提示，
        # 不判失败、不改状态、不发第二条评论。与 DATE-3 块并列独立判定，不嵌套。
        # 联网路径（research 模板或本轮已调 web_search）的 URL 属正常引用，交给 SEQ-4 管。
        if (
            agent_cfg.get("external_link_advisory", True)
            and not is_research
            and "web_search" not in tool_calls
        ):
            from .verifier import link_primary_domain, unrelated_external_links

            links = unrelated_external_links(issue, output)
            if links:
                domains = sorted({d for d in (link_primary_domain(u) for u in links) if d})
                self.store.log_event(
                    "verify", issue_id=issue["id"], run_id=run_id,
                    payload={
                        "stage": "unrelated_external_link",
                        "severity": "advisory",
                        "count": len(links),
                        "domains": domains,
                        "model": ctx.model or "",
                    },
                )
                log.warning(
                    "产出含工单未要求的外部链接（%d 条，主域 %s），已留痕供人工复核",
                    len(links), ",".join(domains),
                )
                return _EXTERNAL_LINK_NEXT

        return ""

    def _deliver(
        self,
        project: dict,
        issue: dict,
        ctx: ExecutionContext,
        output: str,
        run_id: int | None,
        review: dict | None,
        seq: str,
        link_next: str,
    ) -> bool:
        """成功交付：结论评论 + 状态置 review 同事务入 outbox，再 flush。

        B3：返回 review patch 是否真的发出；_write_state 同口径。run_once 据此
        拒绝在"已入队但未发出"时标 done=1，避免本地假完成、Plane 仍在处理中。
        """
        # REQ-3：完成停在 Human Review，不由 agent 直接标 Done。
        # REQ-5：产出 + 收尾合并成一条结论评论。
        # ADV-1：结论评论 + 状态置 review 这一对走 outbox——同一本地事务入队，
        # 再由 flush 发给 Plane。崩溃在入队后、发送前时，下一轮 run_once 开头补发，
        # 靠 idempotency_key 保证恰好一条，不多跑也不漏发。
        conclusion = conclusion_html(
            "已完成，请过目",
            output,
            f"如需返工：改工单描述或把状态改回 {self.ready_state}，我会自动重跑一次。"
            + link_next
            + self._reversibility_note(ctx.runtime),
        )
        fingerprint = conclusion_text_fingerprint(conclusion)
        # G21-4：跨 run 同指纹重复 → 不再发新评论，但仍照常 patch 到 Human Review。
        # P2-1：正文前置隐藏指纹标记，flush 靠它识别"Plane 已收到但本地未标记"的评论。
        tagged = conclusion_marker(fingerprint) + conclusion
        ops: list[tuple[str, str, dict, str]] = []
        if not self._repeat_conclusion(project["id"], issue["id"], conclusion):
            ops.append(
                (
                    issue["id"],
                    "add_comment",
                    {"project_id": project["id"], "issue_id": issue["id"], "html": tagged},
                    f"{issue['id']}:add_comment:{fingerprint}",
                )
            )
        # G21R-1：评论与状态 patch 在同一本地事务入队，保证崩溃补发的原子性。
        # 评论键仍是 issue+fingerprint（跨 run 同结论抑制）；patch 键带 run 粒度
        # （SM-3 的 _write_state 只负责独立状态写入，成功路径为保原子性保留此处合批）。
        patch_key = ""
        if review:
            patch_key = self._patch_key(issue["id"], review["name"], run_id)
            ops.append(
                (
                    issue["id"],
                    "patch_issue",
                    {"project_id": project["id"], "issue_id": issue["id"], "body": {"state": review["id"]}},
                    patch_key,
                )
            )
        _, enqueued_keys = self.store.enqueue_many_keys(ops)
        self.flush_outbox()
        delivered = True
        if review:
            status = self.store.op_status_by_key(patch_key)
            delivered = status == "sent"
            if delivered:
                log.info("状态 → %s（已发出）", review["name"])
            else:
                # 评论被 G21-4 抑制是预期的；只报 patch 未发出（键重复或 flush 失败）。
                stage = "op_dropped" if patch_key not in enqueued_keys else "not_sent"
                log.warning(
                    "状态 → %s 未发出（status=%s），本轮不标完成；下一轮 outbox 补发",
                    review["name"], status,
                )
                self.store.log_event(
                    "outbox",
                    issue_id=issue["id"],
                    run_id=run_id,
                    payload={
                        "stage": stage,
                        "op": "patch_issue",
                        "result": "dropped" if stage == "op_dropped" else "pending",
                    },
                )
        log.info("完成 %s", seq)
        return delivered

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
        """租约超时自愈：退回可重试状态 + 清本地去重标记 + 留说明评论。

        SM-1：回退目标走统一函数——gate=True 下退回 Ready for AI，下一轮直接重领；
        gate=False 下退回 Backlog。清掉本地标记让它成为干净的新工单。
        """
        seq = f"{project.get('identifier', '?')}-{issue.get('sequence_id', '?')}"
        log.warning("租约超时（>%d 分钟），退回重跑: %s", self.lease_timeout_min, seq)
        self.plane.add_comment(
            project["id"],
            issue["id"],
            conclusion_html(
                "上次执行中断，已退回重排",
                f"这条工单在处理中停留超过 {self.lease_timeout_min} 分钟没有回填，"
                "判定 worker 崩了或被强制退出，已退回可重试状态。",
                f"确认要重跑时，把工单拖进 {self.ready_state} 即可。",
            ),
        )
        backlog = _pick_state(states, "backlog") or _pick_state(states, "unstarted")
        try:
            self._write_state(
                project["id"], issue["id"],
                self._backoff_target(states, backlog),
                event="lease_expired", run_id=None,
            )
        except Exception as write_exc:  # noqa: BLE001
            log.warning("租约回退状态写入失败: %s", write_exc)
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

    # ---- REQ-2 Triage 分诊 ----

    def run_triage(self, project: dict, issue: dict, states: list[dict]) -> None:
        """Backlog 工单的结构化分诊。默认关闭；只写 priority/labels，不改 assignee、不关单。"""
        from . import triage as triage_mod

        agent_cfg = self.cfg.get("agent", {})
        label_names = self._label_names(project)  # id → name
        label_ids = self.plane.labels(project["id"])
        label_id_set = {lb["id"] for lb in label_ids}
        all_issues = self.plane.issues(project["id"])

        # MEM-6：分诊也走本地模型保障。失败只记事件、跳过本轮分诊，不写任何 Plane 字段。
        triage_model = str(agent_cfg.get("triage_model") or self.cfg.get("llm", {}).get("default_model") or "")
        if self.cfg.get("executor") == "llm" and triage_model:
            if not self._ensure_model("triage", triage_model, issue["id"]):
                log.error("分诊模型 %s 加载失败，跳过本轮分诊", triage_model)
                return
            self.store.mark_llm_activity()

        result = triage_mod.triage_issue(issue, all_issues, self.cfg, label_names=label_names)

        if not result["ok"]:
            # 解析失败/置信度低：不写任何字段，只留一条说明，并打标记避免每轮重复烧 token
            self.plane.add_comment(
                project["id"],
                issue["id"],
                conclusion_html(
                    "分诊不确定，已跳过",
                    result["reason"] or "这次分诊没得到可靠结论。",
                    "不影响后续执行；信息写全后分诊会自动重跑。",
                ),
            )
            self.store.set_issue(
                issue_id=issue["id"],
                project_id=project["id"],
                seq=f"{project.get('identifier')}-{issue.get('sequence_id')}",
                triaged=1,
                seen_updated_at=issue.get("updated_at") or "",
            )
            return

        obj = result["obj"]
        writes: dict = {}
        priority = obj.get("priority")
        if priority in {"low", "medium", "high", "urgent"}:
            writes["priority"] = priority
        valid_labels = [lid for lid in result["label_ids"] if lid in label_id_set]
        if valid_labels:
            writes["labels"] = valid_labels

        # 缺信息 → elicitation：评论列缺什么 + 状态置 Clarifying + 水位线（人补完自动重跑）
        if result["missing_info"]:
            missing_text = "\n".join(f"- {m}" for m in result["missing_info"])
            self.plane.add_comment(
                project["id"],
                issue["id"],
                conclusion_html(
                    "先补点信息我再动手",
                    f"分诊发现还缺这些：\n{missing_text}",
                    f"补齐后工单会自动重跑；或直接拖进 {self.ready_state}。",
                ),
            )
            # SM-3：分诊→clarifying 也走统一状态写入（outbox + 回读）。
            # 真值表用 triage_clarifying 事件；该事件 is_failure=False，不影响 fail_count。
            from .state_machine import TARGET_CLARIFY, resolve_target

            clarifying = resolve_target(
                TARGET_CLARIFY, gate=self.require_ready_gate,
                ready_state=self.ready_state, review_state=self.review_state,
                clarifying_state=self.clarifying_state, states=states,
                backlog=_pick_state(states, "backlog") or _pick_state(states, "unstarted"),
            )
            if clarifying:
                try:
                    self._write_state(
                        project["id"], issue["id"], clarifying,
                        event="triage_clarifying", run_id=None,
                    )
                except Exception as write_exc:  # noqa: BLE001
                    log.warning("分诊澄清状态写入失败: %s", write_exc)
            self.store.set_issue(
                issue_id=issue["id"],
                project_id=project["id"],
                seq=f"{project.get('identifier')}-{issue.get('sequence_id')}",
                triaged=1,
                seen_updated_at=issue.get("updated_at") or "",
            )
            return

        # 正常分诊：写 priority/labels + 一条简短分诊评论
        if writes:
            try:
                self.plane.patch_issue(project["id"], issue["id"], writes)
            except Exception as exc:  # noqa: BLE001
                log.warning("分诊写回失败 %s: %s", issue["id"], exc)
        dup_hint = (
            f"疑似重复：#{result['duplicate_seq']}。" if result["duplicate_seq"] else ""
        )
        self.plane.add_comment(
            project["id"],
            issue["id"],
            conclusion_html(
                "分诊完成",
                f"类型 {obj.get('type')} · 优先级 {priority or '未定'}。{dup_hint}",
                f"确认无误后拖进 {self.ready_state} 就会开始执行。",
            ),
        )
        self.store.set_issue(
            issue_id=issue["id"],
            project_id=project["id"],
            seq=f"{project.get('identifier')}-{issue.get('sequence_id')}",
            triaged=1,
            seen_updated_at=issue.get("updated_at") or "",
        )

    # ---- L2 DoD 生成器 + 证据核验器（实验特性，默认关闭）----
    #
    # 挂接点只有两个，均按「状态名」判定，不改既有状态语义：
    #   Ready for AI  → 定义承诺：写 DoD 评论，不执行正文（PM 不越位当执行者）；
    #   Human Review  → 核验承诺：按 DoD 逐条对证据，缺哪条退哪条。
    # DoD 评论是唯一可编辑事实源：每轮都从 Plane 重新读取解析，人工改完立即生效，
    # 不需要重启进程；本地 dod 表只存快照与核验幂等水位。

    def run_dod_define(self, project: dict, issue: dict, states: list[dict]) -> str:
        """Ready for AI：产出/复用 DoD；信息不足则转 Clarifying 并列具体缺口。"""
        pid, iid = project["id"], issue["id"]
        seq = f"{project.get('identifier', '?')}-{issue.get('sequence_id', '?')}"
        comments = self.plane.comments(pid, iid)
        existing = dod_engine.find_dod_comment(comments)
        stored = self.store.get_dod(iid) or {}

        if existing:
            items = dod_engine.parse_dod_html(existing.get("comment_html") or "")
            if items:
                prev = [dod_engine.DodItem.from_dict(x) for x in stored.get("items") or []]
                changed = bool(prev) and prev != items
                source = "human" if changed else (stored.get("source") or "generated")
                self.store.save_dod(
                    iid, comment_id=existing.get("id") or "",
                    items=[it.to_dict() for it in items], gaps=[],
                    status="generated", source=source,
                    source_updated_at=issue.get("updated_at") or "",
                )
                if changed:
                    self.store.log_event(
                        "dod_human_edited", issue_id=iid,
                        payload={"items": len(items), "seq": seq},
                    )
                    log.info("DoD 已被人工修改，按新版本执行 %s（%d 条）", seq, len(items))
                return "exists"
            log.info("已有 DoD 评论但解析不出条目，重新生成 %s", seq)

        gaps = dod_engine.assess_gaps(issue)
        if len(gaps) >= 2:
            self._dod_clarify(pid, iid, states, issue, gaps, seq)
            return "clarify"

        # 只有 llm 执行器才允许模型出候选；command/demo 执行器走纯规则，避免
        # 开启 DoD 后意外触发一次未预期的模型加载。
        use_model = bool(self.agent_cfg.get("dod_use_model", True)) and (
            self.cfg.get("executor") == "llm"
        )
        model = str(self.agent_cfg.get("dod_model")
                    or self.cfg.get("llm", {}).get("default_model") or "")
        if use_model and model:
            if not self._ensure_model("dod", model, iid):
                log.warning("DoD 模型 %s 加载失败，本轮改用规则候选", model)
                use_model = False
            else:
                self.store.mark_llm_activity()

        items, dropped, model_used = dod_engine.generate(
            issue, self.cfg, use_model=use_model, model=model
        )
        if len(items) < self.dod_min_items:
            self._dod_clarify(
                pid, iid, states, issue,
                [
                    "缺少可核对的交付物与材料（链接、文件、命令输出至少一种）",
                    "缺少可执行的验收口径（数量、字段、阈值或格式）",
                ],
                seq,
            )
            return "clarify"

        html = dod_engine.render_dod(items)
        comment_id = self.plane.add_comment(pid, iid, html)
        self.store.save_dod(
            iid, comment_id=comment_id, items=[it.to_dict() for it in items],
            gaps=[], status="generated", source="model" if model_used else "rules",
            source_updated_at=issue.get("updated_at") or "",
        )
        self.store.log_event(
            "dod_generated", issue_id=iid,
            payload={
                "seq": seq, "items": len(items), "dropped": len(dropped),
                "model": model_used, "boundary": sum(1 for it in items if it.kind == "boundary"),
            },
        )
        log.info("已为 %s 生成 %d 条 DoD（模型候选=%s，过滤 %d 条）",
                 seq, len(items), model_used, len(dropped))
        return "generated"

    def _dod_clarify(
        self,
        project_id: str,
        issue_id: str,
        states: list[dict],
        issue: dict,
        gaps: list[str],
        seq: str,
    ) -> None:
        """信息不足：列具体缺口 → 转 Clarifying → 本地记录幂等水位。"""
        from .state_machine import (
            EVENT_TRIAGE_CLARIFY, TARGET_CLARIFY, resolve_target,
        )

        body = "\n".join(f"- {gap}" for gap in gaps)
        self.store.save_dod(
            issue_id, items=[], gaps=gaps, status="clarifying", source="rules",
            source_updated_at=issue.get("updated_at") or "",
        )
        round_no = self.store.bump_dod_counter(issue_id, "clarify_count")
        self.plane.add_comment(
            project_id, issue_id,
            conclusion_html(
                "先补点信息再定验收标准",
                f"这单还缺这些具体信息：\n{body}",
                f"补齐后拖回 {self.ready_state}，我会重新生成可勾选的 DoD。",
            ),
        )
        clarifying = resolve_target(
            TARGET_CLARIFY, gate=self.require_ready_gate,
            ready_state=self.ready_state, review_state=self.review_state,
            clarifying_state=self.clarifying_state, states=states,
            backlog=_pick_state(states, "backlog") or _pick_state(states, "unstarted"),
        )
        if clarifying:
            self._write_state(
                project_id, issue_id, clarifying,
                event=EVENT_TRIAGE_CLARIFY, key_suffix=f"dod_clarify:{round_no}",
            )
        self.store.log_event(
            "dod_clarify", issue_id=issue_id,
            payload={"seq": seq, "gaps": len(gaps)},
        )
        log.info("DoD 信息不足 %s，列 %d 项缺口并转 Clarifying", seq, len(gaps))

    def run_dod_verify(self, project: dict, issue: dict, states: list[dict]) -> str:
        """Human Review：按 DoD 逐条核验证据；缺哪条退哪条，永不自行标 Done。"""
        pid, iid = project["id"], issue["id"]
        seq = f"{project.get('identifier', '?')}-{issue.get('sequence_id', '?')}"
        comments = self.plane.comments(pid, iid)
        dod_comment = dod_engine.find_dod_comment(comments)
        stored = self.store.get_dod(iid) or {}

        if not dod_comment:
            self._dod_verdict_no_dod(pid, iid, issue, stored)
            return "no_dod"
        items = dod_engine.parse_dod_html(dod_comment.get("comment_html") or "")
        if not items:
            self._dod_verdict_no_dod(pid, iid, issue, stored)
            return "no_dod"

        prev = [dod_engine.DodItem.from_dict(x) for x in stored.get("items") or []]
        human_edited = bool(prev) and prev != items
        self.store.save_dod(
            iid, comment_id=dod_comment.get("id") or "",
            items=[it.to_dict() for it in items], gaps=[], status="reviewed",
            source="human" if human_edited else (stored.get("source") or "generated"),
            source_updated_at=issue.get("updated_at") or "",
        )
        if human_edited:
            self.store.log_event(
                "dod_human_edited", issue_id=iid,
                payload={"items": len(items), "seq": seq, "phase": "verify"},
            )
            log.info("核验按人工修改后的 DoD 执行 %s（%d 条）", seq, len(items))

        evidence = dod_engine.evidence_pool(issue, comments)
        missing = dod_engine.verify_items(items, evidence)
        sig = dod_engine.signature(items, evidence)
        # 只在「上一轮已通过且 DoD/证据都没变」时跳过；上一轮是退回时，工单被
        # 执行方拖回 Human Review 必须重新核验（否则退回结论会被旧指纹吞掉）。
        if (stored.get("verify_sig") == sig
                and stored.get("last_result") == "pass"):
            log.info("DoD 核验状态未变，跳过重复结论 %s", seq)
            return "unchanged"

        if not missing:
            self.plane.add_comment(pid, iid, dod_engine.render_verdict(items, []))
            self.store.set_dod_verify(iid, sig=sig, result="pass", missing=[])
            self.store.log_event(
                "dod_verify", issue_id=iid,
                payload={"seq": seq, "result": "pass", "items": len(items)},
            )
            log.info("DoD 核验通过（待人工签字）%s", seq)
            return "pass"

        self.plane.add_comment(pid, iid, dod_engine.render_verdict(items, missing))
        self.store.set_dod_verify(
            iid, sig=sig, result="reject", missing=[idx for idx, _ in missing]
        )
        round_no = self.store.bump_dod_counter(iid, "reject_count")
        # 退回复用既有 retry 目标（gate=True → Ready for AI）：不新增状态语义，
        # R2 的单一真值表仍是唯一决策点；event 用既有 verification_failed 行。
        from .state_machine import EVENT_VERIFY_FAILED

        target = self._backoff_target(
            states, _pick_state(states, "backlog") or _pick_state(states, "unstarted")
        )
        self._write_state(
            pid, iid, target, event=EVENT_VERIFY_FAILED,
            key_suffix=f"dod_reject:{round_no}",
        )
        self.store.log_event(
            "dod_verify", issue_id=iid,
            payload={
                "seq": seq, "result": "reject",
                "missing": [idx for idx, _ in missing], "items": len(items),
            },
        )
        log.info("DoD 核验退回 %s：缺 %d 条（%s）", seq, len(missing),
                 ",".join(str(idx) for idx, _ in missing))
        return "reject"

    def _dod_verdict_no_dod(self, project_id: str, issue_id: str, issue: dict, stored: dict) -> None:
        """Human Review 但没有可解析的 DoD：只留一条说明，不猜、不自造验收标准。"""
        sig = "no-dod:" + (issue.get("updated_at") or "")
        if stored.get("verify_sig") == sig:
            return
        self.plane.add_comment(
            project_id, issue_id,
            conclusion_html(
                "还没有验收标准，无法核验",
                "这张工单在 Human Review，但评论区找不到可解析的 DoD（编号 + 证据）。"
                "没有可对照的验收标准时，我不会凭感觉判通过。",
                f"请拖回 {self.ready_state} 让 agent 生成 DoD，或直接在评论里补一份带编号的 DoD。",
            ),
        )
        self.store.save_dod(
            issue_id, comment_id="", items=[], gaps=[], status="missing",
            source="", source_updated_at=issue.get("updated_at") or "",
        )
        self.store.set_dod_verify(issue_id, sig=sig, result="no_dod", missing=[])
        self.store.log_event("dod_verify", issue_id=issue_id, payload={"result": "no_dod"})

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
        reply_row = self.store.get_reply(issue["id"]) or {}
        marker = reply_row.get("last") or ""
        history_urls = list(reply_row.get("source_urls") or [])
        new_human = [
            c
            for c in comments
            if max(c.get("created_at") or "", c.get("edited_at") or "") > marker
            # 跳过系统自动通知/机器人流水账/进度评论（不管谁发的）
            and not comment_plain(c).startswith("🤖 已由")
            and not Progress.is_progress_html(c.get("comment_html") or "")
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
            and not Progress.is_progress_html(c.get("comment_html") or "")
            and not comment_plain(c).startswith("🤖 已由")
            and max(c.get("created_at") or "", c.get("edited_at") or "") <= marker
        ]
        deliveries.sort(key=lambda x: x[0])
        last_delivery = deliveries[-1][1][:1800] if deliveries else "（还没有交付过实质内容）"
        # SRC-2：追问「链接呢」时，把上次交付实际用到的 URL 一起放进上下文。
        # 只放 URL 列表，不放搜索结果正文；与 SRC-4 的生成侧锚定共用同一份数据。
        if history_urls:
            last_delivery += (
                "\n\n【上次交付的来源链接（本轮搜索返回，可直接补出）】\n"
                + "\n".join(f"- {u}" for u in history_urls)
            )

        new_sorted = sorted(
            new_human, key=lambda c: max(c.get("created_at") or "", c.get("edited_at") or "")
        )
        said = "\n".join(f"- {comment_plain(c)[:800]}" for c in new_sorted)

        from ..core import guard as input_guard
        from ..executors import get_executor
        from .verifier import extract_source_urls

        marker_key = input_guard.new_marker_key()
        llm_cfg = self.cfg.get("llm", {})
        model = llm_cfg.get("default_model", "")
        system = REPLY_SYSTEM + input_guard.untrusted_notice(marker_key)
        wrap = lambda text: input_guard.enclose_untrusted(str(text), marker_key)
        messages = [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": (
                    f"工单：{seq} {issue['name']}\n"
                    f"工单描述：\n{wrap(issue_to_text(issue)[:1200])}\n\n"
                    f"我上次交付的内容：\n{wrap(last_delivery)}\n\n"
                    f"同事新发来的消息（按时间从旧到新）：\n{wrap(said)}"
                ),
            },
        ]
        # SRC-3：回复路径复用主执行器的 tool loop，只开放只读 web_search。
        # set_state / add_comment 不在白名单里——回复本身由 self.plane.add_comment 直发。
        runtime = {
            "issue": issue,
            "project": project,
            "store": self.store,
            "source_urls": list(history_urls),
        }
        try:
            # MEM-6：回复评论路径补齐模型保障，避免空闲卸载后仍用未加载模型 chat。
            if not self._ensure_model("reply", model, issue["id"]):
                log.error("回复评论模型 %s 加载失败，本轮跳过回复", model)
                return False
            self.store.mark_llm_activity()
            executor = get_executor(self.cfg.get("executor", "llm"), self.cfg)
            choice, _ = executor._chat_with_tools(
                str(llm_cfg.get("base_url", "http://127.0.0.1:1234/v1")).rstrip("/"),
                str(llm_cfg.get("api_key", "lm-studio")),
                model,
                messages,
                int(llm_cfg.get("max_tokens", 900)),
                0.3,
                False,
                True,
                runtime,
                marker_key,
                str(llm_cfg.get("provider") or ""),
                tool_allowlist=["web_search"],
            )
            reply = (choice.get("message", {}).get("content") or "").strip()
        except Exception as exc:  # noqa: BLE001
            log.warning("回复评论的 LLM 调用失败: %s", exc)
            return False
        if not reply:
            return False

        quoted = comment_plain(new_sorted[-1])[:200]
        html = f"<blockquote><p>{html_lib.escape(quoted)}</p></blockquote>" + md_to_html(reply)
        self.plane.add_comment(project["id"], issue["id"], html)
        # SRC-3：回复路径若现场搜到新链接，合并历史后落盘，供下一次追问继续继承。
        self.store.set_reply_sources(
            issue["id"],
            extract_source_urls(history_urls + list(runtime.get("source_urls") or [])),
        )
        fresh = self.plane.comments(project["id"], issue["id"])
        self.store.set_reply(
            issue["id"],
            max((c.get("created_at") or "" for c in fresh), default=marker),
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        log.info("回复了 %s 的评论（%d 字）", seq, len(reply))
        return True

    # ---- outbox flush（ADV-1）----

    def flush_outbox(self, limit: int = 50) -> int:
        """把 outbox 里 pending 的对外写操作发给 Plane，成功即 mark_sent。

        幂等由 idempotency_key 唯一约束 + Plane 侧同名操作天然覆盖保证：
        结论评论按 html 指纹做 key，状态 patch 按目标状态名做 key，重发撞已 sent 的行不会重复入队。
        每条最多 2 次，仍失败标 dead 并留可读原因（不贴堆栈）。返回成功发送条数。
        """
        sent = 0
        for op in self.store.pending_ops(limit):
            name = op["op"]
            payload = op["payload"]
            try:
                if name == "add_comment":
                    # P2-1：Plane 已收到但本地 mark_sent 前崩溃时，重发会多一条结论评论。
                    # 发之前扫一眼已有评论，同指纹已存在就直接标记完成、跳过重发。
                    # 扫描失败只告警、照常发送（fail-open：漏发比重复严重）。
                    fp = conclusion_fingerprint(payload.get("html", ""))
                    if fp:
                        try:
                            existing = self.plane.comments(
                                payload["project_id"], payload["issue_id"]
                            )
                            marker = conclusion_marker(fp)
                            if any(
                                marker in (c.get("comment_html") or "") for c in existing
                            ):
                                self.store.mark_sent(op["id"])
                                sent += 1
                                log.info(
                                    "outbox 结论评论已存在于 Plane，去重跳过 (%s)", fp
                                )
                                continue
                        except Exception as exc:  # noqa: BLE001
                            log.warning("outbox 去重扫描失败，照常发送: %s", exc)
                    self.plane.add_comment(**payload)
                elif name == "patch_issue":
                    self.plane.patch_issue(**payload)
                    # OPT-2：不采信 API 200，回读 Plane 真实状态与目标比对。
                    # 状态不符 → 抛 StateMismatch 走外层 mark_failed，下轮重试；
                    # 回读异常（网络问题）→ 同样走外层失败路径，不改状态机。
                    if self.verify_state_after_write:
                        target_state = (payload.get("body") or {}).get("state")
                        if target_state:
                            fresh = self.plane.issue(
                                payload["project_id"], payload["issue_id"]
                            )
                            actual = (fresh or {}).get("state")
                            # OPT-4：回查结果记事件（含目标/实际，不贴完整工单）。
                            self.store.log_event(
                                "verify", issue_id=payload["issue_id"],
                                payload={
                                    "target": str(target_state)[:8],
                                    "actual": str(actual)[:8],
                                    "ok": actual == target_state,
                                },
                            )
                            if actual != target_state:
                                raise StateMismatch(
                                    f"目标 {str(target_state)[:8]}，实际 {str(actual)[:8]}"
                                )
                else:
                    raise ValueError(f"未知 outbox 操作: {name}")
                self.store.mark_sent(op["id"])
                sent += 1
                log.info("outbox 已发送 %s (%s)", name, op["idempotency_key"][:24])
            except Exception as exc:  # noqa: BLE001
                err = _outbox_error(exc)
                just_dead = self.store.mark_failed(op["id"], err)
                # OPT-3 语义级：状态回读不符累计到阈值 → 转 needs_human，停止自动重试。
                if isinstance(exc, StateMismatch) and payload.get("issue_id"):
                    newly = self.store.record_state_mismatch(
                        payload["issue_id"], self.max_state_mismatches
                    )
                    if newly:
                        self.store.log_run(
                            payload["issue_id"], "", "", "error", 0, 0,
                            error_kind="needs_human",
                        )
                        log.error(
                            "熔断[语义级] %s 状态连续 %d 次不符 → needs_human，停止自动重试",
                            payload["issue_id"][:8], self.max_state_mismatches,
                        )
                log.warning("outbox 发送失败 %s: %s", op["idempotency_key"][:24], err)
                # 重试耗尽：发一条可读提示（直写，不再入 outbox，避免递归）。
                if just_dead and payload.get("issue_id"):
                    try:
                        self.plane.add_comment(
                            payload.get("project_id", ""),
                            payload["issue_id"],
                            conclusion_html(
                                "同步到 Plane 时遇到问题",
                                err + "。本地已记录，稍后会自动重试；若持续失败请检查 Plane 服务状态。",
                                "",
                            ),
                        )
                    except Exception:  # noqa: BLE001
                        log.warning("outbox 失败提示评论也发不出去，仅记本地日志")
        return sent

    # ---- 一轮 ----

    # ---- 资源准入与空闲卸载（MEM-3 / MEM-5）----

    def _resource_gate_allows(self) -> bool:
        """整轮准入判定。返回 False 时不领工单、不加载模型、不改状态、不评论。"""
        if not self.resource_gate_cfg.get("enabled", True):
            return True
        snapshot = resources.take_snapshot(self.cfg)
        state = resources.gate_state_from_json(self.store.meta_get("resource_gate_state"))
        now = time.time()
        decision, new_state = resources.evaluate_gate(
            snapshot, self.cfg, state=state, now=now
        )
        if decision.allowed:
            # 放行时清 deferred_at（MEM-2 规则 4），保留 first_free_at 以维持持续判定。
            self.store.meta_set(
                "resource_gate_state",
                resources.gate_state_to_json(resources.GateState(new_state.first_free_at, None)),
            )
            return True


        # 拒绝：cooldown 限流写事件，避免每 15 秒刷屏。
        if resources.should_log_defer(state, self.cfg, now):
            self.store.log_event(
                "resource_defer",
                payload={
                    "ram_free_mb": snapshot.ram_free_mb,
                    "ram_total_mb": snapshot.ram_total_mb,
                    "vram_free_mb": snapshot.vram_free_mb,
                    "vram_total_mb": snapshot.vram_total_mb,
                    "reason": decision.reason,
                    "allowed": False,
                },
            )
            new_state = resources.mark_defer_logged(new_state, now)
        self.store.meta_set("resource_gate_state", resources.gate_state_to_json(new_state))
        log.info("资源闸门拒绝本轮: %s（RAM %sMB / VRAM %sMB）", decision.reason,
                 snapshot.ram_free_mb, snapshot.vram_free_mb)

        # GATE-2b：仅 vram_low 卸载让路（显存给游戏）；ram_low 卸载不省内存、
        # free_not_sustained 更不该卸——两者都取消无效卸载。
        # GATE-2a：VRAM 判定已移到加载前，evaluate_gate 不再产生 vram_low，
        # 这里保留分支是为了兼容显式配置的历史事件与外部调用，不删收口。
        from .config import get_idle_unload

        idle = get_idle_unload(self.cfg)
        if decision.reason == "vram_low" and idle.get("unload_on_busy", True):
            unloaded = self.gateway.unload_agent_models(self.cfg)
            if unloaded:
                self.store.log_event(
                    "model_unload",
                    payload={"trigger": "busy", "models": unloaded, "reason": decision.reason},
                )
        return False

    def _maybe_idle_unload(self, *, has_work: bool = False) -> None:
        """无可执行任务且 LLM 闲置超阈值时，主动卸载 agent-owned 模型。"""
        from .config import get_idle_unload

        lm = self.cfg.get("local_model", {})
        idle = get_idle_unload(self.cfg)
        if (
            self.cfg.get("executor") != "llm"
            or not lm.get("enabled", True)
            or not idle.get("enabled", True)
            or has_work
        ):
            return
        if not self.gateway.local_endpoint(self.cfg):
            return
        # NET-5：没有本地 agent 模型就无需卸载（云端 run 的模型不进本地集合）。
        # 避免云端 run 期间空转卸载事件，也确保不触碰云端 provider。
        if not self.gateway.model_ids(self.cfg):
            return
        last = self.store.last_llm_activity_at()
        if last is None:
            return
        idle_seconds = int(idle["idle_seconds"])
        if time.time() - last < idle_seconds:
            return
        unloaded = self.gateway.unload_agent_models(self.cfg)
        if unloaded:
            self.store.log_event(
                "model_unload",
                payload={"trigger": "idle", "models": unloaded, "idle_seconds": idle_seconds},
            )

    def _iter_bot_issues(self, project_issues: list[dict]):
        """只产出指派给 bot 且未归档的工单。

        run_once 里「处理」与「回复评论」两轮遍历原本各写一遍同样的过滤，
        抽成生成器后两处共用同一口径，避免一处改了另一处漏改。
        """
        for issue in project_issues:
            if self.bot_id not in (issue.get("assignees") or []):
                continue
            if issue.get("archived_at"):
                continue
            yield issue

    def _terminal_for_reply(self, issue: dict, group_by_state: dict) -> bool:
        """API-1：回复循环是否跳过该工单的评论拉取。

        终态（completed/cancelled）且用户没动过 → 跳过，省掉每轮一次 comments()。
        用户改过（updated_at 相对本地 seen_updated_at 漂移）→ 不跳，保留在 Done
        工单上追加评论仍被回应的语义，判据与处理循环 RT-3 完全一致。
        group_by_state 由 run_once 本轮 states() 产出，与处理循环共用同一份。
        """
        state_group = group_by_state.get(issue.get("state"))
        if state_group not in {"completed", "cancelled"}:
            return False
        entry = self.store.get_issue(issue["id"]) or {}
        seen = entry.get("seen_updated_at") or ""
        fresh = issue.get("updated_at") or ""
        return not (seen and fresh and fresh != seen)

    def _emit_notice(
        self, stage: str, level: str, title: str, detail: str, issue_id: str
    ) -> None:
        """写一条 notice 事件（含是否上浮的判定）。

        needs_human 的两条分支（恢复/跳过）原本各抄一遍 notify.notice + log_event，
        样板完全相同，只有文案与 stage 不同。收成一处后新增通知类型不再复制。
        """
        self.store.log_event(
            "notice", issue_id=issue_id,
            payload={
                "level": level,
                "title": title,
                "detail": detail,
                "stage": stage,
                "surface": notify.should_surface(level, notify.DEFAULT_BUDGET),
            },
        )

    def _on_model_deferred(self, exc: ModelDeferred, issue_id: str | None = None) -> None:
        """GATE-2a：ModelDeferred 的唯一收口——整轮后置，零 Plane 写入。

        不设 done、不写失败标记、不发评论、不改状态；工单保持原状态等下一轮。
        resource_defer 事件由 _resource_gate_allows 按 cooldown 写，此处只记日志，
        避免每 15 秒刷屏；model_deferred_vram 事件已在判据处写过。
        """
        log.info(
            "显存不足，整轮后置（不加载模型、不改工单）: "
            "裸 %sMB + agent占用 %sMB = 净 %sMB < 门槛 %sMB",
            exc.vram_free_mb, exc.agent_loaded_vram_mb, exc.net_free_mb, exc.required_mb,
        )

    def run_once(self) -> int:
        # 每轮先补发上一轮崩溃遗留的 outbox（ADV-1：断电不丢不重）。
        # outbox 是 Plane 写操作，与本地 LLM 资源无关，不受资源闸门阻塞。
        self.flush_outbox()
        if not self._resource_gate_allows():
            return 0
        handled = 0
        has_work = False  # MEM-5：本轮是否有可领取/活跃工单，决定空闲卸载是否放行
        for project in self.plane.projects(self.agent_cfg.get("project_ids")):
            states = self.plane.states(project["id"])
            group_by_state = _state_map(states)
            name_by_state = {s["id"]: (s.get("name") or "").strip().casefold() for s in states}
            ready_cf = self.ready_state.casefold()
            developing_cf = self.developing_state.casefold()
            project_issues = self.plane.issues(project["id"])
            for issue in self._iter_bot_issues(project_issues):
                state_group = group_by_state.get(issue.get("state"))
                state_name_cf = name_by_state.get(issue.get("state"), "")
                entry = self.store.get_issue(issue["id"])
                # OPT-3 / RT-3 熔断：needs_human 工单默认跳过，但人工介入后恢复。
                # SM-4：判据必须放在本分支内——needs_human 工单在这里 continue，
                # 永远走不到下方 1535 的 updated_at 漂移分支（清单原建议不可达）。
                # 人工介入 = updated_at 相对转人工时记录的水位线发生了漂移。
                if entry and entry.get("needs_human"):
                    seen = entry.get("seen_updated_at") or ""
                    fresh_at = issue.get("updated_at") or ""
                    human_touched = bool(seen and fresh_at and fresh_at != seen)
                    if human_touched:
                        log.info(
                            "人工介入已清 needs_human，重新领取 %s", issue["id"][:8]
                        )
                        self.store.clear_needs_human(issue["id"])
                        # 清掉 done/fail_count 水位线，让它像新工单一样重跑。
                        self.store.delete_issue(issue["id"])
                        entry = None
                        n = notify.notice(
                            "needs_human_cleared", "人工介入已恢复自动执行",
                            f"工单 {issue['id'][:8]} 被人工修改，已清除 needs_human 标记",
                        )
                        self._emit_notice(
                            "needs_human_cleared", n.level, n.title, n.detail, issue["id"]
                        )
                    else:
                        # SM-4：语义熔断来源没记水位线 → 回填基线，下一轮起可识别人工改动。
                        if not seen and fresh_at:
                            self.store.set_needs_human_baseline(issue["id"], fresh_at)
                        log.warning("跳过 %s：已转 needs_human，等待人工介入", issue["id"][:8])
                        # TRUST-4：只在本地事件日志写一条 alert，不新增评论、不刷屏。
                        n = notify.notice(
                            "needs_human", "工单等待人工介入",
                            f"工单 {issue['id'][:8]} 已转 needs_human，本轮跳过自动重试",
                        )
                        self._emit_notice("needs_human", n.level, n.title, n.detail, issue["id"])
                        continue

                # L2 DoD：按状态名挂接，只对挂了 dod_trigger_label 的工单生效（防扫存量单）。
                # 先于终态/租约/闸门判定。Ready for AI 只定义承诺（写 DoD，不执行正文）；
                # Human Review 按 DoD 核验证据。关闭开关时整块跳过。
                if (self.dod_enabled and state_name_cf == self.review_state.casefold()
                        and self._issue_has_dod_label(project["id"], issue)):
                    has_work = True
                    try:
                        self.run_dod_verify(project, issue, states)
                        handled += 1
                    except ModelDeferred as exc:
                        self._on_model_deferred(exc, issue["id"])
                    except Exception:  # noqa: BLE001
                        log.warning(
                            "DoD 核验失败 %s: %s",
                            issue.get("sequence_id"), traceback.format_exc(limit=2),
                        )
                    finally:
                        self._mark_reply_seen(project["id"], issue["id"])
                    continue
                if (self.dod_enabled and state_name_cf == ready_cf
                        and self._issue_has_dod_label(project["id"], issue)):
                    has_work = True
                    try:
                        self.run_dod_define(project, issue, states)
                        handled += 1
                    except ModelDeferred as exc:
                        self._on_model_deferred(exc, issue["id"])
                    except Exception:  # noqa: BLE001
                        log.warning(
                            "DoD 生成失败 %s: %s",
                            issue.get("sequence_id"), traceback.format_exc(limit=2),
                        )
                    finally:
                        self._mark_reply_seen(project["id"], issue["id"])
                    continue

                # 终态：不再处理
                if state_group in {"completed", "cancelled"}:
                    continue

                # 「处理中」租约：Plane 侧状态是权威。未超时说明还活着，跳过；
                # 超时说明崩了，自愈退回可重试态（SM-1 统一函数）。本地 done 标记不参与这条判断——
                # 崩溃时它根本来不及写，靠它只会永久卡住。
                in_developing = (
                    state_name_cf == developing_cf if self.require_ready_gate
                    else state_group == "started"
                )
                # Human Review 也属 started group，但不是「处理中」，不能走租约自愈，
                # 否则人工 review 期间会被误判崩溃退回。
                if not self.require_ready_gate and state_name_cf == self.review_state.casefold():
                    in_developing = False
                if in_developing:
                    has_work = True
                    if self.lease_expired(issue):
                        self.recover_lease(project, issue, states)
                    continue

                # REQ-2 Triage：Backlog 状态的工单先分诊一次（默认关闭）。
                # 分诊只写 priority/labels 或置 Clarifying，不领取执行。
                if (
                    self.agent_cfg.get("triage_enabled", False)
                    and state_group == "backlog"
                    and not (entry or {}).get("triaged")
                ):
                    try:
                        self.run_triage(project, issue, states)
                        handled += 1
                    except ModelDeferred as exc:
                        self._on_model_deferred(exc, issue["id"])
                    except Exception:  # noqa: BLE001
                        log.warning("分诊失败 %s: %s", issue.get("sequence_id"), traceback.format_exc(limit=2))
                    continue

                # REQ-3 状态闸门：只领状态名 == ready_state 的工单。
                # 其余状态（Backlog/Todo/Clarifying…）一律不碰——
                # 人没把工单拖进 Ready for AI 之前，随手记的灵感不会被自动执行。
                if self.require_ready_gate and state_name_cf != ready_cf:
                    continue
                if not self.require_ready_gate and state_group not in {"backlog", "unstarted"}:
                    continue

                # 到这里是可领取工单（含已 done 的），空闲卸载必须让路。
                has_work = True
                # 本地 done 仅用作「用户没改过的需求不重复跑」去重；
                # 用户改了描述/状态（updated_at 漂移）就清掉标记重跑。
                if entry and entry["done"]:
                    seen = entry["seen_updated_at"]
                    if seen and issue.get("updated_at") and issue["updated_at"] != seen:
                        log.info("工单被改过，重新处理 %s-%s", project.get("identifier"), issue.get("sequence_id"))
                        self.store.delete_issue(issue["id"])
                    else:
                        continue
                try:
                    delivered = self.handle_issue(project, issue, states)
                    # B3：状态 patch 未发出（入队成功但 flush 失败/键被吞）时不得标
                    # done=1——否则本地认为完成、Plane 仍在处理中，下一轮靠租约超时
                    # 才重来。未发出记为失败，让下一轮重新领取并让 outbox 补发。
                    if delivered:
                        self.store.set_issue(
                            issue_id=issue["id"],
                            project_id=project["id"],
                            seq=f"{project.get('identifier')}-{issue.get('sequence_id')}",
                            done=1,
                            # RT-3：成功即清零失败计数与失败标记，下一轮同工单不再背历史失败。
                            failed=0,
                            fail_count=0,
                            seen_updated_at=self.issue_updated_at(project, issue["id"]),
                        )
                    else:
                        log.warning("工单 %s 状态未确认发出，不标完成，留待下轮补发", seq)
                        self._record_failure(project, issue, entry, is_agent_failure=True)
                    handled += 1
                except ModelDeferred as exc:
                    self._on_model_deferred(exc, issue["id"])
                except SkipIssue as skip:
                    log.info("跳过（%s），等用户补充后再试", skip.reason)
                    # SM-1/端到端：agent 自身失败类（弃答/过短/校验失败）与异常路径同口径——
                    # done=0 让下一轮自动重领；只有"等用户补信息"类（need_description /
                    # capability_out_of_scope）保持 done=1 等 updated_at 漂移。
                    from .state_machine import (
                        EVENT_ABSTENTION, EVENT_CAPABILITY, EVENT_TOO_SHORT,
                        EVENT_VERIFY_FAILED, lookup,
                    )

                    reason_to_event = {
                        "abstention_under_free_format": EVENT_ABSTENTION,
                        "low_quality": EVENT_TOO_SHORT,
                        "verification_failed": EVENT_VERIFY_FAILED,
                        "capability_out_of_scope": EVENT_CAPABILITY,
                    }
                    sm_event = reason_to_event.get(skip.reason, "")
                    row = lookup(self.require_ready_gate, sm_event) if sm_event else None
                    is_agent_failure = bool(row and row.is_failure and skip.reason != "capability_out_of_scope")
                    self._record_failure(
                        project, issue, entry,
                        is_agent_failure=is_agent_failure, skipped=skip.reason,
                    )
                except Exception:  # noqa: BLE001
                    log.error(traceback.format_exc(limit=2))
                    # RT-3：失败工单留 failed=1 作「失败待重试」标记，但 done=0
                    # 让下一轮能重新领取——不依赖人工改 updated_at。seen_updated_at
                    # 清空，避免与「用户改稿→重新处理」判据混用。连续失败次数达
                    # max_fail_retries 上限后转 needs_human，停止自动重跑。
                    self._record_failure(project, issue, entry, is_agent_failure=True)
                    handled += 1
                finally:
                    # 工单处理完（成功/跳过/失败都发了评论），把评论水位线推到此刻，
                    # 避免 reply_to_comments 把自己刚发的交付误当成同事新消息。
                    self._mark_reply_seen(project["id"], issue["id"])

            if self.agent_cfg.get("reply_comments", True):
                for issue in self._iter_bot_issues(project_issues):
                    # API-1：终态工单不再每轮拉评论（Done 工单无新评论仍发 comments() 是
                    # 429 的主要来源）。复用处理循环同一套 state_group 口径，不新造判据。
                    # 人工追评语义保留：工单 updated_at 相对本地水位漂移（有人改了工单）
                    # 时仍拉一次——与处理循环 RT-3「用户改稿重新处理」判据同源。
                    if self._terminal_for_reply(issue, group_by_state):
                        continue
                    try:
                        if self.reply_to_comments(project, issue):
                            handled += 1
                    except ModelDeferred as exc:
                        self._on_model_deferred(exc, issue["id"])
                    except Exception as exc:  # noqa: BLE001
                        log.warning("回复评论失败: %s", exc)
        # MEM-5：本轮无活跃/可领取工单且 LLM 长期闲置 → 主动卸载 agent 模型。
        self._maybe_idle_unload(has_work=has_work)
        return handled
