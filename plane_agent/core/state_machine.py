"""状态流转单一真值表（SM-6）——所有状态写入的唯一口径来源。

背景：历史上 G21R-1 / DATE / INJ / RT-3 每批都在 worker.py 里就地打补丁，
同一"失败"结果散落 5 条回退分支、退回两个互相冲突的目标状态（Backlog 与
Ready for AI），闸门 require_ready_gate=True 只认 Ready for AI，导致 4 条
退回 Backlog 的分支成为永久死路。本模块把"什么事件 → 什么目标状态 → 什么
文案键 → 怎么计数"收敛成一张表，worker 的回退函数、文案选择、计数规则
全部从表派生，消除注释/文案/代码/文档四处漂移。

设计原则：
- 纯数据 + 纯函数，不调 Plane、不调 LLM、不取时钟、不抛异常（除查表未命中）。
- 8 类事件 × 2 种 gate 模式 = 16 行，测试遍历表自动扩展。
- target_kind 是抽象角色（review / retry / clarifying / unchanged），
  由 resolve_target() 结合 states 与 gate 解析成真实状态 id。
  retry 在 gate=True 下解析为 ready_state（可领取），否则 backlog。
"""
from __future__ import annotations

from dataclasses import dataclass

# 八类事件（与 worker 的成功/5 失败/租约/能力/分诊场景一一对应）
EVENT_SUCCESS = "success"
EVENT_EXCEPTION = "exception"
EVENT_ABSTENTION = "abstention"
EVENT_TOO_SHORT = "too_short"
EVENT_VERIFY_FAILED = "verification_failed"
EVENT_LEASE_EXPIRED = "lease_expired"
EVENT_CAPABILITY = "capability_out_of_scope"
EVENT_TRIAGE_CLARIFY = "triage_clarifying"

EVENTS: tuple[str, ...] = (
    EVENT_SUCCESS,
    EVENT_EXCEPTION,
    EVENT_ABSTENTION,
    EVENT_TOO_SHORT,
    EVENT_VERIFY_FAILED,
    EVENT_LEASE_EXPIRED,
    EVENT_CAPABILITY,
    EVENT_TRIAGE_CLARIFY,
)

GATE_MODES: tuple[bool, ...] = (True, False)

# 目标角色
TARGET_REVIEW = "review"
TARGET_RETRY = "retry"
TARGET_CLARIFY = "clarifying"
TARGET_UNCHANGED = "unchanged"

# 文案键（worker 侧据此选择 next_step 常量；此处只存 key，文案留 worker 定义）
NEXT_SUCCESS = "success"
NEXT_EXCEPTION = "exception"
NEXT_ABSTENTION = "abstention"
NEXT_SHORT = "short"
NEXT_VERIFY = "verify"
NEXT_LEASE = "lease"
NEXT_CAPABILITY = "capability"
NEXT_CLARIFY = "clarify"


@dataclass(frozen=True)
class Transition:
    """一行真值：(gate, 事件) → (目标角色, 文案键, 计数规则)。"""

    gate: bool
    event: str
    target_kind: str
    next_key: str
    # 计数规则：reset = 成功清零失败计数；incr = 失败计数+1；none = 不动
    count_rule: str
    # 是否属于"失败"语义（决定 fail_count / needs_human 熔断是否参与）
    is_failure: bool
    # 是否终止自动重试（成功/终态）
    terminal: bool


def _target_for(event: str, gate: bool) -> str:
    if event == EVENT_SUCCESS:
        return TARGET_REVIEW
    if event == EVENT_TRIAGE_CLARIFY:
        return TARGET_CLARIFY
    if event == EVENT_EXCEPTION:
        # 异常路径 RT-3 已修：gate=True → ready，否则 backlog。
        return TARGET_RETRY
    # 弃答 / 过短 / 校验失败 / 租约超时 / 能力不足：统一 retry 角色。
    return TARGET_RETRY


def _next_for(event: str) -> str:
    return {
        EVENT_SUCCESS: NEXT_SUCCESS,
        EVENT_EXCEPTION: NEXT_EXCEPTION,
        EVENT_ABSTENTION: NEXT_ABSTENTION,
        EVENT_TOO_SHORT: NEXT_SHORT,
        EVENT_VERIFY_FAILED: NEXT_VERIFY,
        EVENT_LEASE_EXPIRED: NEXT_LEASE,
        EVENT_CAPABILITY: NEXT_CAPABILITY,
        EVENT_TRIAGE_CLARIFY: NEXT_CLARIFY,
    }[event]


def _build_table() -> tuple[Transition, ...]:
    rows: list[Transition] = []
    for gate in GATE_MODES:
        for event in EVENTS:
            is_success = event == EVENT_SUCCESS
            rows.append(
                Transition(
                    gate=gate,
                    event=event,
                    target_kind=_target_for(event, gate),
                    next_key=_next_for(event),
                    count_rule="reset" if is_success else ("incr" if event != EVENT_TRIAGE_CLARIFY else "none"),
                    is_failure=not is_success and event != EVENT_TRIAGE_CLARIFY,
                    terminal=is_success,
                )
            )
    return tuple(rows)


# 单一真值表：8 事件 × 2 gate = 16 行
TRANSITIONS: tuple[Transition, ...] = _build_table()


def lookup(gate: bool, event: str) -> Transition:
    """按 (gate, 事件) 查表；未登记的事件抛 KeyError（配置错误要 fail loud）。"""
    for row in TRANSITIONS:
        if row.gate == gate and row.event == event:
            return row
    raise KeyError(f"未登记的状态流转: gate={gate}, event={event}")


def resolve_target(
    target_kind: str,
    *,
    gate: bool,
    ready_state: str,
    review_state: str,
    clarifying_state: str,
    states: list[dict],
    backlog: dict | None,
    developing: dict | None = None,
) -> dict | None:
    """把抽象目标角色解析成真实 Plane 状态 dict。

    gate=True 的 retry 解析为 ready_state（唯一可领取态），找不到才回退
    backlog 并交调用方 log.error；gate=False 直接回 backlog。
    """
    by_name = lambda name: next(
        (s for s in states if (s.get("name") or "").strip().casefold() == (name or "").strip().casefold()),
        None,
    )
    if target_kind == TARGET_REVIEW:
        # B4：review 只按名字精确匹配。原先找不到就回退 completed 组（Plane 默认 Done），
        # 静默违反「agent 绝不自己标 Done」。宁可不交付也不误标——返回 None。
        return by_name(review_state)
    if target_kind == TARGET_CLARIFY:
        return by_name(clarifying_state) or backlog
    if target_kind == TARGET_RETRY:
        if gate:
            return by_name(ready_state) or backlog
        return backlog
    if target_kind == TARGET_UNCHANGED:
        return None
    raise KeyError(f"未知目标角色: {target_kind}")


def retry_target(
    *, gate: bool, ready_state: str, states: list[dict], backlog: dict | None
) -> dict | None:
    """SM-1 统一回退目标解析——5 条失败分支共用这一个入口。"""
    return resolve_target(
        TARGET_RETRY, gate=gate, ready_state=ready_state,
        review_state="", clarifying_state="", states=states, backlog=backlog,
    )
