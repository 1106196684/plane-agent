"""REQ-2 Triage 结构化分诊。

新工单进 Backlog 时，用本地小模型输出严格 JSON：类型/优先级/建议标签/查重/置信度/缺失信息。
设计原则：
- 默认关闭（agent.triage_enabled=false），先跑"只出建议、不写字段"观察几天再开写权限。
- 只写 priority + labels，绝不改 assignee、绝不关单。
- 模型输出非法 JSON 或置信度不足 → 不写任何字段，只留一条说明评论。
- 查重用标准库 difflib.SequenceMatcher，不上向量库（显存要留给执行模型）。
- 标签写回用 label id 列表（Plane v1 要求），映射不到的名字跳过，不新建标签。
"""
from __future__ import annotations

import difflib
import json
import logging
import re

from ..models import providers
from ..models.gateway_common import local_provider
from . import guard as input_guard
from ..core.text import issue_to_text
from . import router

log = logging.getLogger("plane-agent")

TRIAGE_SYSTEM = (
    "你是工单分诊助理。只输出一个 JSON 对象，不要任何解释文字、不要 markdown 代码块。\n"
    "字段和取值固定：\n"
    '{"type":"bug|feature|docs|idea|chore","priority":"low|medium|high|urgent",'
    '"suggested_labels":["标签名"],"duplicate_of":"工单序号或null",'
    '"confidence":0.0到1.0,"missing_info":["缺什么信息"]}\n'
    "规则：\n"
    "1. 描述信息不足以判断时，confidence 给低分，并在 missing_info 里列出缺什么。\n"
    "2. duplicate_of 只有非常确定是重复时才填工单序号，否则填 null。\n"
    "3. suggested_labels 用简短中文或英文标签名，最多 3 个。\n"
    "4. 严格 JSON，双引号，能被 json.loads 直接解析。"
)

_ALLOWED_TYPES = {"bug", "feature", "docs", "idea", "chore"}
_ALLOWED_PRIORITY = {"low", "medium", "high", "urgent"}


