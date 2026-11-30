"""LLM 执行器：把工单交给 OpenAI 兼容模型，返回成品。"""

from __future__ import annotations

import logging

from ..core.text import issue_to_text
from ..models import providers
from .base import ExecutionContext, Executor

log = logging.getLogger("plane-agent")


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

        for attempt in range(2):
            messages = [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": f"工单标题：{issue['name']}\n\n工单描述：\n{issue_to_text(issue)}",
                },
            ]
            data = providers.chat(
                base,
                api_key,
                model,
                messages,
                max_tokens=budget,
                temperature=temperature,
                enable_thinking=ctx.enable_thinking,
            )
            choice = data["choices"][0]
            content = (choice.get("message", {}).get("content") or "").strip()
            truncated = choice.get("finish_reason") == "length"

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
