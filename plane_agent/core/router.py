"""标签路由：根据工单命中的标签，决定用哪个模型 + 哪份 prompt 模板。

规则在 config.yaml 的 routes 里声明，顺序匹配第一条命中的。
未命中任何规则 → 用 llm.default_model + prompts/default.md（无模板则用内置硬规则）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from ..executors.base import ExecutionContext

log = logging.getLogger("plane-agent")


@dataclass
class Route:
    labels: list[str]
    model: Optional[str] = None
    prompt: Optional[str] = None
    enable_thinking: bool = False
    enable_tools: bool = False


def issue_labels(issue: dict, label_names: dict[str, str] | None = None) -> list[str]:
    """工单命中的标签名列表（大小写不敏感去重）。

    Plane v1 的 issue.labels 返回的是标签 id 字符串列表（不是对象列表），
    所以需要 label_names（id → name）来还原名字。兼容两种形式：
    - 字符串 id：查 label_names 映射，映射不到就回退用 id 本身
    - 对象：直接取 .name
    """
    out: list[str] = []
    names = label_names or {}
    for lb in issue.get("labels") or []:
        if isinstance(lb, str):
            name = names.get(lb, lb).strip()
        elif isinstance(lb, dict):
            name = (lb.get("name") or "").strip()
        else:
            continue
        if name and name not in out:
            out.append(name)
    return out


def parse_routes(cfg: dict) -> list[Route]:
    routes: list[Route] = []
    for r in cfg.get("routes") or []:
        labels = [str(x).strip() for x in (r.get("labels") or []) if str(x).strip()]
        if not labels:
            continue
        routes.append(
            Route(
                labels=labels,
                model=(r.get("model") or "").strip() or None,
                prompt=(r.get("prompt") or "").strip() or None,
                enable_thinking=bool(r.get("enable_thinking", False)),
                enable_tools=bool(r.get("enable_tools", False)),
            )
        )
    return routes


def resolve_context(issue: dict, cfg: dict, label_names: dict[str, str] | None = None) -> ExecutionContext:
    """返回这条工单的执行上下文（模型 + prompt + 是否关思考）。"""
    llm_cfg = cfg.get("llm", {})
    ctx = ExecutionContext(
        model=llm_cfg.get("default_model"),
        max_tokens=int(llm_cfg.get("max_tokens", 1600)),
        temperature=float(llm_cfg.get("temperature", 0.3)),
        enable_thinking=False,
    )

    labels = {x.casefold() for x in issue_labels(issue, label_names)}
    for route in parse_routes(cfg):
        if any(x.casefold() in labels for x in route.labels):
            if route.model:
                ctx.model = route.model
            if route.prompt:
                ctx.prompt_template = route.prompt
            ctx.enable_thinking = route.enable_thinking
            ctx.enable_tools = route.enable_tools
            log.info(
                "工单 %s 命中路由标签 %s → model=%s prompt=%s",
                issue.get("name"),
                route.labels,
                ctx.model,
                ctx.prompt_template,
            )
            break
    return ctx
