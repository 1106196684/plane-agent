"""LLM 执行器：把工单交给 OpenAI 兼容模型，返回成品。"""

from __future__ import annotations

import json
import logging

from ..core.text import issue_to_text
from ..models import providers
from ..tools.web_search import TOOL_DEFS, web_search as run_web_search
from .base import ExecutionContext, Executor

log = logging.getLogger("plane-agent")

MAX_TOOL_ROUNDS = 3  # agentic 循环上限，防止模型反复调工具死循环


# 通用 system prompt（迁移自原 agent_worker 的硬规则，逐字保留约束）
DEFAULT_SYSTEM = (
    "你是团队的执行助理。收到工单后直接交付成品，不要给方法论建议，"
    "不要出现「可以这样整理」「建议你先分类」这类元话语。\n"
    "规则：\n"
    "1. 工单要几条就给几条，要什么字段就按什么字段，数量不够或漏项都算失败。\n"
    "2. 工单里若给了格式、结构或示例，逐字遵循，不要自创版式。\n"
    "3. 简体中文输出；要求英文的内容（如英文模板句）保持英文。\n"
    "4. 不写前言、不复述工单、不输出思考过程，直接给内容。\n"
    "5. 信息不足时按合理假设直接产出，最后单独一行写「待确认：…」说明假设或缺口。"
)


class LLMExecutor(Executor):
    name = "llm"

    def run(self, issue: dict, ctx: ExecutionContext) -> str:
        cfg = self.cfg
        llm_cfg = cfg.get("llm", {})
        base = llm_cfg.get("base_url", "http://127.0.0.1:1234/v1").rstrip("/")
        api_key = llm_cfg.get("api_key", "lm-studio")
        model = ctx.model or llm_cfg.get("default_model", "qwen2.5-coder-7b-instruct")
        budget = ctx.max_tokens or int(llm_cfg.get("max_tokens", 1600))
        temperature = ctx.temperature if ctx.temperature is not None else float(llm_cfg.get("temperature", 0.3))

        system = self._load_system(ctx)
        # 只有路由显式开启 tools，且工具后端配好了 key，才挂工具定义。
        # 没配 key 时仍挂上（web_search 会返回「未配置」的明确文本），
        # 但记一条警告——这样不会静默地让模型以为自己能联网。
        use_tools = bool(ctx.enable_tools)
        from ..tools.web_search import is_configured

        if use_tools and not is_configured(cfg):
            log.warning("路由开启了 tools 但未配置 TAVILY_API_KEY，搜索会返回降级提示")

        for attempt in range(2):
            messages = [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": f"工单标题：{issue['name']}\n\n工单描述：\n{issue_to_text(issue)}",
                },
            ]
            choice, tool_rounds = self._chat_with_tools(
                base, api_key, model, messages, budget, temperature, ctx.enable_thinking, use_tools
            )
            content = (choice.get("message", {}).get("content") or "").strip()
            truncated = choice.get("finish_reason") == "length"

            if tool_rounds:
                log.info("agentic 工具循环完成，共 %d 轮工具调用", tool_rounds)

            if not content:
                reasoning = (choice.get("message", {}).get("reasoning_content") or "").strip()
                hint = "模型把 token 全用在思考上了" if reasoning else "模型返回了空内容"
                raise providers.LLMError(
                    f"{hint}，当前模型 {model} 不适合直接当执行器；"
                    f"换非思考模型、调大 max_tokens，或在路由里设 enable_thinking=false。"
                )
            if truncated and attempt == 0 and budget < 4000:
                budget = min(budget * 2, 4000)
                log.info("结果被截断，用 max_tokens=%d 重试一次", budget)
                continue
            if truncated:
                content += "\n\n> ⚠️ 结果达到长度上限被截断，可在工单里要求压缩篇幅后重跑。"
            return content
        return ""

    def _chat_with_tools(
        self,
        base: str,
        api_key: str,
        model: str,
        messages: list[dict],
        budget: int,
        temperature: float,
        enable_thinking: bool,
        use_tools: bool,
    ) -> tuple[dict, int]:
        """带 function calling 循环的对话。返回 (最终 choice, 工具调用轮数)。

        循环：模型输出 tool_calls → 本地执行工具 → 以 role=tool 回填 → 再请求，
        直到模型不再要求调用工具，或达到 MAX_TOOL_ROUNDS。
        """
        rounds = 0
        for _ in range(MAX_TOOL_ROUNDS + 1):
            kwargs: dict = {}
            if use_tools:
                kwargs["tools"] = TOOL_DEFS
                kwargs["tool_choice"] = "auto"
            data = providers.chat(
                base,
                api_key,
                model,
                messages,
                max_tokens=budget,
                temperature=temperature,
                enable_thinking=enable_thinking,
                **kwargs,
            )
            choice = data["choices"][0]
            msg = choice.get("message", {}) or {}
            tool_calls = msg.get("tool_calls") or []

            # 没有工具调用，或已达到循环上限 → 收敛，返回当前 choice
            if not tool_calls or rounds >= MAX_TOOL_ROUNDS:
                if tool_calls and rounds >= MAX_TOOL_ROUNDS:
                    log.warning("达到工具循环上限 %d 轮，强制收敛", MAX_TOOL_ROUNDS)
                return choice, rounds

            # 把模型带 tool_calls 的回复原样追加进上下文
            messages.append(msg)
            for tc in tool_calls:
                fn = tc.get("function", {}) or {}
                name = fn.get("name")
                call_id = tc.get("id") or "call_0"
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (ValueError, TypeError):
                    args = {}
                query = str(args.get("query") or "")

                if name == "web_search":
                    log.info("工具调用 web_search(%s)", query[:80])
                    result = run_web_search(query, self.cfg)
                else:
                    log.warning("未知工具调用 %s，跳过", name)
                    result = f"未知工具：{name}，本次未执行。"

                messages.append(
                    {"role": "tool", "tool_call_id": call_id, "name": name, "content": result}
                )
            rounds += 1

        # 理论不可达（循环内已 return），兜底
        return choice, rounds

    def _load_system(self, ctx: ExecutionContext) -> str:
        """优先读路由指定的 prompt 模板，否则用默认硬规则。

        兜底：路由里可以写 `research` 或 `research.md`，都能找到 prompts/research.md。
        """
        if ctx.prompt_template:
            try:
                from pathlib import Path

                name = ctx.prompt_template
                if not name.endswith(".md"):
                    name += ".md"
                p = Path(__file__).resolve().parent.parent / "prompts" / name
                if p.exists():
                    return p.read_text(encoding="utf-8")
            except OSError:
                pass
        return DEFAULT_SYSTEM
