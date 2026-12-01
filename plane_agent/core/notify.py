"""TRUST-4：通知分级（确定性规则，不调 LLM、不接外部渠道）。

四层模型：silent（常规完成/心跳，只写日志）、summary（低价值更新）、
alert（失败/需人工介入）、urgent（服务不可达/安全事件）。
本轮只做「事件分级 + 本地事件日志」，不实现邮件 / IM / Webhook / 系统通知，
也不做跨日预算持久化；budget_left 由调用方按当日剩余额度传入。
"""
from __future__ import annotations

from typing import NamedTuple

LEVELS = ("silent", "summary", "alert", "urgent")
DEFAULT_BUDGET = 3  # 每日固定预算起点（本轮不做跨日计数）


class Notice(NamedTuple):
    level: str
    title: str
    detail: str


# 事件类型 → 层级；纯函数查表，未知事件归静默层，避免误打扰。
_CLASSIFY = {
    "progress_heartbeat": "silent",
    "conclusion": "summary",
    "needs_human": "alert",
    "state_mismatch": "alert",
    "plane_unreachable": "urgent",
}


def classify(kind: str) -> str:
    """返回事件所属层级；未在表中登记的事件一律静默。"""
    return _CLASSIFY.get(kind, "silent")


def should_surface(level: str, budget_left: int) -> bool:
    """是否需要触达人。只有 alert / urgent 可触达；urgent 绕过预算硬限制。

    urgent 绕过预算的理由：服务不可达与安全事件属于必须即时可见的事件，
    日预算用于抑制常规打扰，不应成为漏报这类事件的原因。
    """
    if level == "urgent":
        return True
    if level == "alert":
        return budget_left > 0
    return False


def notice(kind: str, title: str, detail: str) -> Notice:
    """按事件类型构造一条结构化通知记录。"""
    return Notice(classify(kind), title, detail)
