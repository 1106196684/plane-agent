"""标签路由：根据工单命中的标签，决定用哪个模型 + 哪份 prompt 模板。

规则在 config.yaml 的 routes 里声明，顺序匹配第一条命中的。
未命中任何规则 → 用 llm.default_model + prompts/default.md（无模板则用内置硬规则）。

G21-1：标签都没命中时，再看「工单标题 + 描述」是否含时效/事实信号词（今天/最新/股价…）。
命中则补 enable_tools + research 模板，让无标签的时效工单也能联网查证。
ROUTE-1：默认词表移除「现在/发布/结果」三个宽泛词，避免本地活误判；标题纳入判定
（只在 router 层拼接，不改 text.py::issue_to_text，它有 8 处复用）。
SEQ-1：命中时若配置了 agent.research_fallback_model（默认
qwen3.5-4b-uncensored-hauhaucs-aggressive，具备稳定的 function calling 能力），
切到该模型；缺键/空串/非字符串维持旧行为
（仍用 llm.default_model），便于一键回退。显式标签路由始终优先。
MAX-1：research 路径（显式标签 + 时效兜底）可用 route.max_tokens /
agent.research_fallback_max_tokens 覆盖全局 llm.max_tokens；无效值回退全局。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional

from ..executors.base import ExecutionContext
from .config import DEFAULT_RESEARCH_FALLBACK_PATTERNS
from .text import issue_to_text

log = logging.getLogger("plane-agent")


@dataclass
class Route:
    labels: list[str]
    model: Optional[str] = None
    prompt: Optional[str] = None
    enable_thinking: bool = False
    enable_tools: bool = False
    # MAX-1：路由级生成预算覆盖；None = 用全局 llm.max_tokens。
    max_tokens: Optional[int] = None
    # NET-1：路由级 provider 端点；空串 = 用全局。provider 缺省按本地处理。
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    provider: Optional[str] = None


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


def _positive_int(value) -> Optional[int]:
    """MAX-1：只接受正整数预算；缺键/空串/非数字/<=0 → None（回退全局值）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdigit() and int(value.strip()) > 0:
        return int(value.strip())
    return None


def parse_routes(cfg: dict) -> list[Route]:
    # NET-1 收口：云端 route 未显式写 api_key 时，回退到 providers.deepseek_api_key
    # （由 DEEPSEEK_API_KEY 环境变量注入）。cli._cloud_probe 早有此回退，executor
    # 路径此前没有，导致 route 配了 provider=deepseek 却 401。统一在此处补，避免
    # 每个 executor 各写一遍。仅对云端 provider 生效，本地路由绝不拿云端 key。
    cloud_key = str((cfg.get("providers") or {}).get("deepseek_api_key") or "").strip()
    routes: list[Route] = []
    for r in cfg.get("routes") or []:
        labels = [str(x).strip() for x in (r.get("labels") or []) if str(x).strip()]
        if not labels:
            continue
        provider = (r.get("provider") or "").strip() or None
        api_key = (r.get("api_key") or "").strip() or None
        if provider and provider.casefold() == "deepseek" and not api_key:
            api_key = cloud_key or None
        routes.append(
            Route(
                labels=labels,
                model=(r.get("model") or "").strip() or None,
                prompt=(r.get("prompt") or "").strip() or None,
                enable_thinking=bool(r.get("enable_thinking", False)),
                enable_tools=bool(r.get("enable_tools", False)),
                max_tokens=_positive_int(r.get("max_tokens")),
                base_url=(r.get("base_url") or "").strip() or None,
                api_key=api_key,
                provider=provider,
            )
        )
    return routes


def research_fallback_patterns(cfg: dict) -> list[str]:
    """G21-1：读取时效兜底信号词；老配置缺键时用内置默认表。"""
    raw = (cfg.get("agent") or {}).get("research_fallback_patterns")
    if raw is None:
        return list(DEFAULT_RESEARCH_FALLBACK_PATTERNS)
    if isinstance(raw, str):
        raw = [raw]
    return [str(x).strip() for x in raw if str(x).strip()]


def realtime_signal(issue: dict, cfg: dict) -> str:
    """G21-1：返回「工单标题 + 描述」命中的第一个时效信号词；未命中返回空串。

    正则集中在这里定义、集中可测，不做语义分类/LLM 判别（8GB 本地模型
    额外一次推理不划算且不可靠）。信号词本身来自配置，允许每个词是正则。
    ROUTE-2：标题纳入判定（照 triage.py:104 模式在 router 层拼接），
    不改 text.py::issue_to_text 本体——它被 8 处复用，改了会污染记忆/判重等路径。
    """
    desc = f"{issue.get('name', '')} {issue_to_text(issue)}".strip()
    for pattern in research_fallback_patterns(cfg):
        try:
            hit = re.search(pattern, desc, re.I)
        except re.error:  # 配置里写了非法正则 → 按字面量匹配，不让路由崩
            hit = pattern in desc
        if hit:
            return pattern
    return ""


