"""L2 首发切片：DoD（验收标准）生成器 + 证据核验器（规则优先，模型其次）。

产品定位见 PRD §0/§2/§3/§4：plane-agent 是"承诺的管理者"，只做承诺的定义、
追踪与核验，不写正文制品。本模块只产出两类东西：

1. **DoD**：每条写明"什么证据能证明通过"，由确定性规则判定是否可观察；
2. **核验结论**：按 DoD 逐条对证据，缺哪条退哪条，结论精确指向条目编号。

设计边界（与 PRD §4 一一对应）：
- 规则优先：`is_observable` / `assess_gaps` / `verify_items` 全是纯函数，不调 Plane、
  不调 LLM、不取时钟；模型只经 `generate()` 产出候选文本，随后由规则过滤。
- 证据门槛：没有命中"可观察材料"（链接/文件/命令输出/日志/截图/清单…）的条目
  一律不输出；核验默认 fail-closed（找不到材料即缺证据），不靠模型自评。
- 人签最后一笔：本模块永远不返回 Done / 状态写入；调用方只把结论发评论并在
  退回时复用既有 retry 目标，通过时保持 Human Review 等人签字。
- 人改优先：DoD 存在工单评论里（Plane 原生可编辑面），每轮都重新读取解析；
  人工改过的版本不再跑生成过滤，核验按新版本执行，无须重启进程。

数据落点：DoD 评论是唯一可编辑事实源；本地 sqlite 只存快照/幂等水位
（`state.py` 的 `dod` 表），进程重启后可从评论恢复，不依赖内存缓存。
"""
from __future__ import annotations

import hashlib
import html as html_lib
import logging
import re
from dataclasses import dataclass

from ..models import providers
from ..models.gateway_common import local_provider
from . import guard as input_guard
from .text import comment_plain, issue_to_text

log = logging.getLogger("plane-agent")

# 评论标记：DoD 正文与核验结论各用独立标记，核验时据此把"我方判断"排除出证据池，
# 避免把 DoD/结论里的"证据："字样当成执行方提交的材料（自证循环）。
DOD_MARKER = "<!--plane-agent-dod:v1-->"
VERDICT_MARKER = "<!--plane-agent-dod-verdict:v1-->"

# 模型只生成候选文本；字段固定，禁止围栏（本地小模型遇围栏结构化成功率下降）。
DOD_SYSTEM = (
    "你是项目经理助理，只为工单写验收标准（DoD），不执行任务、不写正文。\n"
    "只输出一个 JSON 对象，不要任何解释文字、不要 markdown 代码块。\n"
    '格式固定：{"items":[{"text":"验收项原文","evidence":"什么材料能证明通过",'
    '"kind":"deliverable|boundary|validation"}],"missing_info":["具体缺口"]}\n'
    "规则：\n"
    "1. items 给 3 到 8 条；每条 text 必须能直接判断真假，evidence 必须写明"
    "链接、文件、命令输出、日志、截图、清单等可检查材料。\n"
    "2. 至少 1 条 kind=boundary，写清这次不做什么（非目标）。\n"
    "3. 禁止「体验良好」「功能完善」「稳定可靠」这类没有材料就说不清的表述。\n"
    "4. 描述信息不足时 items 给空数组，missing_info 列至少 2 项具体缺口"
    "（如「缺少目标用户」），不要写「信息不足」。\n"
    "5. 严格 JSON，双引号，能被 json.loads 直接解析。"
)

# 无法用材料证明的空洞表述。命中即判为不可观察（否定语境如"不出现"除外）。
VAGUE_TERMS = (
    "体验良好", "功能完善", "使用顺畅", "界面美观", "用户体验好", "用户满意",
    "稳定可靠", "运行稳定", "系统稳定", "性能好", "高性能", "可用性好",
    "基本可用", "差不多", "感觉", "友好", "优雅", "健壮", "完善",
    "良好", "优秀", "顺畅", "美观", "合理",
)

