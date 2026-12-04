"""ACI 工具注册表（ADV-3）：集中定义工具、参数校验与分发。

设计原则（对标 Anthropic 的 ACI 指引）：
- 一个工具一件事，参数 ≤3 个；分类参数用 enum，不放自由文本。
- 后端异常一律「返回明确失败文本，不抛异常」——照抄 web_search 的降级模式，
  让模型知道失败，不要在结论里把失败编成事实。
- 参数形状校验与语义校验都在这里做；llm.py 负责把校验错误回填给模型重试一次。

工具运行时上下文由 worker 注入到 ExecutionContext.runtime：
    {"plane": PlaneClient, "issue": dict, "project": dict, "states": list[dict]}
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from . import web_search as web_search_backend

log = logging.getLogger("plane-agent")

# 允许的 enum 值（read_issue.fields）——固定集合，不自由填
ISSUE_FIELDS = ("title", "description", "labels", "state", "comments")

# TRUST-3：按「能不能撤销」给工具分级（不是给任务分级），写在工具定义附近，
# 使所有使用该工具的调用方自动继承同一策略。不改动 tool_defs 的 OpenAI 兼容 schema。
REVERSIBILITY = {
    "web_search": "read_only",      # 只读，无副作用
    "read_issue": "read_only",      # 只读，无副作用
    "set_state": "reversible",      # 可通过 patch 改回
    "add_comment": "irreversible",  # 评论对外可见后，删除不等于撤销；更正只能追加
}


def reversibility_of(name: str) -> str:
    """返回工具的可撤销级别；未登记的工具返回 unknown，不猜测。"""
    return REVERSIBILITY.get(name, "unknown")


def _issue_fields_enum() -> list[str]:
    return list(ISSUE_FIELDS)


def _state_enum(runtime: dict | None) -> list[str]:
    """从当前项目实际状态名动态生成 enum，避免模型写错状态。"""
    if not runtime:
        return []
    return [s.get("name", "") for s in (runtime.get("states") or []) if s.get("name")]


def tool_defs(runtime: dict | None = None, names=None) -> list[dict]:
    """返回 OpenAI 兼容的 function calling 定义；names 非空时只返回白名单工具。

    SRC-3：回复路径只开放 web_search，不能靠「提示词叫模型别用」来约束，
    必须从暴露给模型的工具定义层就收口。
    """
    states = _state_enum(runtime)
    defs = [
        {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": (
                    "Search the internet for up-to-date or factual information. "
                    "Use when the answer needs real-time facts, public records, news, "
                    "or anything uncertain from training data."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search query in Chinese or English."}
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_issue",
                "description": (
                    "Read selected fields of the current work item. Only ask for the fields you need "
                    "to keep the context small."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "issue_id": {"type": "string", "description": "Work item id."},
                        "fields": {
                            "type": "array",
                            "items": {"type": "string", "enum": _issue_fields_enum()},
                            "description": "Fields to read. Allowed: " + ", ".join(ISSUE_FIELDS),
                        },
                    },
                    "required": ["issue_id", "fields"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "set_state",
                "description": "Change the current work item's state. Only states from the enum are valid.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "issue_id": {"type": "string", "description": "Work item id."},
                        "state": {
                            "type": "string",
                            "enum": states,
                            "description": "Target state name from the current project.",
                        },
                    },
                    "required": ["issue_id", "state"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "add_comment",
                "description": "Post a comment on the current work item. Text is truncated to 4000 chars.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "issue_id": {"type": "string", "description": "Work item id."},
                        "text": {"type": "string", "description": "Comment body (Markdown)."},
                    },
                    "required": ["issue_id", "text"],
                },
            },
        },
    ]
    if names is None:
        return defs
    allowed = set(names)
    return [d for d in defs if d["function"]["name"] in allowed]


def validate(name: str, args: dict, runtime: dict | None, *, allowed=None) -> str | None:
    """语义校验：返回 None=通过，否则返回给模型看的明确错误文本。

    allowed 为 SRC-3 白名单；即使模型幻觉出一个未暴露的工具，也在 dispatch
    前被拦下，不产生任何副作用。
    """
    if allowed is not None and name not in set(allowed):
        names = ", ".join(sorted(set(allowed))) or "（无）"
        return f"当前路径不允许使用工具：{name}。可用工具：{names}。"
    if name not in {d["function"]["name"] for d in tool_defs(runtime)}:
        return f"未知工具：{name}。可用工具：web_search, read_issue, set_state, add_comment。"
    if not isinstance(args, dict):
        return "参数必须是 JSON 对象。"

    if name == "web_search":
        q = str(args.get("query") or "").strip()
        if not q:
            return "参数 query 不能为空，请给出要搜索的关键词。"
        return None

    if name == "read_issue":
        if not str(args.get("issue_id") or "").strip():
            return "参数 issue_id 不能为空。"
        fields = args.get("fields")
        if not isinstance(fields, list) or not fields:
            return "参数 fields 必须是非空数组，可选值：" + ", ".join(ISSUE_FIELDS) + "。"
        bad = [f for f in fields if f not in ISSUE_FIELDS]
        if bad:
            return f"参数 fields 含非法值 {bad}；只允许：" + ", ".join(ISSUE_FIELDS) + "。"
        return None

    if name == "set_state":
        if not str(args.get("issue_id") or "").strip():
            return "参数 issue_id 不能为空。"
        state = str(args.get("state") or "").strip()
        allowed = _state_enum(runtime)
        if not state:
            return "参数 state 不能为空。可选状态：" + (", ".join(allowed) if allowed else "（无可用状态）") + "。"
        if state not in allowed:
            return (
                f"参数 state 值「{state}」不在允许列表内；必须是以下之一："
                + (", ".join(allowed) if allowed else "（无可用状态）")
                + "。"
            )
        return None

    if name == "add_comment":
        if not str(args.get("issue_id") or "").strip():
            return "参数 issue_id 不能为空。"
        if not str(args.get("text") or "").strip():
            return "参数 text 不能为空。"
        return None

    return None


def dispatch(
    name: str, args: dict, cfg: dict, runtime: dict | None = None, *, allowed=None
) -> str:
    """执行工具并返回可回填 role=tool 的文本。永不抛异常。"""
    err = validate(name, args, runtime, allowed=allowed)
    if err:
        return f"工具参数错误：{err}请修正后重试。"

    try:
        if name == "web_search":
            return web_search_backend.web_search(str(args["query"]), cfg)

        runtime = runtime or {}
        plane = runtime.get("plane")
        issue_id = str(args["issue_id"])
        project = runtime.get("project") or {}
        issue = runtime.get("issue") or {}

        if name == "read_issue":
            fields = args["fields"]
            parts: list[str] = []
            for f in fields:
                if f == "title":
                    parts.append(f"标题：{issue.get('name', '')}")
                elif f == "description":
                    desc = issue_to_text_local(issue)
                    parts.append(f"描述：{desc[:2000]}" + ("…" if len(desc) > 2000 else ""))
                elif f == "labels":
                    parts.append(f"标签：{', '.join(map(str, issue.get('labels') or []))}")
                elif f == "state":
                    state_name = next(
                        (s.get("name") for s in (runtime.get("states") or []) if s.get("id") == issue.get("state")),
                        str(issue.get("state") or ""),
                    )
                    parts.append(f"状态：{state_name}")
                elif f == "comments":
                    comments = []
                    try:
                        comments = plane.comments(project.get("id", ""), issue_id) if plane else []
                    except Exception:  # noqa: BLE001
                        comments = []
                    bodies = [str(c.get("comment") or c.get("comment_html") or "") for c in comments[-5:]]
                    parts.append("最近评论：\n" + "\n".join(bodies) if bodies else "最近评论：无")
            return "\n".join(parts) or "未读取到任何字段。"

        if plane is None:
            return "工具不可用：当前执行上下文没有 Plane 连接。"

        if name == "set_state":
            target = next(
                (s for s in (runtime.get("states") or []) if s.get("name") == args["state"]),
                None,
            )
            if not target:
                return f"工具失败：状态「{args['state']}」在当前项目不存在。"
            plane.patch_issue(project.get("id", ""), issue_id, {"state": target["id"]})
            return f"状态已更新为「{target['name']}」。"

        if name == "add_comment":
            text = str(args["text"])[:4000]
            plane.add_comment(project.get("id", ""), issue_id, f"<p>{_escape(text)}</p>")
            return "评论已发布。"

        return f"未知工具：{name}。"
    except Exception as exc:  # noqa: BLE001
        log.warning("工具 %s 执行失败: %s", name, exc)
        return f"工具执行失败（{name}）：{type(exc).__name__}。请如实说明，不要编造结果。"


def issue_to_text_local(issue: dict) -> str:
    """避免循环 import core.text，这里只做简单拼接。"""
    return (issue.get("description_stripped") or issue.get("description") or "").strip()


def _escape(text: str) -> str:
    import html
    return html.escape(text)