def _extract_json(text: str) -> dict | None:
    """从模型输出里挖出第一个 JSON 对象；容忍 ```json 包裹和前后废话。"""
    if not text:
        return None
    # 去掉代码块围栏
    cleaned = re.sub(r"```(?:json)?", "", text, flags=re.I).strip()
    # 优先直接解析
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        pass
    # 退而求其次：截取第一个 { ... } 平衡对
    start = cleaned.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(cleaned)):
        ch = cleaned[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(cleaned[start : i + 1])
                    return obj if isinstance(obj, dict) else None
                except (ValueError, TypeError):
                    return None
    return None


def _validate(obj: dict) -> bool:
    if obj.get("type") not in _ALLOWED_TYPES:
        return False
    if obj.get("priority") not in _ALLOWED_PRIORITY:
        return False
    if not isinstance(obj.get("suggested_labels"), list):
        return False
    if not isinstance(obj.get("missing_info"), list):
        return False
    try:
        float(obj.get("confidence", 0))
    except (ValueError, TypeError):
        return False
    return True


def find_duplicate(issue: dict, others: list[dict], threshold: float = 0.8) -> str | None:
    """difflib 查重：标题+描述相似度 > threshold 的最近候选工单序号。"""
    base = f"{issue.get('name', '')} {issue_to_text(issue)}".strip()
    if not base:
        return None
    best_seq, best_score = None, 0.0
    for other in others:
        if other.get("id") == issue.get("id"):
            continue
        text = f"{other.get('name', '')} {issue_to_text(other)}".strip()
        if not text:
            continue
        score = difflib.SequenceMatcher(None, base[:2000], text[:2000]).ratio()
        if score > best_score:
            best_seq, best_score = other.get("sequence_id"), score
    return str(best_seq) if best_score >= threshold and best_seq else None


def triage_issue(
    issue: dict,
    others: list[dict],
    cfg: dict,
    *,
    label_names: dict[str, str] | None = None,
) -> dict:
    """跑一次分诊，返回结构化结果（不写 Plane）。

    返回 dict keys: ok / obj / reason / duplicate_seq / label_ids / missing_info
    """
    out = {
        "ok": False,
        "obj": None,
        "reason": "",
        "duplicate_seq": None,
        "label_ids": [],
        "missing_info": [],
    }
    agent_cfg = cfg.get("agent", {})
    llm_cfg = cfg.get("llm", {})
    model = (agent_cfg.get("triage_model") or llm_cfg.get("default_model") or "").strip()
    if not model:
        out["reason"] = "没有可用的分诊模型"
        return out
    min_conf = float(agent_cfg.get("triage_min_confidence", 0.6))

    other_brief = "\n".join(
        f"#{o.get('sequence_id')} {o.get('name', '')}" for o in others[:30] if o.get("id") != issue.get("id")
    )
    # TRUST-1：分诊同样消费不可信的工单文本，run 内统一 key 包裹 + system 边界声明。
    marker_key = input_guard.new_marker_key()
    user = (
        f"工单标题：{input_guard.enclose_untrusted(str(issue.get('name', '')), marker_key)}\n"
        f"工单描述：\n{input_guard.enclose_untrusted(issue_to_text(issue)[:2000], marker_key)}\n\n"
        f"已有工单（供查重参考）：\n"
        f"{input_guard.enclose_untrusted(other_brief or '（无）', marker_key)}"
    )
    try:
        data = providers.chat(
            llm_cfg.get("base_url", "http://127.0.0.1:1234/v1"),
            llm_cfg.get("api_key", "lm-studio"),
            model,
            [
                {"role": "system", "content": TRIAGE_SYSTEM + input_guard.untrusted_notice(marker_key)},
                {"role": "user", "content": user},
            ],
            max_tokens=600,
            temperature=0.1,
            timeout=180,
            enable_thinking=False,
            provider=local_provider(cfg),
        )
        content = (data["choices"][0]["message"].get("content") or "").strip()
    except Exception as exc:  # noqa: BLE001
        out["reason"] = f"分诊模型调用失败：{exc}"
        log.warning("triage 模型调用失败: %s", exc)
        return out

    obj = _extract_json(content)
    if obj is None or not _validate(obj):
        out["reason"] = "模型输出不是合法的分诊 JSON"
        log.warning("triage 非法 JSON: %s", content[:200])
        return out

    out["obj"] = obj
    try:
        confidence = float(obj.get("confidence", 0))
    except (ValueError, TypeError):
        confidence = 0.0
    if confidence < min_conf:
        out["reason"] = f"置信度 {confidence:.2f} 低于阈值 {min_conf:.2f}"
        return out

    # 查重：模型给的 duplicate_of 仅作参考，最终用 difflib 复核（默认 fuzzy）
    dup_mode = (agent_cfg.get("triage_duplicate_mode") or "fuzzy").strip().casefold()
    dup_seq = None
    if dup_mode == "fuzzy":
        dup_seq = find_duplicate(issue, others)
    elif obj.get("duplicate_of") not in (None, "", "null"):
        dup_seq = str(obj["duplicate_of"]).lstrip("#")
    out["duplicate_seq"] = dup_seq

    # labels：名字 → id 映射，映射不到就跳过，绝不新建标签
    id_by_name = {name.casefold(): lid for lid, name in (label_names or {}).items()}
    label_ids = []
    for name in obj.get("suggested_labels") or []:
        lid = id_by_name.get(str(name).strip().casefold())
        if lid and lid not in label_ids:
            label_ids.append(lid)
    out["label_ids"] = label_ids

    missing = [str(x).strip() for x in (obj.get("missing_info") or []) if str(x).strip()]
    out["missing_info"] = missing
    out["ok"] = True
    return out