# "可观察材料"白名单：必须能被一个链接/文件/一段输出证明。
ARTIFACT_RE = re.compile(
    r"https?://"
    r"|\b[\w./\\-]+\.(?:md|txt|json|csv|pdf|png|jpe?g|zip|log|ya?ml|py|js|html?)\b"
    r"|链接|附件|文件|截图|录屏|命令输出|运行输出|标准输出|日志|测试报告|覆盖率"
    r"|PR|MR|commit|提交记录|接口响应|返回码|状态码|数据库记录|表格|清单|目录"
    r"|diff|变更清单|对照表|检查表|校验脚本",
    re.I,
)

_NEGATION_BEFORE = ("不", "无", "非", "禁止", "避免", "未", "不含", "不出现", "不包含")

_ITEM_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(\d+)\s*[.、)]\s*"
    r"(?:\[(边界|非目标|校验)\]\s*)?"
    r"(.+?)\s*(?:[—–-]+\s*)?(?:证据|证明)[:：]\s*(.+?)\s*$"
)
_ITEM_NO_EVIDENCE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(\d+)\s*[.、)]\s*"
    r"(?:\[(边界|非目标|校验)\]\s*)?(.+?)\s*$"
)
_INDEX_REF_TMPL = r"(?:DoD|验收|第)\s*#?\s*{i}(?!\d)\s*(?:条|项)?|#\s*{i}(?!\d)"

# 关键词重合时忽略的通用词：否则每个证据都因"文件/链接/证据"命中而误判满足。
_STOP_TOKENS = {
    "证据", "证明", "文件", "链接", "附件", "截图", "输出", "命令", "测试",
    "报告", "交付", "包含", "至少", "提供", "内容", "要求", "工单", "可以",
    "需要", "一条", "每条", "验收", "标准", "通过", "完成", "能够", "证明",
}


@dataclass(frozen=True)
class DodItem:
    """一条验收标准：做什么（text）+ 用什么材料证明（evidence）+ 类型。"""

    text: str
    evidence: str
    kind: str = "deliverable"

    def to_dict(self) -> dict:
        return {"text": self.text, "evidence": self.evidence, "kind": self.kind}

    @classmethod
    def from_dict(cls, raw: dict) -> "DodItem":
        kind = str(raw.get("kind") or "deliverable").strip().casefold()
        if kind not in {"deliverable", "boundary", "validation", "other"}:
            kind = "other"
        return cls(
            text=str(raw.get("text") or "").strip(),
            evidence=str(raw.get("evidence") or "").strip(),
            kind=kind,
        )


def _vague_hit(text: str) -> str:
    """返回命中的空洞词；否定语境（"不出现功能完善"）不算命中。"""
    low = text.casefold()
    for term in VAGUE_TERMS:
        start = 0
        while True:
            idx = low.find(term, start)
            if idx < 0:
                break
            prefix = low[max(0, idx - 6):idx]
            if not any(neg in prefix for neg in _NEGATION_BEFORE):
                return term
            start = idx + len(term)
    return ""


def is_observable(item: DodItem) -> bool:
    """确定性判定：这条 DoD 是否能被"一个链接/文件/一段输出"证明。

    - text 不能是空洞质量词（"功能完善"）；
    - evidence 必须命中可观察材料白名单；
    - 两者都不能空。区分大小写不敏感。
    """
    text = (item.text or "").strip()
    evidence = (item.evidence or "").strip()
    if len(text) < 4 or len(evidence) < 3:
        return False
    if _vague_hit(text):
        return False
    return bool(ARTIFACT_RE.search(evidence))


def filter_candidates(
    candidates: list[DodItem], *, max_items: int = 8
) -> tuple[list[DodItem], list[DodItem]]:
    """代码级过滤：不可观察的候选一律不得输出。

    返回 (输出条目, 被丢弃条目)。被丢弃的条目只用于日志/观测，不写进 DoD。
    本函数只做过滤/去重/截断，不凭空补条目——条数不足与缺边界由 `generate`
    用规则候选补齐（仍须再过一遍本函数）。
    """
    kept: list[DodItem] = []
    dropped: list[DodItem] = []
    seen: set[str] = set()
    for item in candidates:
        norm = re.sub(r"\s+", "", item.text).casefold()
        if not is_observable(item):
            dropped.append(item)
            continue
        if norm in seen:
            continue
        seen.add(norm)
        kept.append(item)
    if len(kept) > max_items:
        # 截断时优先保留边界条目（PRD 要求至少 1 条非目标），其余按原顺序。
        boundary = [it for it in kept if it.kind == "boundary"]
        rest = [it for it in kept if it.kind != "boundary"]
        kept = (boundary + rest)[:max_items]
    return kept, dropped


