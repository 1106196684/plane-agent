"""结论文案的渲染、指纹与移交文案选择。

从 worker.py 拆出（V2 架构批）。这块负责「交付/移交」的对外表达：
- `conclusion_html`：一条 run 只发一条结论评论的 HTML 结构；
- `conclusion_marker` / `conclusion_fingerprint` / `conclusion_text_fingerprint`：
  隐藏指纹，用于跨 run 重复评论抑制与 outbox 幂等去重（同一把尺子，不另造轮子）；
- `abstention_copy`：按工单情况选择移交文案（自由格式 / 时效 / 默认）。

拆分理由：这些函数不依赖 Worker 实例状态，只依赖入参；留在 worker 里会被
1900 行的编排逻辑淹没，也难以被单独测试。
"""
from __future__ import annotations

import hashlib
import html as html_lib

from .text import md_to_html


def conclusion_html(headline: str, body: str, next_step: str) -> str:
    """REQ-5：一条 run 只发一条结论评论——首句人话 + 正文 + 一条下一步。"""
    parts = [f"<p><strong>{html_lib.escape(headline)}</strong></p>"]
    if body:
        parts.append(md_to_html(body))
    if next_step:
        parts.append(f"<p><em>{html_lib.escape(next_step)}</em></p>")
    return "".join(parts)


# FIX-G18-4：工单已显式授权"格式/风格由你决定"时，弃答移交文案不得反向索要
# 格式细节——那会让用户误以为要补回本来已经授权 agent 自行决定的内容。
FREE_FORMAT_HANDOFF_BODY = (
    "待核实：本次产出仍是澄清/弃答，未交付正文。\n"
    "工单已声明格式/风格不限；请补充素材范围、事实依据或验收口径，而不是格式细节。"
)
# SM-1：统一表述为「可重试状态」——gate=True 下实际退回 Ready for AI，
# 不再谎称 Backlog；gate=False 下目标就是 Backlog，表述仍成立。
RETRY_STATE_NEXT = "工单已退回可重试状态，改完会自动再试。"
FREE_FORMAT_HANDOFF_NEXT = RETRY_STATE_NEXT
DEFAULT_SHORT_NEXT = (
    "工单已退回可重试状态。请把要什么产物、什么格式、可参考的素材写进描述，改完会自动再试。"
)
DEFAULT_VERIFY_NEXT = "请把要什么产物、条数与格式写清楚，改完描述会自动重试。"
# INJ-1：只在检出工单未要求的外部链接时追加到完成评论的 next_step；
# advisory 不阻断交付，状态仍 patch 到 Human Review，评论仍只有一条。
EXTERNAL_LINK_NEXT = "⚠️ 校验提示：产出含工单未要求的外部链接，请人工核实来源后再采信。"
# G21-5：时效/事实任务缺联网能力时的移交文案。问题不在格式，不能让用户补格式/素材。
REALTIME_HANDOFF_BODY = (
    "待核实：本任务需要联网核实实时信息，但本次执行未启用联网检索，未交付正文。\n"
    "可选做法：给工单打「调研」标签后重跑；或确认已配置联网检索密钥。"
)
REALTIME_HANDOFF_NEXT = RETRY_STATE_NEXT


def abstention_copy(
    issue: dict, default_body: str, default_next: str, cfg: dict | None = None
) -> tuple[str, str]:
    """FIX-G18-4 + G21-5：按工单情况选择移交文案的 (body, next_step)。

    优先级：free_format（FIX-G18）> realtime_signal（G21-5）> 默认。
    free_format 判定复用 verifier 的 issue_allows_free_format，与弃答 finding
    同一正则；realtime 判定复用 router 的 realtime_signal，与兜底路由同一词表，
    不出现"路由判成时效、文案却索要格式"的口径分裂。cfg 不传时不启用时效分支。
    """
    from .router import realtime_signal
    from .verifier import issue_allows_free_format

    if issue_allows_free_format(issue):
        return FREE_FORMAT_HANDOFF_BODY, FREE_FORMAT_HANDOFF_NEXT
    if (
        cfg is not None
        and "待确认" in default_body
        and realtime_signal(issue, cfg)
    ):
        return REALTIME_HANDOFF_BODY, REALTIME_HANDOFF_NEXT
    return default_body, default_next


# P2-1：结论评论的隐藏指纹标记。Plane 的 add_comment 是新建而非覆盖，"发送成功、
# mark_sent 前崩溃"窗口会重复发一条。flush 前扫描已有评论，命中同指纹即视为已送达。
# 用户不可见（HTML 注释，comment_plain 剥掉），但 API 原始 comment_html 里保留。
_CONCLUSION_MARKER_PREFIX = "<!--plane-agent-conclusion:"
_CONCLUSION_MARKER_SUFFIX = "-->"


def conclusion_marker(fingerprint: str) -> str:
    """生成结论评论的隐藏标记；指纹来自不含标记的正文 hash，避免循环依赖。"""
    return f"{_CONCLUSION_MARKER_PREFIX}{fingerprint}{_CONCLUSION_MARKER_SUFFIX}"


def conclusion_fingerprint(html: str) -> str | None:
    """从评论 HTML 提取结论指纹；非本 agent 结论评论返回 None。"""
    if not html.startswith(_CONCLUSION_MARKER_PREFIX):
        return None
    end = html.find(_CONCLUSION_MARKER_SUFFIX, len(_CONCLUSION_MARKER_PREFIX))
    return html[len(_CONCLUSION_MARKER_PREFIX):end] if end >= 0 else None


def conclusion_text_fingerprint(html: str) -> str:
    """G21-4：结论评论正文（不含隐藏标记）的指纹。

    与成功路径既有的 hashlib.sha256(conclusion)[:16] 完全同口径，
    供跨 run 重复抑制与 P2-1 幂等去重共用一把尺子，不另造轮子。
    """
    return hashlib.sha256((html or "").encode("utf-8")).hexdigest()[:16]
