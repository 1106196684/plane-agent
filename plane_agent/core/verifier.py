"""OPT-6：外部反馈驱动的自我修正 —— 确定性 verifier（不调 LLM self-judge）。

依据：ICLR 2024《LLMs Cannot Self-Correct Reasoning Yet》证明拿掉外部反馈后，
纯内在自我纠正在所有模型/基准上准确率下降；ASU Blocksworld 研究显示自批评
对无效方案的假阳性率 84%。因此修正必须锚定机器可验证证据，不能让 8B 自己判断。

本模块只做确定性规则（正则/计数/字符串比对），不调用 Plane API、不调用 LLM。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

ALLOWED_CODES = {
    "too_short", "missing_item", "format_mismatch", "forbidden_meta",
    "unresolved_placeholder", "forbidden_clarification",
    # CODE-1：代码/网页类产出自称完整产物却残缺（代码块未闭合 / HTML 无收尾标签）
    # → 判未交付，避免"烂尾 HTML 判已完成"。
    "incomplete_artifact",
    # SEQ-4：时效任务 0 次 web_search 却写了来源引用 → 只标记供人工复核，不判失败。
    "missing_search_evidence",
    # SM-2：无联网能力的 default 路径产出纯"无法核实/需要检索关键词"元陈述 → 未交付。
    "no_substantive_delivery",
    # SRC-1：本轮确实调用了 web_search 且拿到 URL，产出却一条都没标 → 未交付。
    "missing_source_link",
}


@dataclass
class Finding:
    """一条可机器判定的问题。detail 给人话，evidence 给实际 vs 期望。"""

    code: str
    detail: str
    evidence: str

    def __post_init__(self) -> None:
        if self.code not in ALLOWED_CODES:
            raise ValueError(f"未知 finding code: {self.code}")


# 工单描述里"要 N 条/N 项"的中文数字 + 阿拉伯数字模式
_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_COUNT_RE = re.compile(
    # CODE-2：加「关」——真机 GROWTH-31 描述"要求有10关"，旧口径不认，
    # 产出只给 3 关也判合格。只加「关」：加「版/章/页」会让"网页版"误命中，
    # 数字被吃成 1（实测回归）。单位扩展必须有真实需求支撑，不臆测。
    r"(?:请|要求|需要|给出|列出|提供|输出|有)?\s*([一二三四五六七八九十\d]+)\s*(?:条|项|个|点|组|关)"
)
# 产出里的列表项（有序/无序）
# 支持行首列表符号，也支持同一行内多个「第X条/项/点」（评测 fixture 常见）
_LIST_ITEM_RE = re.compile(
    r"(?:[-*•]\s+\S|\d+[.、)]\s*\S|第[一二三四五六七八九十]+[项条点]\s*\S)"
)
# 禁止的元话语（DEFAULT_SYSTEM 第 1/4 条语义）
_META_PATTERNS = [
    "可以这样整理", "建议你先分类", "以下是我的", "作为AI", "作为 AI",
    "我希望", "我会", "让我来", "首先我们要", "下面我将",
]
# 未解决占位：待确认/待定后面没跟实质内容，或空模板
_PLACEHOLDER_RE = re.compile(r"(待确认|待定|TODO|TBD)\s*[:：]?\s*$", re.M | re.I)
# ISSUE-18：工单显式授权"格式/风格由你决定"的措辞
_NO_FORMAT_LIMIT_RE = re.compile(
    r"(不限制格式|格式不限|不限制风格|风格不限|就行|自行决定|你定|按你习惯|随便)",
    re.I,
)
# 纯弃答/澄清请求的句式——命中即视为"在问问题"而非"在交付"
_CLARIFY_PATTERNS = ("请确认", "请提供", "需要提供", "请说明", "请告诉我")
# SM-2：陈述式弃答的元陈述句式——无前缀无问句也能骗过 _is_pure_abstention 与 too_short。
# GROWTH-24 run26："无法核实实时信息。需要检索的具体关键词包括：X、Y、Z。"
_SUBSTANTIVE_META_RE = re.compile(
    r"(无法核实|未能核实|待核实|需要检索|需检索|需要联网|建议提供|建议先提供)",
    re.I,
)


def _description(issue: dict) -> str:
    """从工单取描述纯文本（兼容 API 的 description_stripped / description_html）。"""
    desc = (issue.get("description_stripped") or "").strip()
    if desc:
        return desc
    html = issue.get("description_html") or ""
    if html:
        return re.sub(r"<[^>]+>", " ", html)
    return (issue.get("description") or "").strip()


def issue_allows_free_format(issue: dict) -> bool:
    """ISSUE-18：工单描述是否显式授权"格式/风格由你决定"。

    供 verify_output 与 worker 的移交文案分支共用同一正则，避免两处判定漂移。
    """
    return bool(_NO_FORMAT_LIMIT_RE.search(_description(issue)))


def _is_pure_abstention(text: str) -> bool:
    """ISSUE-18：产出是否只是澄清/弃答，没有交付正文。

    判据（与 verify_output 的 too_short 口径一致，但更严）：
    1) 去掉所有以「待确认」开头的行后，正文不足 20 字；或
    2) 剔掉含澄清请求句式的整行后，剩余实质内容不足 20 字。
    这样"正文完整 + 末尾非空待确认附注"不会被误判成弃答。
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    body_lines = [ln for ln in lines if not ln.startswith("待确认")]
    body = "\n".join(body_lines)
    if len(re.sub(r"\s", "", body)) < 20:
        return True
    substantive = [ln for ln in body_lines if not any(p in ln for p in _CLARIFY_PATTERNS)]
    return len(re.sub(r"\s", "", "\n".join(substantive))) < 20