def assess_gaps(issue: dict) -> list[str]:
    """信息充分性判定：返回**具体**缺口列表（不是"信息不足"）。

    只做规则判断，问的是"开工前最小信息集"：目标用户/场景、交付物形态、
    验收口径、范围边界、可参考素材。缺口 ≥2 即不生成 DoD，转 Clarifying。
    """
    title = str(issue.get("name") or "")
    body = issue_to_text(issue)
    full = f"{title}\n{body}"
    compact_len = len(re.sub(r"\s", "", body))

    gaps: list[str] = []
    if compact_len < 30:
        gaps.append("缺少可开工的最小信息量（描述过短，只有一句话，无法提炼验收口径）")

    if not re.search(
        r"面向|目标用户|目标读者|受众|使用者|给.{0,8}(用|看|使用)|"
        r"客户是|用于.{0,12}场景|产品经理|销售|开发者|运营|团队负责人",
        full,
    ):
        gaps.append("缺少目标用户/使用场景（这份东西给谁用、在什么场景下用）")

    if not re.search(
        r"报告|文档|清单|表格|方案|代码|脚本|接口|页面|文件|数据|文案|"
        r"流程|设计|调研|对比|总结|说明|图表|附件|命令输出|测试用例",
        full,
    ):
        gaps.append("缺少交付物形态（要文件、链接、截图还是命令输出）")

    if not re.search(
        r"验收|完成标准|至少|不少于|不超过|包括|包含|覆盖|字段|条数|"
        r"格式要求|通过标准|可复现|测试通过|来源链接|可访问",
        full,
    ):
        gaps.append("缺少验收口径（至少做到什么程度算通过，如数量、格式、字段或阈值）")

    if not re.search(r"不包含|不包括|不做|非目标|范围外|仅限|只做|边界|排除|不涉及|不新增", full):
        gaps.append("缺少范围边界（明确不做什么，避免范围无限扩大）")

    if not re.search(r"参考|素材|示例|样例|附件|现有|来源|链接|https?://", full):
        gaps.append("缺少可参考的素材或示例（现有文档、链接、样例数据）")

    return gaps


