"""OPT-5：记忆分层——三段式摘要 + 规则压缩（纯确定性，不调 LLM）。

依据：多轮对话后指令理解率下降；本地 8B 多跑一次摘要推理延迟不划算。
数据体积小，sqlite 三段式摘要 + 文件/grep 足够，不引入向量库。

三段式：overview（这次做了什么）/ steps（关键步骤）/ todos（未决事项）。
规则压缩：长正文超 4000 字时保留头 1 段 + 尾 9 段，中间替换为省略标记 + 关键词列表。
"""
from __future__ import annotations

import re

from .text import issue_to_text

MAX_INLINE = 4000
_HEAD_PARAS = 1
_TAIL_PARAS = 9
_STOPWORDS = {"的", "了", "和", "是", "在", "与", "及", "对", "把", "为", "这", "那"}


def compress_body(text: str, max_chars: int = MAX_INLINE) -> str:
    """长正文按段落压缩：头 1 段 + 尾 9 段，中间换成关键词列表。短文本原样返回。"""
    if len(text) <= max_chars:
        return text
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paras) <= _HEAD_PARAS + _TAIL_PARAS:
        return text[:max_chars]
    head = paras[:_HEAD_PARAS]
    tail = paras[-_TAIL_PARAS:]
    middle = paras[_HEAD_PARAS:-_TAIL_PARAS]
    # 关键词：中间段落的高频 2-4 字词（确定性，不依赖分词库）
    freq: dict[str, int] = {}
    for p in middle:
        for token in re.findall(r"[\u4e00-\u9fa5]{2,4}|[A-Za-z]{3,}", p):
            if token not in _STOPWORDS:
                freq[token] = freq.get(token, 0) + 1
    keywords = sorted(freq, key=lambda k: (-freq[k], k))[:12]
    marker = f"\n\n[... 中间省略 {len(middle)} 段 ...]\n\n"
    if keywords:
        marker += "关键词：" + "、".join(keywords) + "\n\n"
    return "\n\n".join(head) + marker + "\n\n".join(tail)


def build_summary(
    issue: dict,
    output: str,
    *,
    error: str = "",
    status: str = "",
    max_chars: int = MAX_INLINE,
) -> dict[str, str]:
    """从工单 + 产出构造三段式摘要（确定性规则，不调模型）。

    G21-3：status 非空表示本轮未交付（too_short / abstention / verification_failed…），
    overview 写「未交付（原因）」而非「已完成」，避免把弃答错记为已完成并在下一轮
    memory_prompt_block 注入后强化模型的弃答倾向。error 优先于 status。
    """
    body = compress_body(issue_to_text(issue), max_chars)
    # overview：标题 + 描述首段（压缩后）+ 结果状态
    first = body.split("\n\n", 1)[0][:200]
    if error:
        result = "失败：" + error[:120]
    elif status:
        result = "未交付（" + status[:80] + "）"
    else:
        result = "已完成"
    overview = f"{issue.get('name', '')} · {result}。要点：{first}"
    # steps：从产出的列表行抽取（限 10 条）
    steps_lines = [
        ln.strip() for ln in output.splitlines()
        if re.match(r"^\s*(?:[-*]|\d+[.、)])\s+", ln.strip())
    ][:10]
    steps = "\n".join(s[:160] for s in steps_lines) or output[:300]
    # G21-3：待确认/待定/TODO 行只留 80 字摘要，不再把整段弃答原样注入下一轮。
    todos_lines = [
        ln.strip()[:80] for ln in output.splitlines()
        if "待确认" in ln or "待定" in ln or "TODO" in ln
    ][:5]
    return {
        "overview": overview[:2000],
        "steps": steps[:2000],
        "todos": "\n".join(todos_lines)[:1000],
    }


def memory_prompt_block(summary: dict | None, window: int = 5) -> str:
    """把摘要渲染成注入 user message 的前置段落；无摘要返回空串。"""
    if not summary:
        return ""
    # DATE-1（GROWTH-21 run 21）：此前 memory 段落里的绝对日期未标注，模型把
    # 历史记录中的 12-01/12-02 当成"工单背景"，搜索词全写旧日期。这里不删日期
    # （历史日期本身有信息价值），而是显式声明它是历史、不代表今天。
    parts = [
        "【本工单此前的处理记录（最近 %d 次，历史记录，仅供背景参考，不要照抄）】" % window,
        "注意：以下记录中出现的日期都是当时处理的历史日期，不是今天的日期；"
        "涉及「今天/最新/当前」的判断与检索，一律以本消息顶部的系统日期为准。",
    ]
    if summary.get("overview"):
        parts.append("概况：" + summary["overview"][:600])
    if summary.get("steps"):
        parts.append("关键步骤：" + summary["steps"][:600])
    if summary.get("todos"):
        parts.append("未决事项：" + summary["todos"][:300])
    return "\n".join(parts) + "\n\n"