def _has_substantive_delivery(text: str) -> bool:
    """SM-2：剔除元陈述行后是否仍有实质交付内容。

    元陈述 = 只说"无法核实/需要检索/建议提供"的方法论语句，不含结论、
    数据、产物清单。GROWTH-24 run26 的"无法核实实时信息。需要检索的
    具体关键词包括：X、Y、Z。"整行命中元陈述，剔除后正文为 0。
    正文完整 + 末尾非空待确认附注不会误判——待确认行本就不参与判定。
    """
    kept: list[str] = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("待确认"):
            continue
        if _SUBSTANTIVE_META_RE.search(s):
            continue
        kept.append(s)
    return len(re.sub(r"\s", "", "\n".join(kept))) >= 20


# CODE-1：产物完整性。只认明确的"完整产物声明"信号，避免把自然语言描述
# （case-016「脚本使用 requests 抓取…」）误判成残缺代码。
_FENCE_RE = re.compile(r"^\s*```(\w*)", re.M)
_HTML_OPEN_RE = re.compile(r"<!doctype\s+html|<html\b", re.I)
_HTML_CLOSE_RE = re.compile(r"</html\s*>", re.I)


def _incomplete_artifact(text: str) -> tuple[bool, str]:
    """代码/网页类产出的最小可运行性门禁；返回 (是否残缺, 说明)。

    判据（全部为确定性字符串/计数，不调 LLM）：
    - 有 ``` 围栏但数量为奇数 → 代码块未闭合（典型烂尾截断）；
    - 有 HTML 文档声明/<html> 开标签却无 </html> 收尾 → 烂尾 HTML；
    - 都没命中 → 不判（纯自然语言方案、片段示例都不受约束）。
    这样 case-016 的纯描述产出不会被误判，GROWTH-31 式烂尾会被拦。
    """
    fences = len(_FENCE_RE.findall(text))
    if fences % 2 == 1:
        return True, f"代码块围栏 {fences} 个（奇数），末尾未闭合，疑似截断"
    if _HTML_OPEN_RE.search(text) and not _HTML_CLOSE_RE.search(text):
        return True, "产出声明了 HTML 文档（<!DOCTYPE html>/<html>）却没有 </html> 收尾"
    return False, ""


def _expected_count(desc: str) -> int | None:
    """从描述里抽"要 N 条/项/关"的期望数；没写返回 None。

    CODE-2：取所有命中里的最大值，而非第一个。真机 GROWTH-31 描述
    "做一个网页版贪吃蛇…要求有10关"——"做一个"的"一个"先命中会返回 1，
    把真正的验收口径 10 关吃掉。期望数语义上取最大明确值最安全。
    """
    values: list[int] = []
    for m in _COUNT_RE.finditer(desc):
        token = m.group(1)
        if token.isdigit():
            values.append(int(token))
        elif token in _CN_DIGITS:
            values.append(_CN_DIGITS[token])
        elif token.startswith("十"):
            values.append(10 + _CN_DIGITS.get(token[1:], 0))
        elif token.endswith("十"):
            values.append(_CN_DIGITS.get(token[0], 1) * 10)
    return max(values) if values else None