def _deliverable_candidates(issue: dict) -> list[DodItem]:
    """规则侧的保底候选：按工单关键词生成可观察条目，供模型候选不足时补齐。

    这不是"模板化交付物"，只覆盖三件确定性的事：产物形态、机器可校验、
    明确非目标。模型候选可用时优先保留，规则候选只补缺口。
    """
    text = f"{issue.get('name') or ''}\n{issue_to_text(issue)}"
    items: list[DodItem] = []

    metrics = re.findall(
        r"(?<![A-Za-z0-9])\d+\s*(?:条|项|个|页|字|%|秒|毫秒|ms|次|维度|竞品)", text
    )
    metric_note = f"，数量/维度满足：{'、'.join(dict.fromkeys(metrics))}" if metrics else ""

    if re.search(r"调研|对比|竞品|分析|报告", text):
        items.append(DodItem(
            text=f"交付调研/对比报告，结论与依据逐条对应工单要求{metric_note}",
            evidence="报告文件链接或 Markdown 附件，打开后能逐条核对结论与依据",
        ))
    elif re.search(r"代码|脚本|接口|函数|程序", text):
        items.append(DodItem(
            text=f"交付可运行的代码/脚本，按工单要求完成功能{metric_note}",
            evidence="代码文件链接或 diff，附运行命令与命令输出（返回码 0）",
        ))
    elif re.search(r"表格|清单|名单|数据", text):
        items.append(DodItem(
            text=f"交付结构化表格/清单，字段与工单要求一致{metric_note}",
            evidence="表格文件链接或附件，字段齐全、行数/条数可核对",
        ))
    else:
        items.append(DodItem(
            text=f"交付工单要求的产物，内容覆盖描述中的每项要求{metric_note}",
            evidence="产物文件链接、附件或命令输出，可逐条对照工单要求",
        ))

    items.append(DodItem(
        text="交付内容通过机器可检查的格式与数量校验",
        evidence="测试输出、命令返回码或校验脚本日志（含通过/失败与数量）",
        kind="validation",
    ))

    boundary_match = re.search(
        r"(?:不包含|不包括|不做|非目标|范围外|仅限|只做|排除|不涉及|不新增)[^。；;\n]{0,40}",
        text,
    )
    if boundary_match:
        boundary_text = boundary_match.group(0).strip()
        items.append(DodItem(
            text=f"边界/非目标：{boundary_text}",
            evidence="交付物目录、变更清单或 diff 与工单范围逐条对照，范围外条目为 0",
            kind="boundary",
        ))
    else:
        items.append(DodItem(
            text="不交付工单范围之外的内容或新增需求",
            evidence="交付物目录、变更清单或 diff 与工单范围逐条对照，范围外条目为 0",
            kind="boundary",
        ))

    if re.search(r"调研|竞品|来源|引用|链接", text):
        items.append(DodItem(
            text="关键结论可溯源，每条结论对应至少一个来源链接",
            evidence="报告中每条结论后附可访问 URL，链接可打开",
            kind="validation",
        ))
    return items


def _ask_model(issue: dict, cfg: dict, model: str) -> str:
    """调一次本地/云端模型拿候选 DoD；失败只告警，规则候选兜底。"""
    llm_cfg = cfg.get("llm", {})
    marker = input_guard.new_marker_key()
    user = (
        f"工单标题：{input_guard.enclose_untrusted(str(issue.get('name') or ''), marker)}\n"
        f"工单描述：\n{input_guard.enclose_untrusted(issue_to_text(issue)[:3000], marker)}"
    )
    try:
        data = providers.chat(
            llm_cfg.get("base_url", "http://127.0.0.1:1234/v1"),
            llm_cfg.get("api_key", "lm-studio"),
            model,
            [
                {"role": "system", "content": DOD_SYSTEM + input_guard.untrusted_notice(marker)},
                {"role": "user", "content": user},
            ],
            max_tokens=900,
            temperature=0.2,
            timeout=180,
            enable_thinking=False,
            provider=local_provider(cfg),
        )
        return str((data["choices"][0]["message"].get("content") or "")).strip()
    except Exception as exc:  # noqa: BLE001 - 模型失败不阻断，规则候选兜底
        log.warning("DoD 模型调用失败，改用规则候选: %s", exc)
        return ""


def _parse_model_items(raw: str) -> list[DodItem]:
    """从模型输出挖 JSON 候选；容忍围栏与前后废话。"""
    if not raw:
        return []
    from .triage import _extract_json

    obj = _extract_json(raw)
    if not isinstance(obj, dict):
        return []
    out: list[DodItem] = []
    for entry in obj.get("items") or []:
        if isinstance(entry, dict):
            item = DodItem.from_dict(entry)
            if item.text and item.evidence:
                out.append(item)
    return out


