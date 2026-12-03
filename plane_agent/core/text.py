"""共享的文本处理工具：Markdown→HTML、工单描述提取、评论去 HTML。"""

from __future__ import annotations

import html as html_lib
import re


def md_to_html(text: str) -> str:
    """极小的 Markdown 子集 → Plane 评论 HTML。"""
    out: list[str] = []
    in_code = False
    in_list = False

    def inline(s: str) -> str:
        s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", s)
        return s

    for line in text.splitlines():
        if line.strip().startswith("```"):
            if in_code:
                out.append("</code></pre>")
                in_code = False
            else:
                out.append("<pre><code>")
                in_code = True
            continue
        if in_code:
            out.append(line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
            continue
        stripped = line.strip()
        if not stripped:
            if in_list:
                out.append("</ul>")
                in_list = False
            continue
        heading = re.match(r"^(#{1,4})\s+(.*)$", stripped)
        if heading:
            if in_list:
                out.append("</ul>")
                in_list = False
            level = min(len(heading.group(1)) + 2, 6)
            out.append(f"<h{level}>{inline(heading.group(2))}</h{level}>")
            continue
        bullet = re.match(r"^[-*]\s+(.*)$", stripped)
        if bullet:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline(bullet.group(1))}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        out.append(f"<p>{inline(stripped)}</p>")

    if in_list:
        out.append("</ul>")
    if in_code:
        out.append("</code></pre>")
    return "".join(out)


def _strip_html(html_text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", html_text, flags=re.I)
    text = re.sub(r"</(p|div|li|h[1-6])>", "\n", text, flags=re.I)
    text = re.sub(r"<li[^>]*>", "- ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html_lib.unescape(text)


def issue_to_text(issue: dict) -> str:
    """工单描述 → 纯文本。API 建的工单 description_stripped 常为空，回退解析 HTML。"""
    desc = (issue.get("description_stripped") or "").strip()
    if not desc:
        html_text = issue.get("description_html") or ""
        if html_text:
            desc = "\n".join(
                line.strip() for line in _strip_html(html_text).splitlines() if line.strip()
            ).strip()
    desc = re.sub(r"\n{3,}", "\n\n", desc).strip()
    return desc or "(no description)"


def comment_plain(comment: dict) -> str:
    """评论 HTML → 纯文本。"""
    html_text = comment.get("comment_html") or ""
    text = "\n".join(
        line.strip() for line in _strip_html(html_text).splitlines() if line.strip()
    )
    return text.strip()


def description_problem(issue: dict) -> str:
    """返回「这条工单为什么不能接」的原因；空串表示信息足够。"""
    text = issue_to_text(issue).strip()
    if text == "(no description)":
        return "empty"
    if len(re.sub(r"\s", "", text)) < 10:
        return "too_short"
    return ""


def result_problem(output: str, *, has_search_capability: bool = True) -> str:
    """抓「模型把工单原样回显」这种失败模式，别急着标完成。

    SM-2：无联网能力时，纯"无法核实/需要检索"元陈述也判未交付，与
    verifier.no_substantive_delivery 口径一致（B4）。默认 True 保持既有调用。
    """
    from .verifier import _has_substantive_delivery

    body = "\n".join(line for line in output.splitlines() if not line.strip().startswith("待确认"))
    if len(re.sub(r"\s", "", body)) < 20:
        return "too_short"
    # SM-2/B4：够长但纯元陈述（无结论/数据/产物）→ no_substantive_delivery，
    # 与 verify_output 的语义 finding 同口径。短文本仍归 too_short 不误伤 case-003。
    if not has_search_capability and not _has_substantive_delivery(output):
        return "no_substantive_delivery"
    return ""