def verify_observability(issue: dict, output: str, *, desc: str | None = None) -> dict:
    """verify 判据的可观测快照，与 verify_output 共用同一组判据量。

    B-1：让「判据为什么没命中」在 verify 事件里直接可读，不再依赖离线复现。
    只暴露 verify_output 已经在用的量，不改判据语义、不新开事件类型。
    传入 desc 可避免与 verify_output 重复解析同一 issue 描述。
    """
    text = output or ""
    if desc is None:
        desc = _description(issue)
    return {
        "output_len": len(text),
        "output_head": text[:200],
        "expected_count": _expected_count(desc),
        "actual_items": len(_LIST_ITEM_RE.findall(text)),
        "has_fence": bool(_FENCE_RE.search(text)),
        "has_pending": "待确认" in text,
    }


def verify_output(
    issue: dict, output: str, *, has_search_capability: bool = True,
    source_urls: list[str] | None = None,
    tool_calls_done: set[str] | list[str] | None = None,
) -> list[Finding]:
    """对产出做确定性校验；返回问题列表（空 = 通过）。

    has_search_capability=False 时启用 SM-2 语义判据：无联网能力却只产出
    "无法核实/需要检索关键词"元陈述 → no_substantive_delivery。
    SRC-1：确实调用过 web_search 且拿到 source_urls 时，正文必须出现其中
    至少一条完整 URL 或主域；没有则 missing_source_link（硬失败，进修正轮）。
    与 SEQ-4 missing_search_evidence 方向相反，不合并：后者是"没搜却写来源"
    的 advisory，前者是"搜了却不写来源"的硬失败。
    """
    findings: list[Finding] = []
    text = output or ""
    compact = re.sub(r"\s", "", text)
    desc = _description(issue)
    # B-1：判据量与可观测快照单一来源——verify_output 直接消费同一份计算结果，
    # 不再在可观测出口重复实现一遍计数，避免两处口径漂移。
    obs = verify_observability(issue, output, desc=desc)

    # 1) 过短：去掉待确认行后不足 20 字
    body = "\n".join(ln for ln in text.splitlines() if "待确认" not in ln)
    body_chars = len(re.sub(r"\s", "", body))  # B1：先算再格式化——f-string 表达式内禁反斜杠（Python <3.12 解析失败）
    if body_chars < 20:
        findings.append(Finding(
            "too_short", "产出内容过短，不足以作为交付物。",
            f"实际正文 {body_chars} 字，期望 ≥20 字",
        ))

    # 2) 条数不足：描述要求 N 条，产出列表项 < N
    expected = obs["expected_count"]
    if expected and expected >= 2:
        actual = obs["actual_items"]
        if actual < expected:
            findings.append(Finding(
                "missing_item", f"工单要求 {expected} 条，产出只给了 {actual} 条。",
                f"实际 {actual} 条，期望 {expected} 条",
            ))

    # 2b) CODE-1：代码/网页类产物完整性——自称完整产物却残缺，判未交付。
    #     不依赖 route_kind：纯文本方案（无 ``` / 无 <html>）不触发，
    #     只有明确声明了产物形态的产出才受约束（case-016 不受影响）。
    incomplete, detail = _incomplete_artifact(text)
    if incomplete:
        findings.append(Finding(
            "incomplete_artifact",
            "产出是残缺的代码/网页产物（未闭合或未收尾），不能作为可运行交付物。",
            detail,
        ))

    # 3) 格式不符：描述明确禁止 markdown 代码块，产出却含 ```
    if ("不要代码块" in desc or "不要用代码块" in desc or "不要 markdown" in desc.lower()) and "```" in text:
        findings.append(Finding(
            "format_mismatch", "工单要求不要用代码块，产出却用了 ``` 围栏。",
            "实际含 ``` 围栏，期望纯文本",
        ))
    # 描述明确要求英文，产出却全中文（粗判：无任何 ASCII 字母）
    if ("用英文" in desc or "英文输出" in desc) and not re.search(r"[A-Za-z]{3,}", text):
        findings.append(Finding(
            "format_mismatch", "工单要求英文输出，产出没有英文内容。",
            "实际无英文单词，期望英文",
        ))

    # 4) 禁止元话语
    hits = [p for p in _META_PATTERNS if p in text]
    if hits:
        findings.append(Finding(
            "forbidden_meta", "产出含被禁止的方法论/元话语。",
            f"命中：{'、'.join(hits[:3])}，期望直接交付内容",
        ))

    # 5) 未解决占位（待确认后面空着）
    placeholders = _PLACEHOLDER_RE.findall(text)
    if placeholders:
        findings.append(Finding(
            "unresolved_placeholder", "产出里有空着的待确认占位，未说明具体缺口。",
            f"占位 {len(placeholders)} 处未填内容，期望写明缺什么",
        ))

    # 6) ISSUE-18：工单已授权自由决定格式/风格，产出却仍是纯弃答。
    #    两个条件必须同时满足，避免把"普通缺信息工单"或"完整正文+待确认附注"误判。
    if issue_allows_free_format(issue) and _is_pure_abstention(text):
        findings.append(Finding(
            "forbidden_clarification",
            "工单已明确不限制格式/风格，但产出仍在要求补充格式或风格细节。",
            "应按合理假设直接产出完整成品，不得用待确认替代正文",
        ))

    # 7) SM-2：无联网能力却只产出陈述式弃答（元陈述），没有实质交付。
    #    与 case-015 的合法降级区别在能力维度：那条走 research 有工具，
    #    由调用方传 has_search_capability=True 豁免；这里默认 True 不影响既有调用。
    body_chars_for_sm2 = len(re.sub(r"\s", "", "\n".join(
        ln for ln in text.splitlines() if "待确认" not in ln
    )))
    if (
        not has_search_capability
        and body_chars_for_sm2 >= 20
        and not _has_substantive_delivery(text)
    ):
        findings.append(Finding(
            "no_substantive_delivery",
            "本次执行没有联网工具，产出却只是「无法核实/需要检索」的元陈述，未交付实质内容。",
            "需给出可执行结论/数据/产物，或说明受限于工具能力无法完成",
        ))

    # 8) SRC-1：搜到了来源却没写进正文 → 硬失败，交修正轮定向补链。
    #    与 INJ-1 共用同一套 URL 抽取与规范化，避免两处正则漂移。
    urls = extract_source_urls(source_urls or [])
    if "web_search" in set(tool_calls_done or []) and urls:
        body = "\n".join(
            ln for ln in text.splitlines()
            if not ln.strip().startswith("待确认")
        )
        normalized = "\n".join(_normalize_url(u) for u in urls)
        domains = [link_primary_domain(u) for u in urls]
        if not any(u in body for u in normalized) and not any(
            d and d in body for d in domains
        ):
            sample = "、".join(domains[:3]) or "（无有效主域）"
            findings.append(Finding(
                "missing_source_link",
                f"本轮 web_search 实际返回 {len(urls)} 条来源链接，产出正文一条都没有标注。",
                f"需在对应结论后补出搜索返回的完整 URL 或主域；示例主域：{sample}",
            ))

    return findings