def generate(
    issue: dict,
    cfg: dict,
    *,
    use_model: bool = False,
    model: str = "",
) -> tuple[list[DodItem], list[DodItem], bool]:
    """生成最终 DoD：模型候选 → 规则过滤 → 规则按需补齐。

    返回 (输出条目, 被过滤条目, 是否用到了模型候选)。模型只提供候选文本，
    是否保留完全由 `filter_candidates` / `is_observable` 决定。规则候选只在
    「条数不足 / 缺边界条目」时补齐，不无脑追加，避免与模型候选语义重复。
    """
    candidates: list[DodItem] = []
    model_used = False
    if use_model and model:
        raw = _ask_model(issue, cfg, model)
        model_items = _parse_model_items(raw)
        if model_items:
            candidates.extend(model_items)
            model_used = True

    min_items = max(1, int((cfg.get("agent") or {}).get("dod_min_items", 3)))
    max_items = max(min_items, int((cfg.get("agent") or {}).get("dod_max_items", 8)))
    kept, dropped = filter_candidates(candidates, max_items=max_items)

    def _boundary() -> bool:
        return any(it.kind == "boundary" for it in kept)

    def _seen() -> set[str]:
        return {re.sub(r"\s+", "", it.text).casefold() for it in kept}

    rule_candidates = _deliverable_candidates(issue)
    # 按需补齐：先补条数，再保证至少一条边界；已足够的模型候选不再叠规则模板。
    for cand in rule_candidates:
        if len(kept) >= min_items and _boundary():
            break
        if not is_observable(cand):
            continue
        norm = re.sub(r"\s+", "", cand.text).casefold()
        if norm in _seen():
            continue
        if cand.kind == "boundary" and _boundary():
            continue
        kept.append(cand)

    if not _boundary():
        for cand in rule_candidates:
            if cand.kind == "boundary" and is_observable(cand):
                kept.append(cand)
                break

    # 最终再过一遍过滤（含 max 截断时优先保留 boundary），保证输出性质不变。
    kept, dropped_final = filter_candidates(kept, max_items=max_items)
    return kept, dropped + dropped_final, model_used


# ---- 渲染 / 解析（DoD 评论是人工可编辑的唯一事实源）----


def _kind_of(tag: str | None) -> str:
    if tag in ("边界", "非目标"):
        return "boundary"
    if tag == "校验":
        return "validation"
    return "deliverable"


def render_dod(items: list[DodItem]) -> str:
    """把条目渲染成 Plane 评论 HTML；纯文本回读后仍可逐条解析。"""
    parts = [DOD_MARKER, "<h3>验收标准（DoD）</h3>"]
    for idx, item in enumerate(items, 1):
        tag = {"boundary": " [边界]", "validation": " [校验]"}.get(item.kind, "")
        parts.append(
            f"<p><strong>{idx}.</strong>{tag} "
            f"{html_lib.escape(item.text)} — 证据：{html_lib.escape(item.evidence)}</p>"
        )
    parts.append("<p><em>人工可直接编辑本条评论；下一轮核验按编辑后的版本执行。</em></p>")
    return "".join(parts)


def parse_dod_html(comment_html: str) -> list[DodItem]:
    """从 DoD 评论（含人工编辑版）解析条目；缺"证据"的行也保留，交核验判缺。"""
    plain = comment_plain({"comment_html": comment_html or ""})
    items: dict[int, DodItem] = {}
    for line in plain.splitlines():
        m = _ITEM_RE.match(line)
        if m:
            idx = int(m.group(1))
            items.setdefault(idx, DodItem(m.group(3).strip(), m.group(4).strip(), _kind_of(m.group(2))))
            continue
        m = _ITEM_NO_EVIDENCE_RE.match(line)
        if m:
            idx = int(m.group(1))
            items.setdefault(idx, DodItem(m.group(3).strip(), "", _kind_of(m.group(2))))
    return [items[k] for k in sorted(items)]


def find_dod_comment(comments: list[dict]) -> dict | None:
    """取最新一条 DoD 评论（按 created_at 降序）。"""
    found = None
    for comment in sorted(comments or [], key=lambda c: c.get("created_at", ""), reverse=True):
        if DOD_MARKER in (comment.get("comment_html") or ""):
            found = comment
            break
    return found


def evidence_pool(issue: dict, comments: list[dict]) -> str:
    """收集执行方提交的证据：只看评论，不看工单描述。

    工单描述是"要求"不是"证据"——把描述算进证据池会让需求里那句
    "验收标准：至少 3 个竞品"反过来满足自己的 DoD（自证循环）。
    DoD 评论与核验结论评论也排除，避免把"证据："字样当成材料。
    """
    del issue  # 保留入参以稳定调用约定；当前刻意不使用工单描述。
    chunks: list[str] = []
    for comment in comments or []:
        html = comment.get("comment_html") or ""
        if DOD_MARKER in html or VERDICT_MARKER in html:
            continue
        plain = comment_plain(comment)
        if plain:
            chunks.append(plain)
    return "\n".join(chunks)


