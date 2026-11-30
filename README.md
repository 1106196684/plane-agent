# plane-agent

面向 Plane 社区版（Plane CE）的自托管 AI 员工框架。安装一个 agent，让它领取指派给自己的工单、按标签路由到本地或云端模型、回填状态、实时更新进度、并回复同事的评论。

> 状态：Alpha。当前支持 Plane CE v1.5.x（REST API v1）。

## 它做什么

- 领取指派给 bot 的工单，自动流转状态（Backlog → In Progress → Done）
- 按工单标签路由到不同模型 / prompt 模板（例如「调研」标签走通用模型，「代码」标签走 coder 模型）
- 按需加载本地模型并管理显存：8GB 显存装不下两个大模型时，加载目标前先卸载旧模型，保证单模型驻留
- 用一条实时更新的进度评论汇报中间步骤，不刷屏
- 同事在评论区留言时自动回复（引用式，去重）
- 四道质量守卫：缺信息不领单、产出过短不标完成、结果被截断翻倍重试、思考型模型空正文报警

## 架构

```
plane_agent/
  adapter/plane.py     # 唯一接触 Plane API 的模块（版本隔离在这里）
  core/worker.py       # 轮询入口，领取→路由→执行→回填
  core/router.py       # 标签 → 模型 / prompt 路由
  core/state.py        # sqlite 状态库（执行历史 + 状态）
  core/config.py       # config.yaml/json + 环境变量注入
  core/text.py         # Markdown→HTML、工单描述提取
  executors/base.py    # Executor 抽象基类 = 插件接口
  executors/llm.py     # OpenAI 兼容 /chat/completions
  executors/command.py # 跑本地命令
  executors/demo.py    # 验证链路
  models/gateway.py    # LM Studio 按需加载 / 显存管理
  models/providers.py  # OpenAI 兼容 provider
  prompts/*.md         # 任务类型模板（research / code / default）
```

## 快速开始

```bash
pip install -e .
cp config.example.yaml config.yaml
# 编辑 config.yaml，填入 Plane token、bot user_id、工作区 slug
# （也可用 config.json 代替，无需 PyYAML）

plane-agent doctor     # 自检配置与连通性
plane-agent once       # 跑一轮
plane-agent watch      # 持续轮询
```

## 配置

密钥不写进仓库。`config.example.yaml` 是公开模板，真实密钥建议用环境变量注入（优先级高于文件）。

**关键配置项**

| 字段 | 说明 |
|---|---|
| `plane.api_token` | bot 的 API token。建议用环境变量 `PLANE_AGENT_TOKEN` 注入，不要明文写进 config |
| `plane.agent_user_id` | bot 成员的 user_id，在 Plane 里给 bot 建号后查 |
| `llm.default_model` | 默认模型（未命中路由时用）。LM Studio 里用 `/models` 端点返回的 id，如 `qwen2.5-coder-7b-instruct`、`qwen/qwen3-8b` |
| `local_model.parallel` | 必须设为 `1`。LM Studio 默认 parallel=4 会让 KV cache ×4 溢出显存，速度掉 4 倍 |
| `routes` | 标签 → 模型 + prompt 模板的路由规则，顺序匹配第一条 |

**路由示例**（config.example.yaml 已含）

```yaml
routes:
  - labels: ["调研", "research"]
    model: "qwen/qwen3-8b"
    prompt: "research"
    enable_thinking: false
  - labels: ["代码", "code", "coding"]
    model: "qwen2.5-coder-7b-instruct"
    prompt: "code"
```

## 模型路由与显存管理

- 工单命中的标签决定用哪个模型和 prompt 模板。未命中任何规则 → 用 `llm.default_model`。
- **8GB 显存装不下两个 7-8B 模型**。gateway 在加载目标模型前先 `lms unload --all`，保证单模型驻留，避免 OOM/CPU offload。
- LM Studio 的 `settings.json` 里 `jitModelTTL` 会覆盖 gateway 传的 `--ttl`，以 LM Studio 设置为准。
- 模型 ID 用 LM Studio `/models` 端点返回的短 id（如 `qwen/qwen3-8b`），不是完整 gguf 文件路径。

## 已知限制与打磨项

- **Plane CE 无插件体系**，本框架通过 REST API v1 集成，无法作为 Plane 内嵌插件。
- `md_to_html` 对数字编号列表、紧凑标题渲染不全，报告在 Plane 里可能显示偏平（L2 打磨项）。
- 本地模型不能联网，调研类任务只能基于工单里给的素材和模型既有知识加工；拿不准的事实会放进「风险与不确定性」。
- Plane v1 的 `issue.labels` 返回标签 id 字符串列表，路由通过项目 labels 接口做 id→name 映射（已处理）。

## 支持的 Plane 版本

- CE v1.5.x（REST API `/api/v1`）