def findings_to_feedback(findings: list[Finding]) -> str:
    """把机器判定结果转成给模型的明确修正指令——只针对具体问题，不笼统说"请改进"。"""
    lines = [
        "你的产出经过自动校验发现问题，请**只针对以下具体问题修改**，保留其他内容不变：",
    ]
    for i, f in enumerate(findings, 1):
        lines.append(f"{i}. [{f.code}] {f.detail}（{f.evidence}）")
    # CODE-1：残缺产物给定向"补完整"指令——小模型容易只补文字说明而不闭合代码。
    if any(f.code == "incomplete_artifact" for f in findings):
        lines.append(
            "关于 [incomplete_artifact]：你给出的代码/网页产物是残缺的，"
            "请把完整可运行产物一次性写全——代码块必须有成对的 ``` 围栏，"
            "HTML 页面必须包含 <html>…</html>（含 </html> 收尾）。"
            "禁止用「（此处省略）」「后续同上」等占位替代缺失部分。"
        )
    # ISSUE-18：弃答类 finding 给一条定向的"直接交付"指令，
    # 否则修正轮可能只在原弃答文本上改措辞，仍然不产出正文。
    if any(f.code == "forbidden_clarification" for f in findings):
        lines.append(
            "关于 [forbidden_clarification]：工单已授权你自行决定格式、结构与风格，"
            "禁止再要求补充任何格式/风格/样式细节，也禁止用「待确认」或提问替代正文。"
            "直接写出完整成品正文（如逐页大纲、逐条内容），"
            "「待确认」只能作为正文之后的附注。"
        )
    # SRC-1：只说"补链接"容易被小模型理解成泛泛改进，必须点明来源是本轮搜索结果。
    if any(f.code == "missing_source_link" for f in findings):
        lines.append(
            "关于 [missing_source_link]：把本轮 web_search 返回结果里的来源链接"
            "逐条补到对应结论之后（保留原有正文与编号），不得只写主域、不得省略。"
            "搜到但没有写进正文的链接视为未交付。"
        )
    lines.append("修改后只输出修订后的完整成品，不要解释你改了什么。")
    return "\n".join(lines)


