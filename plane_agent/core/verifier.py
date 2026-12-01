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
    "too_short", "missing_item", "format_mismatch", "forbidden_meta", "unresolved_placeholder"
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
    r"(?:请|要求|需要|给出|列出|提供|输出)?\s*([一二三四五六七八九十\d]+)\s*(?:条|项|个|点|组)"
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


def _description(issue: dict) -> str:
    """从工单取描述纯文本（兼容 API 的 description_stripped / description_html）。"""
    desc = (issue.get("description_stripped") or "").strip()
    if desc:
        return desc
    html = issue.get("description_html") or ""
    if html:
        return re.sub(r"<[^>]+>", " ", html)
    return (issue.get("description") or "").strip()


def _expected_count(desc: str) -> int | None:
    """从描述里抽"要 N 条"的期望条数；没写返回 None。"""
    for m in _COUNT_RE.finditer(desc):
        token = m.group(1)
        if token.isdigit():
            return int(token)
        if token in _CN_DIGITS:
            return _CN_DIGITS[token]
        if token.startswith("十"):
            return 10 + _CN_DIGITS.get(token[1:], 0)
        if token.endswith("十"):
            return _CN_DIGITS.get(token[0], 1) * 10
    return None


def verify_output(issue: dict, output: str) -> list[Finding]:
    """对产出做确定性校验；返回问题列表（空 = 通过）。"""
    findings: list[Finding] = []
    text = output or ""
    compact = re.sub(r"\s", "", text)
    desc = _description(issue)

    # 1) 过短：去掉待确认行后不足 20 字
    body = "\n".join(ln for ln in text.splitlines() if "待确认" not in ln)
    if len(re.sub(r"\s", "", body)) < 20:
        findings.append(Finding(
            "too_short", "产出内容过短，不足以作为交付物。",
            f"实际正文 {len(re.sub(r'\\s', '', body))} 字，期望 ≥20 字",
        ))

    # 2) 条数不足：描述要求 N 条，产出列表项 < N
    expected = _expected_count(desc)
    if expected and expected >= 2:
        actual = len(_LIST_ITEM_RE.findall(text))
        if actual < expected:
            findings.append(Finding(
                "missing_item", f"工单要求 {expected} 条，产出只给了 {actual} 条。",
                f"实际 {actual} 条，期望 {expected} 条",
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

    return findings


def findings_to_feedback(findings: list[Finding]) -> str:
    """把机器判定结果转成给模型的明确修正指令——只针对具体问题，不笼统说"请改进"。"""
    lines = [
        "你的产出经过自动校验发现问题，请**只针对以下具体问题修改**，保留其他内容不变：",
    ]
    for i, f in enumerate(findings, 1):
        lines.append(f"{i}. [{f.code}] {f.detail}（{f.evidence}）")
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