# ---- 证据匹配（确定性，fail-closed）----


def _tokens(text: str) -> set[str]:
    out: set[str] = set()
    for word in re.findall(r"[A-Za-z0-9_./-]{2,}", text or ""):
        out.add(word.casefold())
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", text or ""):
        for i in range(len(run) - 1):
            out.add(run[i:i + 2])
    return {t for t in out if t not in _STOP_TOKENS}


def _artifact_segments(evidence_text: str) -> list[str]:
    """把证据池切成"含可观察材料"的行/句；其余文本不构成证据。"""
    segments: list[str] = []
    for line in re.split(r"[\n。；;]+", evidence_text or ""):
        if line.strip() and ARTIFACT_RE.search(line):
            segments.append(line.strip())
    return segments


def item_satisfied(item: DodItem, index: int, evidence_text: str) -> bool:
    """单条 DoD 是否找到对应证据。规则顺序：显式指向 > 明确材料 > 关键词重合。"""
    ref_re = re.compile(_INDEX_REF_TMPL.format(i=index), re.I)
    keywords = _tokens(f"{item.text} {item.evidence}")
    # 条目 evidence 里若写了具体 URL/文件名，证据池出现即视为对该条的直接回应。
    concrete = re.findall(
        r"https?://\S+|\b[\w./\\-]+\.(?:md|txt|json|csv|pdf|png|jpe?g|zip|log|ya?ml|py|js|html?)\b",
        item.evidence or "",
        re.I,
    )
    for segment in _artifact_segments(evidence_text):
        if ref_re.search(segment):
            return True
        if concrete and any(token.casefold() in segment.casefold() for token in concrete):
            return True
        shared = keywords & _tokens(segment)
        if len(shared) >= 2:
            return True
    return False


def verify_items(items: list[DodItem], evidence_text: str) -> list[tuple[int, DodItem]]:
    """逐条核验，返回缺失条目 [(编号, 条目)]；空列表 = 全部找到证据。"""
    return [
        (idx, item)
        for idx, item in enumerate(items, 1)
        if not item_satisfied(item, idx, evidence_text)
    ]


def signature(items: list[DodItem], evidence_text: str) -> str:
    """(DoD + 证据) 的稳定指纹，用于避免同一状态重复发核验结论。"""
    raw = "\n".join(
        f"{it.text}|{it.evidence}|{it.kind}" for it in items
    ) + "\n--\n" + re.sub(r"\s+", " ", evidence_text or "")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def render_verdict(items: list[DodItem], missing: list[tuple[int, DodItem]]) -> str:
    """核验结论评论：结论 / 逐条对照 / 下一步，三段式（PRD §9.5）。"""
    if not missing:
        body = f"共 {len(items)} 条 DoD，逐条均找到对应证据：\n" + "\n".join(
            f"- 第 {i} 条：已找到证据"
            for i in range(1, len(items) + 1)
        )
        return VERDICT_MARKER + conclusion_like(
            "核验结论：通过（待人工签字）",
            body,
            "结论仅供参考，agent 不会自行关闭工单；确认无误后请人工拖到 Done。",
        )
    body = (
        f"共 {len(items)} 条 DoD，缺 {len(missing)} 条证据，退回重做：\n"
        + "\n".join(
            f"- 第 {idx} 条「{it.text}」：缺 {it.evidence or '可观察材料（链接/文件/命令输出）'}"
            for idx, it in missing
        )
    )
    return VERDICT_MARKER + conclusion_like(
        "核验结论：退回",
        body,
        "已退回可重试状态；补齐上述证据后拖回 Human Review 即可再次核验。",
    )


def conclusion_like(headline: str, body: str, next_step: str) -> str:
    """复用 conclusion_html 的三段式结构（避免循环导入，此处局部引用）。"""
    from .conclusion import conclusion_html

    return conclusion_html(headline, body, next_step)