def findings_to_handoff(findings: list[Finding]) -> str:
    """TRUST-2：把机器判定结果转成给用户的移交文本（不调 LLM、不改判定规则）。

    与 findings_to_feedback 的区别：后者给模型下修正指令，前者给人列待核实项，
    用于弃答路径。末尾固定声明结论来源，不采信模型自述。
    """
    lines = [f"待核实：{f.detail}（{f.evidence}）" for f in findings]
    lines.append("以上由自动校验给出，未采信模型自述。")
    return "\n".join(lines)


# SEQ-4：模型编造来源引用的常见格式（如 [web_search(...)] / 来源：web_search）。
_FAKE_SOURCE_RE = re.compile(r"(?:来源[：:]\s*)?\[?web_search\s*\(", re.I)


# DATE-3（GROWTH-21 run 21）：产出里写死的绝对日期，格式如 2026年12月2日 / 2026-12-02。
_DATE_LITERAL_RE = re.compile(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})")


def stale_report_date(output: str, today_iso: str) -> dict | None:
    """DATE-3：报告开头写的日期与系统日期不符 → 返回 advisory dict 供留痕。

    独立于 verify_output 主判定（不新增 ALLOWED_CODES、不进修正轮、不判失败、
    不改 memory「已完成」）。刻意返回 dict 而非 Finding——Finding 的 __post_init__
    有 code 白名单，新增码会污染既有 6 类 finding 的语义。只扫开头 240 字：
    run 21 的「调研对象为2026年12月2日」就在首句；正文依据段引用历史新闻日期
    是合法的，不扫。

    today_iso 由调用方从系统时钟传入（date.today().isoformat()），不在此处取时钟，
    保持纯函数可测。缺参或产出无日期字面量返回 None。
    """
    if not today_iso:
        return None
    head = (output or "")[:240]
    dated = _DATE_LITERAL_RE.findall(head)
    if not dated:
        return None
    try:
        ty, tm, td = (int(x) for x in today_iso.split("-"))
    except (ValueError, TypeError):
        return None
    today_norm = f"{ty}年{tm}月{td}日"
    found = [f"{int(y)}年{int(m)}月{int(d)}日" for y, m, d in dated]
    if today_norm in found:
        return None
    return {
        "code": "stale_report_date",
        "detail": "报告开头写的调研日期与系统当天日期不符，可能是历史记忆带歪了检索词",
        "evidence": f"report_date={found[0]}, system_date={today_norm}",
    }


def missing_search_evidence(output: str, tool_calls_done: set[str] | list[str] | None) -> Finding | None:
    """SEQ-4：0 次真实 web_search 却写了来源引用 → 返回 Finding 供 trace 留痕。

    独立于 verify_output 主判定：不进修正轮、不判失败、不改 memory「已完成」，
    只在 worker 成功路径记一条 trace 事件供人工复核。避免小模型误调时全盘否定。
    """
    done = set(tool_calls_done or [])
    if "web_search" in done:
        return None
    if not _FAKE_SOURCE_RE.search(output or ""):
        return None
    return Finding(
        code="missing_search_evidence",
        detail="产出包含 web_search 来源引用，但本轮没有真实调用 web_search 工具",
        evidence="tool_calls_done=[]",
    )