def resolve_context(
    issue: dict,
    cfg: dict,
    label_names: dict[str, str] | None = None,
    *,
    store=None,
    run_id: int | None = None,
) -> ExecutionContext:
    """返回这条工单的执行上下文（模型 + prompt + 是否关思考 + 是否挂工具）。

    G21-1：显式标签路由优先；只有一条都没命中时，才做时效兜底。
    store 非 None 时写一条 route_fallback 事件（payload 只记信号词，不记整段描述）。
    """
    llm_cfg = cfg.get("llm", {})
    ctx = ExecutionContext(
        model=llm_cfg.get("default_model"),
        max_tokens=int(llm_cfg.get("max_tokens", 1600)),
        temperature=float(llm_cfg.get("temperature", 0.3)),
        enable_thinking=False,
    )

    labels = {x.casefold() for x in issue_labels(issue, label_names)}
    matched = False
    for route in parse_routes(cfg):
        if any(x.casefold() in labels for x in route.labels):
            if route.model:
                ctx.model = route.model
            if route.prompt:
                ctx.prompt_template = route.prompt
            ctx.enable_thinking = route.enable_thinking
            ctx.enable_tools = route.enable_tools
            # MAX-1：路由级预算覆盖（None = 保持全局 llm.max_tokens）。
            if route.max_tokens is not None:
                ctx.max_tokens = route.max_tokens
            # NET-1：路由级端点覆盖（None/空 = 保持全局 llm.base_url/api_key）。
            if route.base_url:
                ctx.base_url = route.base_url
            if route.api_key:
                ctx.api_key = route.api_key
            if route.provider:
                ctx.provider = route.provider
            log.info(
                "工单 %s 命中路由标签 %s → model=%s prompt=%s max_tokens=%s provider=%s",
                issue.get("name"),
                route.labels,
                ctx.model,
                ctx.prompt_template,
                ctx.max_tokens,
                ctx.provider or "local",
            )
            matched = True
            break

    if not matched:
        signal = realtime_signal(issue, cfg)
        if signal:
            ctx.enable_tools = True
            ctx.prompt_template = "research"
            # SEQ-1：切到配置指定的兜底模型；空值/非字符串保留 default（向后兼容、可一键回退）。
            fallback_model = (cfg.get("agent") or {}).get("research_fallback_model")
            if isinstance(fallback_model, str) and fallback_model.strip():
                ctx.model = fallback_model.strip()
            # MAX-1：兜底路径（GROWTH-21 主场景）的预算覆盖；无效值回退全局。
            fallback_budget = _positive_int(
                (cfg.get("agent") or {}).get("research_fallback_max_tokens")
            )
            if fallback_budget is not None:
                ctx.max_tokens = fallback_budget
            # NET-1：兜底路径也支持切 provider（调研/时效兜底走云端时由这里赋端点）。
            agent_cfg = cfg.get("agent") or {}
            for key, attr in (
                ("research_fallback_base_url", "base_url"),
                ("research_fallback_api_key", "api_key"),
                ("research_fallback_provider", "provider"),
            ):
                val = agent_cfg.get(key)
                if isinstance(val, str) and val.strip():
                    setattr(ctx, attr, val.strip())
            # qwen3 是混合思考模型：开思考会把 token 全用在 reasoning，content 为空。
            ctx.enable_thinking = False
            log.info(
                "工单 %s 未命中标签路由，命中时效信号「%s」→ 兜底开启 tools + research 模板，model=%s max_tokens=%s provider=%s",
                issue.get("name"), signal, ctx.model, ctx.max_tokens, ctx.provider or "local",
            )
            if store is not None:
                store.log_event(
                    "route_fallback",
                    issue_id=str(issue.get("id") or ""),
                    run_id=run_id,
                    model=ctx.model or "",
                    payload={
                        "signal": signal, "prompt": "research",
                        "enable_tools": True, "model": ctx.model or "",
                        # 键名刻意不含 token：_safe_payload 会脱敏含 token 的键。
                        "budget": ctx.max_tokens,
                        "provider": ctx.provider or "local",
                    },
                )
    return ctx
