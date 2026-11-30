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
- 联网调研（可选）：调研类工单可通过 agentic tool loop 调用 web_search 联网查证、标注来源（后端 Tavily，key 走环境变量）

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
  executors/command.py # 跑本地命令（argv 模式，无 shell，环境变量白名单）
  executors/demo.py    # 验证链路
  models/gateway.py    # LM Studio 按需加载 / 显存管理
  models/providers.py  # OpenAI 兼容 provider（含 tools 透传）
  tools/web_search.py  # 联网搜索后端（Tavily，零第三方依赖）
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
| `agent.lease_timeout_minutes` | 自愈租约超时（默认 30 分钟）。工单停在「处理中」超过此值没回填，就判定 worker 崩溃并自动退回 Todo 重跑。要大于单条工单最长执行时间 |
| `routes[].enable_tools` | 该路由是否允许 agentic 工具调用（联网搜索）。只给调研类路由开 |
| `TAVILY_API_KEY` | 环境变量，联网搜索的 key（不写进 config/仓库）。Tavily 免费 1000 次/月，无需卡 |
| `command` | `executor: command` 时执行的命令。推荐 argv 列表写法，见下方安全边界 |
| `command_env_allowlist` | 允许显式透传给子进程的额外环境变量名列表，默认空 |
| `command_timeout` | 子进程超时秒数，默认 900 |

**路由示例**（config.example.yaml 已含）

```yaml
routes:
  - labels: ["调研", "research"]
    model: "qwen/qwen3-8b"
    prompt: "research"
    enable_thinking: false
    enable_tools: true      # 允许联网搜索（需 TAVILY_API_KEY）
  - labels: ["代码", "code", "coding"]
    model: "qwen2.5-coder-7b-instruct"
    prompt: "code"
```

## 模型路由与显存管理

- 工单命中的标签决定用哪个模型和 prompt 模板。未命中任何规则 → 用 `llm.default_model`。
- **8GB 显存装不下两个 7-8B 模型**。gateway 在加载目标模型前先 `lms unload --all`，保证单模型驻留，避免 OOM/CPU offload。
- LM Studio 的 `settings.json` 里 `jitModelTTL` 会覆盖 gateway 传的 `--ttl`，以 LM Studio 设置为准。
- 模型 ID 用 LM Studio `/models` 端点返回的短 id（如 `qwen/qwen3-8b`），不是完整 gguf 文件路径。

## 联网调研

调研类路由开启 `enable_tools` 并配置 `TAVILY_API_KEY` 后，执行器进入 agentic 循环：模型判断需要查证时输出 `web_search` 工具调用 → 本地执行 Tavily 搜索 → 结果以 `role=tool` 回填 → 模型基于结果作答并标注来源，最多 3 轮防死循环。

- 工具调用能力取决于模型：qwen3-8b 实测输出标准 `tool_calls`、拿到结果不编造；coder-7b（代码模型）不会用工具，所以只给调研路由开。
- 没有 key 或搜索失败时，工具返回明确的降级文本，模型会把事实列入「风险与不确定性」而不是编造。
- 搜索结果按长度截断，保护本地模型有限的上下文。

## 本地命令执行器（安全边界）

`executor: command` 会在你本机执行命令，只应在完全可信的工单流里启用。v0.2.1 起堵死了两个高危点：

- **无 shell 注入**：命令按 argv 解析（`shell=False`），工单的标题/描述/ID 只作为独立参数替换进 `{title}` / `{desc}` / `{id}` / `{seq}`。标题写成 `x"; calc.exe;` 也只是一个字符串参数，不会变成第二条命令。程序名（`argv[0]`）禁止使用占位符。
- **不泄露密钥**：子进程不再 `os.environ.copy()`，只拿到白名单系统变量（PATH 等）+ `ISSUE_*` + `command_env_allowlist` 里逐个点名的变量。`PLANE_AGENT_TOKEN`、`TAVILY_API_KEY` 不会传给子进程。

推荐列表写法（避免跨平台引号问题）：

```yaml
executor: command
command: ["python", "scripts/handle.py", "--title", "{title}", "--desc", "{desc}"]
command_env_allowlist: []      # 需要什么环境变量就在这里显式加
command_timeout: 900
```

字符串写法也兼容：`command: "python scripts/handle.py --title \"{title}\""`。

## 执行中断自愈（租约）

Plane 侧状态是权威，本地 `state/agent.db` 只是去重与历史记录。领取工单时 PATCH 状态到 In Progress，Plane 会写入 `updated_at` 作为租约起点；执行期间 worker 只发/改进度评论（不动 issue），完成才 PATCH 到 Done 刷新时间戳。

- 如果 worker 崩溃/被强杀，工单会卡在 In Progress。下一轮轮询发现它停留超过 `lease_timeout_minutes` 且没回填，就发一条说明评论、退回 Todo、清掉本地去重标记，**再下一轮重新领取从头执行**。
- 本地 `done` 标记只在 Todo 阶段防止「用户没改过的需求重复跑」；它不阻塞租约自愈——崩溃时它本就来不及写。
- 用户手动改了工单描述/状态（`updated_at` 漂移），也会触发重跑，不需要重新指派。

调参建议：`lease_timeout_minutes` 要大于「模型冷启动 + 单次最长执行」的时间。8GB 显存换载约 40 秒、调研任务一轮工具调用约 30 秒，默认 30 分钟足够宽松；若你跑长脚本，按最坏情况调大。

## 已知限制与打磨项

- **Plane CE 无插件体系**，本框架通过 REST API v1 集成，无法作为 Plane 内嵌插件。
- `md_to_html` 对数字编号列表、紧凑标题渲染不全，报告在 Plane 里可能显示偏平（L2 打磨项）。
- 联网搜索依赖 Tavily（免费额度 1000 次/月）；无 key 时调研任务退回「基于既有知识加工 + 标注待核实」。
- Plane v1 的 `issue.labels` 返回标签 id 字符串列表，路由通过项目 labels 接口做 id→name 映射（已处理）。

## 支持的 Plane 版本

- CE v1.5.x（REST API `/api/v1`）