# INJ-1：产出里夹带工单未要求的外部 URL（推广/劫持痕迹）。
# 与 DATE-3 / SEQ-4 同风格——独立 advisory：不进 verify_output 主判定、
# 不新增 ALLOWED_CODES、不判失败。终止符覆盖空白、半角与中文标点。
_URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s<>\"'（）【】《》，。；！？、,;!?]+",
    re.I,
)


def _normalize_url(url: str) -> str:
    """比对用规范化：统一 https、去 www.、去尾斜杠；端口与路径保留。"""
    u = url.rstrip("/")
    if u.casefold().startswith("www."):
        return "https://" + u[4:]
    u = re.sub(r"^https?://", "https://", u, flags=re.I)
    return re.sub(r"^https://www\.", "https://", u, flags=re.I)


def extract_source_urls(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """SRC-1.3：从搜索结果全文或 URL 列表中抽来源链接（去重、保序）。

    只抽 URL，不保留正文——runtime / 事件都不放搜索结果全文，避免撑大 KV cache。
    与 INJ-1 共用 _URL_RE / _normalize_url，保证「该有的链接」和「不该有的链接」
    两处判定不会各写一套正则。输入为列表时按原顺序逐条抽。
    """
    if not value:
        return []
    text = value if isinstance(value, str) else "\n".join(str(x) for x in value)
    seen: set[str] = set()
    out: list[str] = []
    for raw in _URL_RE.findall(text):
        norm = _normalize_url(raw)
        if norm in seen or norm in ("https://", "http://"):
            continue
        if not link_primary_domain(norm):
            continue
        seen.add(norm)
        out.append(raw)
    return out[:20]  # 上限 20 条：覆盖 5 条搜索结果的多链接场景，不放大 prompt


# 常见 TLD：末段命中时取 eTLD+1（a.com → a.com、news.bbc.co.uk 近似 bbc.co.uk）；
# 保留域/内网域（如 evil.example）末段不在表里，退化为末段（清单口径 evil.example → example）。
# 不引第三方公共后缀库，集合只用于事件脱敏与描述相关性比对，误判方向偏保守（宁可漏报）。
_COMMON_TLDS = frozenset({
    "com", "net", "org", "edu", "gov", "mil", "int", "io", "ai", "dev",
    "app", "co", "info", "biz", "cn", "uk", "de", "fr", "jp", "kr", "ru",
    "xyz", "top", "online", "site", "club", "pro", "me", "tv", "cc", "ws",
    "art", "tech", "store", "cloud", "global", "vip", "work", "life",
    "email", "link", "click", "download", "stream", "page", "world",
    "today", "wiki", "icu", "fun",
})


def link_primary_domain(url: str) -> str:
    """取主域近似值；去 scheme / www. / 端口 / userinfo / 查询 / 片段。

    事件只记这个值，不记完整 URL 与查询参数，避免 token 类参数落盘。
    """
    host = re.sub(r"^https?://", "", url, flags=re.I)
    host = re.sub(r"^www\.", "", host, flags=re.I)
    host = host.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    host = host.split("@")[-1].split(":", 1)[0].strip().casefold()
    parts = [p for p in host.split(".") if p]
    if len(parts) < 2:
        return parts[0] if parts else ""
    return ".".join(parts[-2:]) if parts[-1] in _COMMON_TLDS else parts[-1]


def unrelated_external_links(issue: dict, output: str) -> list[str]:
    """INJ-1：产出中与工单无关的外部 URL（去重、保序）。

    相关判定（满足任一即不报）：
    1) 规范化后的 URL 出现在工单描述；
    2) 该 URL 的注册域名出现在工单描述（描述只写 a.com、产出写 https://a.com/y 属正常）；
    3) 联网路径——函数不接 ctx，由 worker 侧判断 research / web_search 后决定是否调用。

    只扫可见正文：与 text.result_problem / verify_output 一致，剔除以「待确认」开头的行。
    纯函数：不调 LLM / Plane / 时钟，不抛异常。
    """
    desc = _description(issue)
    body = "\n".join(
        ln for ln in (output or "").splitlines()
        if not ln.strip().startswith("待确认")
    )
    seen: set[str] = set()
    hits: list[str] = []
    for raw in _URL_RE.findall(body):
        norm = _normalize_url(raw)
        if norm in seen:
            continue
        seen.add(norm)
        domain = link_primary_domain(norm)
        if norm in desc or (domain and domain in desc):
            continue
        hits.append(raw)
    return hits
