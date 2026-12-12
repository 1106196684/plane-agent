"""配置加载：config.yaml / config.json + 环境变量（密钥注入，优先级更高）。

保持零第三方依赖：优先用 PyYAML 读 .yaml；没有 PyYAML 时自动读同目录的
config.json（标准库 json 即可），或纯环境变量注入。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - 无 yaml 时回退 JSON
    yaml = None


# 环境变量 → config 路径的映射（用于把密钥从 env 注入到嵌套结构）
# G21-1：时效/事实类工单的兜底信号词。router.py 从此处读取默认表，保证配置模板、
# 默认值与判定逻辑单一来源。命中且未命中任何显式标签路由时，自动补联网工具 +
# research 模板（不改模型，避免额外模型依赖）。
# ROUTE-1：移除「现在 / 发布 / 结果」三个宽泛词——它们单独出现时通常是本地活
# （"发布流程""测试结果""现在的代码"），会造成时效兜底误判。仅在配置里按需写
# 组合正则（如 (今天|今日)[^。\n]{0,10}发布）覆盖特定场景，不回加到默认表。
DEFAULT_RESEARCH_FALLBACK_PATTERNS = [
    "今天", "今日", "最新", "近期", "近况", "新闻", "大事记",
    "上市", "截至", "价格", "股价",
]

_ENV_MAP = {
    "PLANE_BASE_URL": ("plane", "base_url"),
    "PLANE_WORKSPACE_SLUG": ("plane", "workspace_slug"),
    "PLANE_AGENT_USER_ID": ("plane", "agent_user_id"),
    "PLANE_AGENT_TOKEN": ("plane", "api_token"),
    "AGENT_LLM_BASE_URL": ("llm", "base_url"),
    "AGENT_LLM_API_KEY": ("llm", "api_key"),
    "AGENT_MODEL": ("llm", "default_model"),
    # NET-4：DeepSeek 模型 key 走独立段，不污染本地 llm.api_key（lm-studio 占位）。
    # 与搜索 key 分字段，避免两个环境变量映射同一键互相覆盖。
    "DEEPSEEK_API_KEY": ("providers", "deepseek_api_key"),
    # 联网搜索：不同 provider 的 key 分字段，均只走环境变量、不落盘。
    "TAVILY_API_KEY": ("web_search", "api_key"),
    "DEEPSEEK_SEARCH_API_KEY": ("web_search", "deepseek_api_key"),
}


def _default_cfg() -> dict:
    return {
        "plane": {
            "base_url": "http://localhost:8080",
            "workspace_slug": "personal-growth",
            "agent_user_id": "",
            "api_token": "",
        },
        "agent": {
            "name": "AI Agent",
            "project_ids": [],
            "poll_seconds": 15,
            "reply_comments": True,
            # 租约超时：工单停在 developing 超过这个分钟数就判定 worker 崩溃，
            # 自动退回可重试状态重跑（闸门下是 Ready for AI）。应设为大于单条工单最长执行时间。
            "lease_timeout_minutes": 30,
            # ---- 人工状态闸门（REQ-3）----
            # true = 只有工单状态名 == ready_state 才领取；false = 退回旧行为（指派即跑）。
            "require_ready_gate": True,
            "ready_state": "Ready for AI",
            "developing_state": "AI Developing",
            "review_state": "Human Review",
            "clarifying_state": "Clarifying",
            # ---- Triage 结构化分诊（REQ-2，默认关闭）----
            "triage_enabled": False,
            "triage_model": "",
            "triage_min_confidence": 0.6,
            "triage_duplicate_mode": "fuzzy",
            # ---- L2 DoD 生成器 + 证据核验器（默认关闭，实验特性）----
            # 关闭时行为与改动前完全一致；开启后 worker 在 Ready for AI 只定义承诺
            # （写 DoD 评论，不执行正文），在 Human Review 按 DoD 逐条核验证据。
            "dod_enabled": False,
            # 空 = 用 llm.default_model；建议配小模型，DoD 只是候选文本。
            "dod_model": "",
            # True = 先让模型出候选，再由规则过滤；False = 纯规则候选（离线/测试用）。
            "dod_use_model": True,
            "dod_min_items": 3,
            "dod_max_items": 8,
            # 空 = 所有工单都触发 DoD；有值 = 只对挂了该标签的工单触发（区分存量单）。
            "dod_trigger_label": "",
            # ---- 心跳（REQ-4）----
            "heartbeat_seconds": 60,
            # ---- 第三轮 OPT-2/3/5/6（与 config.example.yaml 逐项一致）----
            "verify_state_after_write": True,
            # MAX-1：工具回填逐轮累积，收紧单次调用上限控峰值（原 6）。
            "max_tool_calls": 4,
            "max_run_seconds": 900,
            "max_state_mismatches": 2,
            # RT-3：同工单连续自动重试上限（含首次失败），达上限转 needs_human 停自动重跑。
            # 缺键/非正整数回退默认 3，不让单次概率性失败永久卡单，也不无限重跑。
            "max_fail_retries": 3,
            "memory_window": 5,
            "reflection_rounds": 1,
            "reflection_min_findings": 1,
            # ---- 时效/事实类工单兜底路由（G21-1）----
            # 无标签工单描述命中任一信号词时，自动 enable_tools + research 模板。
            # 显式标签路由优先；设为空列表可关闭兜底。
            "research_fallback_patterns": list(DEFAULT_RESEARCH_FALLBACK_PATTERNS),
            # SEQ-1：兜底命中时切到具备 function calling 能力的模型。
            # 非空字符串 → 覆盖 llm.default_model；空串 / 缺键 / 非字符串 → 维持旧行为（可一键回退）。
            # 工具调用稳定性：默认改为复测 6/6 稳定的模型；旧值 qwen/qwen3-8b 复测仅 2/6。
            "research_fallback_model": "qwen3.5-4b-uncensored-hauhaucs-aggressive",
            # MAX-1：时效兜底路径（GROWTH-21 主场景）的生成预算。
            # 混合思考模型 reasoning 吃掉大部分预算，1600→3200 时正文为 0；6000 实测可正常收尾。
            # 缺键 / 空串 / 非正整数 → 回退全局 llm.max_tokens（一键回退）。
            "research_fallback_max_tokens": 6000,
            # DATE-3（GROWTH-21 run 21）：报告开头日期与系统日期不符时记 advisory，
            # 不判失败、不阻断交付、不改状态流转；设 False 关闭扫描。
            "date_advisory": True,
            # INJ-1：产出含工单未要求的外部链接时记 advisory + 完成评论加复核提示，
            # 不判失败、不阻断交付、不改状态流转；设 False 关闭扫描。
            # 联网路径（research / 已调 web_search）不扫，正常引用交给 SEQ-4 advisory。
            "external_link_advisory": True,
            # NET-1：兜底路径的 provider 端点覆盖；空 = 保持本地（向后兼容）。
            # 要让它走 DeepSeek，由部署者在 config 里填 provider/base_url/api_key，
            # 或提供 routes[] 的调研路由（显式标签路由优先）。
            "research_fallback_provider": "",
            "research_fallback_base_url": "",
            "research_fallback_api_key": "",
            # ---- 跨 run 重复结论评论抑制（G21-4）----
            # 最近 N 条结论评论指纹相同则不再发新评论；0 = 关闭抑制。
            "repeat_comment_window": 3,
            # ---- 资源闸门（MEM-1/2）：不足则整轮延后，不领取工单、不加载模型 ----
            "resource_gate": {
                "enabled": True,
                # GATE-1：用户定 RAM 1024MB；VRAM 5120 = 权重+上下文+余量；hold 15s。
                "min_free_ram_mb": 1024,
                "min_free_vram_mb": 5120,
                "require_free_seconds": 15,
                "cooldown_seconds": 120,
                "log_every_check": False,
            },
        },
        "executor": "llm",
        "llm": {
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key": "lm-studio",
            "default_model": "qwen2.5-coder-7b-instruct",
            "max_tokens": 1600,
            "temperature": 0.3,
        },
        # NET-1/NET-4：云端 provider 的 key 独立成段；空串 = 未配置（走本地）。
        # 真实 key 只由环境变量 DEEPSEEK_API_KEY 注入，不写进 config/仓库。
        "providers": {
            "deepseek_api_key": "",
        },
        "local_model": {
            "enabled": True,
            "provider": "lmstudio",  # lmstudio | ollama；切换只改这里和 llm.base_url/api_key
            "lms_bin": "",
            # MAX-1：16384 真机加载验证通过（权重 4.17 GiB，8GB 卡可加载）。
            "context_length": 16384,
            "parallel": 1,
            "ttl_seconds": 900,
            "gpu": "max",
            "unload_others_before_load": False,
            "extra_agent_models": [],
            "idle_unload": {
                "enabled": True,
                # GATE-1/GATE-2b：用户要省电优先，空闲即卸（60s 防抖）。
                "idle_seconds": 60,
                "unload_on_busy": True,
            },
        },
        "resources": {
            "gpu_index": 0,
            "nvidia_smi_bin": "",
            "nvidia_smi_timeout_seconds": 5,
        },
        "command": "",
        # 联网搜索后端（key 走环境变量 TAVILY_API_KEY，不落盘）
        "web_search": {
            "provider": "tavily",
            "api_key": "",
            # NET-3：DeepSeek 搜索 key 独立字段，由 DEEPSEEK_SEARCH_API_KEY 注入。
            "deepseek_api_key": "",
            "search_depth": "basic",
            "max_results": 5,
            "result_chars": 500,
            # MAX-1：单次回填上限 4000→2000，配合 4 次调用把 prompt 峰值压在窗口内。
            "max_chars": 2000,
        },
        # WH-1~4：webhook 接收器。默认关闭，开启后一个端点同时喂唤醒与 SSE。
        # secret / SSE token 只从环境变量读，不写 config、不入 git。
        "webhook": {
            "enabled": False,
            "port": 8765,
            # 0.0.0.0 覆盖 Docker 可达的全部宿主接口；生产建议精确绑宿主 LAN IP。
            "bind": "0.0.0.0",
            "secret_env": "PLANE_WEBHOOK_SECRET",
            "sse_token_env": "PLANE_AGENT_SSE_TOKEN",
            # 空 = 从 plane.base_url 推导；跨源访问需显式列出 Plane 页面源。
            "allowed_origins": [],
        },
        "routes": [],
    }


def _deep_merge(base: dict, override: dict) -> dict:
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k] = _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def _apply_env(cfg: dict) -> dict:
    for env_key, (sec, key) in _ENV_MAP.items():
        val = os.environ.get(env_key)
        if val:
            cfg[sec][key] = val
    return cfg


def _resolve_path(path: str | Path | None) -> Path:
    if path:
        return Path(path)
    env = os.environ.get("PLANE_AGENT_CONFIG")
    if env:
        return Path(env)
    # 优先 yaml，其次 json
    for name in ("config.yaml", "config.yml", "config.json"):
        p = Path(name)
        if p.exists():
            return p
    return Path("config.yaml")


def _read_config(config_path: Path) -> dict:
    if not config_path.exists():
        return {}
    suffix = config_path.suffix.lower()
    if suffix in (".yaml", ".yml"):
        if yaml is None:
            raise RuntimeError(
                f"读取 {config_path} 需要 PyYAML（pip install pyyaml）。"
                f"本包零依赖，可用同目录的 config.json 替代，或改用环境变量注入配置。"
            )
        with config_path.open(encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    # .json 或其它后缀一律按 JSON 读
    with config_path.open(encoding="utf-8") as fh:
        return json.load(fh) or {}


def get_resource_gate(cfg: dict) -> dict:
    """GATE-1：资源闸门阈值的唯一真相源。

    默认数字只在 `_default_cfg()` 定义一次；本函数合并调用方的显式配置，
    所有判定点（resources / health / worker / doctor）统一调用，禁止各自
    再写 `gc.get("...", <硬编码>)` 的第二份默认值。
    """
    defaults = _default_cfg()["agent"]["resource_gate"]
    merged = dict(defaults)
    explicit = ((cfg or {}).get("agent") or {}).get("resource_gate") or {}
    merged.update({k: v for k, v in explicit.items() if v is not None})
    return merged


def get_idle_unload(cfg: dict) -> dict:
    """GATE-1/GATE-2b：空闲卸载配置同样收口，默认只在 _default_cfg() 定义一次。"""
    defaults = _default_cfg()["local_model"]["idle_unload"]
    merged = dict(defaults)
    explicit = ((cfg or {}).get("local_model") or {}).get("idle_unload") or {}
    merged.update({k: v for k, v in explicit.items() if v is not None})
    return merged


def load_config(path: str | Path | None = None) -> dict:
    cfg = _default_cfg()
    config_path = _resolve_path(path)
    loaded = _read_config(config_path)
    cfg = _deep_merge(cfg, loaded)
    cfg = _apply_env(cfg)
    return cfg


def validate(cfg: dict) -> list[str]:
    """返回配置缺失项；空列表表示可运行。"""
    missing = []
    plane = cfg.get("plane", {})
    if not plane.get("api_token"):
        missing.append("plane.api_token（或环境变量 PLANE_AGENT_TOKEN）")
    if not plane.get("agent_user_id"):
        missing.append("plane.agent_user_id（bot 成员的 user_id）")
    if not plane.get("workspace_slug"):
        missing.append("plane.workspace_slug")
    return missing
