# plane-agent

> [English](README.md) | **中文**

![CI](https://github.com/1106196684/plane-agent/actions/workflows/ci.yml/badge.svg)

**给自托管 Plane 装一个 AI 成员：你把活派给它，它自己领单、干完写回工单，还在评论区跟你汇报进度。模型和工单数据都在你自己机器上，不出内网。**

它不是一个聊天机器人，也不是一个网页插件——它是一段跑在你本机的小程序，每隔一会儿去 Plane 上看一眼"有没有派给我的活"，有就接过来做。

---

## 这东西适合你吗？

**适合**，如果你同时满足这三条：

- 自己搭了 Plane 社区版（CE v1.5.x），有管理员权限能给 bot 建账号、发 API token
- 机器上有一张 8GB 左右的显卡，装了 LM Studio **或** Ollama 跑本地模型（两套都支持，见"本地后端"一节）
- 不想把工单内容发给云端 AI——数据得留在自己内网

**不适合**，如果你想要的是：

- 一个真"员工"——算工时、写日报、参加评审、有工位界面（Plane CE 没有插件体系，做不到，本框架只从外部读写工单）
- 自动从代码提交到合并 PR 的完整闭环（那是 OpenHands 的活）
- 开箱即用的官方体验——Plane 官方有付费的 Agents 功能，但它要云端、要席位费、数据出内网

一句话：**它是给"自己搭 Plane、自己有显卡、就想让 AI 帮忙干点文本活"的人用的工具。**

---

## 装上之后，它替你做什么？

你在 Plane 里给 AI 建成员账号，把工单指派给它，**再把状态拖到 `Ready for AI`**（人工闸门，防止随手记的灵感被误执行）。它会：

1. **认领**：看到状态为 `Ready for AI` 的工单，改成 `AI Developing`，立刻发一条"已收到任务"的进度评论
2. **看标签选模型**：工单打了"调研"标签就用通用模型（能联网查证），打了"代码"标签就用代码模型；没打标签但描述含"今天/最新/股价"这类时效词，也会自动按调研处理（开联网 + 切通用模型）
3. **干活**：把你写的需求交给本地模型，产出结果；长任务每 60 秒原地更新进度评论，让你知道它还活着
4. **汇报**：一条**结论评论**收尾（结论 + 正文 + 下一步），过程全走那条原地刷新的进度评论，不刷屏
5. **交单**：状态改成 `Human Review` 停住——**不自动标 Done**，你验收后自己标；还可以在评论区追问，它会引用回复

中途崩了也没关系——它有租约自愈，`AI Developing` 超时没回填的工单会自动退回 `Ready for AI`（可领取态），下一轮轮询直接重跑，不用人工拖（见"执行中断自愈"一节）。

**不必干等轮询**：可选打开内嵌 webhook 接收器，工单一有变动就秒级唤醒 agent 提前跑一轮；再装一个油猴脚本，看板在"别人改了 + 你静默 30 秒 + 是当前项目"时才自动刷新，不会在你编辑时把内容刷掉（见"秒级唤醒与看板刷新"一节）。不配这两样，行为与旧版完全一致——纯轮询、手动刷新。

> 想恢复"指派即自动跑"的旧行为：把 `agent.require_ready_gate` 设为 `false`。

### 状态说明：5 个新状态各自干嘛

worker 靠**状态名**（不是看板位置）判断该不该干活，所以下面 5 个状态的名字必须对得上。括号里是建状态时选的 Plane 分组（group），它决定这列在看板上的归类。

| 状态 | group | 谁设的 | 什么时候 / 干嘛用 |
| --- | --- | --- | --- |
| **`Ready for AI`** | unstarted | **你手动拖** | 人工闸门。工单指派给 bot 后**不会自动跑**，你必须确认信息齐全、真的想让 AI 干，才把它拖到这里。worker 下一轮只领这个状态的工单。 |
| **`AI Developing`** | started | worker 自动 | worker 领取时置入，表示"正在干"。同时这里的 `updated_at` 作为租约起点；发进度评论不刷新它。若超时没回填，`AI Developing` 是唯一会被判为"崩溃"并自愈退回的状态。 |
| **`Human Review`** | started | worker 自动 | 执行成功后置入并**停住**——agent 绝不自己标 Done。你验收满意后手动改成 Done；不满意就改描述或拖回 `Ready for AI` 让它重跑。 |
| **`Clarifying`** | unstarted | triage 自动（默认关闭） | 分诊发现工单缺关键信息时置入，并发一条评论列出"缺什么"。人补齐描述后工单自动重跑，或直接拖进 `Ready for AI`。**只有你把 `agent.triage_enabled` 打开才会用到**；默认关闭时这个状态一直空着。 |

配合原有的 Plane 默认状态，一条工单的正常流转是：

```
Backlog / Todo  (你新建、随手记，worker 不碰)
      │  你确认要交给 AI → 拖到
      ▼
Ready for AI  (人工闸门)
      │  worker 领取 → 自动置
      ▼
AI Developing  (执行中；进度评论原地刷新)
      ├── 成功 ──► Human Review  (你验收 → 自己标 Done)
      ├── 崩溃超时 ──► 退回 Ready for AI  (下一轮自动重跑，不用人工拖)
      ├── 执行失败 ──► 退回 Ready for AI  (自动重试，达上限转 needs_human)
      └── 分诊缺信息 ──► Clarifying  (补齐后自动重跑，需开 triage)
```

想让某件事先别让 AI 碰？放在 `Backlog` 别拖进 `Ready for AI` 就行——闸门只认后者，其他状态一律不碰，不需要专门的暂停状态。

几个容易踩的点：

- **`Human Review` 虽然 group 是 `started`，但不会被误判成"正在干"**——租约自愈只认 `AI Developing` 这个状态名，停在 Human Review 的工单不会被退回。
- **`Clarifying` 不会被 worker 领取执行**。闸门只认 `Ready for AI` 一个状态，其他状态一律不碰——这是为了防止随手记的灵感被误执行。
- 想恢复"指派即自动跑"的旧行为（不要闸门），把 `agent.require_ready_gate` 设为 `false`：此时 worker 改看 Backlog/Todo，完成直接标 Done，上面这套状态链就不参与了。

---

## 实验特性：DoD 生成器 + 证据核验器（L2，默认关闭）

这是 plane-agent 从「执行者」走向「承诺管理者」的第一块拼图：**只定义承诺、核验承诺，不写正文制品**。默认关闭，开关是 `agent.dod_enabled`。

**打开后它在一张工单上做两件事：**

1. **定义承诺**：工单被拖进 `Ready for AI` 时，先产出一份可勾选的 DoD（验收标准），写成一条**可直接编辑的评论**。每条都带「证据：…」，并写明什么材料能证明通过；至少 3 条，且至少 1 条是「边界/非目标（这次不做什么）」。信息不足（比如只有一句话）时不硬编 DoD，而是转到 `Clarifying` 并逐条列出**具体缺什么**（"缺少目标用户"而不是"信息不足"）。
2. **核验承诺**：工单在 `Human Review` 时，按 DoD 逐条核对评论区里执行方提交的证据。缺哪条就退回哪条，退回理由精确到「第 N 条」和缺的材料；全部找到也只说「通过（待人工签字）」，**agent 永远不会自己标 Done**。

**规则优先**：模型只负责生成候选文本，条目是否可观察、证据是否齐全全部由确定性代码判定。找不到链接/文件/命令输出/日志/截图等可检查材料的条目会被直接丢弃，不会写进评论。核验默认 fail-closed：找不到材料就算缺证据。

**执行方怎么交证据**：在工单评论里按条目编号写，例如 `DoD 3：<PR 链接 / 文件 / 命令输出>`。没有编号时，会退化为「材料 + 关键词重合」匹配；建议按编号写，结果最稳定。

**人改优先**：DoD 就是那条评论，直接在 Plane 里改字、加条、删条都算数。下一轮核验会重新读取解析，按人的版本执行，**不需要重启进程**。

**开关关闭时**：这段能力完全不生效——不生成 DoD、不写核验结论、不改任何状态，行为和改动前逐字一致；现有测试仍全部通过。打开后，`Ready for AI` 只定义承诺、**不执行正文**，执行由外部执行 agent 或人完成（这正是 L2 的流水线接口：DoD / 证据 / 核验结论）。

```yaml
agent:
  dod_enabled: true       # 总开关，默认 false
  dod_model: ""           # 留空用 llm.default_model；建议配小模型
  dod_use_model: true     # false = 只用规则候选（离线/测试）
  dod_min_items: 3
  dod_max_items: 8
```

设计说明见 `L2-DOD-VERIFY.md`；测试见 `tests/test_dod_rules.py` 与 `tests/test_dod_worker.py`。

---


## 3 分钟跑起来

```bash
# 1. 安装
pip install -e .

# 2. 复制配置模板
cp config.example.yaml config.yaml

# 3. 编辑 config.yaml，填三样东西：
#    - plane.api_token       bot 的 API token（建议用环境变量 PLANE_AGENT_TOKEN，别写进文件）
#    - plane.agent_user_id   bot 成员的 user_id
#    - plane.workspace_slug  工作区 slug

# 4. 自检（会告诉你缺什么、哪里连不上）
plane-agent doctor

# 5. 手动跑一轮看看效果
plane-agent once

# 6. 确认没问题后，挂后台持续轮询
plane-agent watch
```

> Windows 提示：如果 `python` 指向的是 Windows Store 占位符（执行报 "Python was not found"），用你实际安装的 Python 解释器绝对路径（例如 `C:\path\to\python.exe -m plane_agent once`）。常驻运行用 `watch_run.py` 作计划任务入口（它会同时起内嵌 webhook 接收器），缺 webhook secret 时自动退回纯轮询。

想用它联网查资料？给工单打"调研"标签，或者什么都不打、直接在描述里写"今天/最新"这类时效词——现在会自动联网并切到 `qwen3.5-4b-uncensored-hauhaucs-aggressive`。搜索默认走 Tavily：把 key 放进环境变量 `TAVILY_API_KEY`（免费 1000 次/月，不用绑卡）。没有 key 也能跑：会老老实实说"现在查不了"并列出该搜的关键词，不会编造来源。

**也可以让调研走 DeepSeek 云端**（模型 + 搜索都上云，本地只留治理壳；常规/代码路径仍用本地模型）：把 `DEEPSEEK_API_KEY` 放进环境变量，再在 `config.json` 的「调研」路由加 `provider: "deepseek"` / `base_url: "https://api.deepseek.com"` / `model: "deepseek-flash"`（`config.example.yaml` 有现成注释示例）。搜索要用 DeepSeek 自家接口时，把 `web_search.provider` 改成 `deepseek`、环境变量给 `DEEPSEEK_SEARCH_API_KEY`。不配就全部走本地，行为与改造前一致。真实 key 只走环境变量，绝不要写进 `config.json` 或仓库。

> 旧模板默认模型 `qwen/qwen3-8b` 的工具调用 6 次里只触发 2 次，已不再作为兜底默认。如果你用的是旧 `config.json`，需自行把 `agent.research_fallback_model` 和「调研」路由的 `model` 改成上面这个模型名，模板不会自动覆盖真实配置。

联网路径还会自动在提问里注入**系统当天日期**，工单里写死的过期日期（比如"今天20261201"）不会再把模型带偏。

---

## 配置时最容易踩的坑

这几个值填错了会直接跑不起来或变慢，先 check 一遍：

| 配置项 | 正确值 | 为什么 |
|---|---|---|
| `local_model.provider` | `lmstudio`（默认）或 `ollama` | 决定加载/卸载/观测走哪套 API；聊天始终走 `llm.base_url` 的 OpenAI 兼容端点。切 Ollama 时 `llm.base_url` 要改成 `http://127.0.0.1:11434/v1`，模型名用 `ollama list` 里的 ID |
| `local_model.parallel` | **必须是 1** | LM Studio 默认 4，会让 KV cache ×4 撑爆 8GB 显存，速度掉 4 倍；Ollama 侧在服务级设 `OLLAMA_NUM_PARALLEL=1` |
| 模型 ID | LM Studio 用 `/models` 返回的**短 id**（如 `qwen3.5-4b-uncensored-hauhaucs-aggressive`）；Ollama 用 `ollama list` 的 ID（如 `coder7b-local`） | 不是完整的 gguf 文件路径。Ollama `/v1/models` 可能返回 `model:latest`，配置用裸名也能匹配 |
| 思考型模型 | 设 `enable_thinking: false` / `reasoning_effort: none` | 否则 token 全进 reasoning 字段，正文是空的 |
| `agent.lease_timeout_minutes` | 大于"模型冷启动 + 单次最长执行" | 默认 30 分钟足够宽松；跑长脚本要调大 |
| `webhook.bind` | 精确绑宿主 LAN IP（如 `192.168.31.13`），别绑 `127.0.0.1` | Plane 容器经 `host.docker.internal` 到达的是宿主 LAN IP，绑回环地址收不到回调 |

完整配置表见下方"配置全表"。

---

## 出问题了去哪看

- **配置/连通性**：`plane-agent doctor` —— 最常见的 token 失效、工作区 slug 不对、项目 id 找不到，它会直接报根因
- **跑了一轮但没领单**：检查工单是否指派给了 bot 的 user_id、状态是不是 Backlog/Todo、描述是不是太短（少于 10 字它不会领）
- **工单卡在 In Progress**：看租约超时设的多少，等它自动退回；或手动把状态改回 Todo 触发重跑
- **执行历史**：本地 `state/agent.db` 的 `runs` 表记了每次用的模型、prompt、耗时、产出长度
- **日志**：`agent.log`（后台运行时）

---
---

# 以下是技术细节（开发者/排错用，日常使用不用读）

## 自检与 CI

- **本地一键自检**：`python scripts/check_all.py` —— 依次跑 AST 语法、全量单测、评测集、prompt 卫生、diff-check、凭据扫描，失败不中断、最后统一汇总。零第三方依赖。
  - 只跑某几步：`python scripts/check_all.py --only ast --only secret`
  - 验收时核对锚点：`python scripts/check_all.py --anchors-file anchors.txt`（每行 `相对路径|锚点字符串`，支持中文和 `re:` 正则前缀）
  - 只改 prompt 时用 `python scripts/check_prompt.py` 快速自检。
- **云端门禁**：push 到 `main` 会自动触发 GitHub Actions（顶部徽章即其状态），在干净虚拟机上跑离线测试子集；不连 LM Studio / Ollama / Plane / Tavily。
- **油猴脚本行为测试**：`node tests/userscript_three_gates.test.js` —— 无需浏览器，用脚本原样函数片段在 VM 里驱动"入队→静默→复核→刷新"完整时序，含变异体对照，测双变量隔离与三闸行为。
- **验收分层**：小改动走 L1 快验（脚本 + CI 全绿即可），关键改动走 L2 深验，规则见 [`docs/验收分层规则.md`](docs/验收分层规则.md)。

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
  adapter/webhook.py   # 可选内嵌 HTTP：POST /webhook 唤醒 + GET /events SSE 推流
  models/gateway.py    # 网关工厂 get_gateway(cfg)，按 provider 分派
  models/gateway_base.py    # 网关 ABC（chat / load / unload / unload_all / 观测）
  models/gateway_common.py  # 共享判定（模型 ID 归一化、思考翻译等）
  models/gateway_lms.py     # LM Studio 实现（lms 按需加载 / 显存管理）
  models/gateway_ollama.py  # Ollama 实现（/api/ps + /api/chat keep_alive）
  models/providers.py  # OpenAI 兼容 provider（含 tools 透传）
  tools/web_search.py  # 联网搜索后端（Tavily / DeepSeek，零第三方依赖）
  prompts/*.md         # 任务类型模板（research / code / default）
```

## 配置全表

密钥不写进仓库。`config.example.yaml` 是公开模板，真实密钥建议用环境变量注入（优先级高于文件）。

| 字段 | 说明 |
|---|---|
| `plane.api_token` | bot 的 API token。建议用环境变量 `PLANE_AGENT_TOKEN` 注入，不要明文写进 config |
| `plane.agent_user_id` | bot 成员的 user_id，在 Plane 里给 bot 建号后查 |
| `llm.default_model` | 默认模型（未命中路由时用）。LM Studio 用 `/models` 端点的短 id（如 `qwen2.5-coder-7b-instruct`）；Ollama 用 `ollama list` 的 ID（如 `coder7b-local`） |
| `local_model.provider` | 本地后端：`lmstudio`（默认）或 `ollama`。只影响加载/卸载/观测 API；聊天始终走 `llm.base_url` 的 OpenAI 兼容端点。切 Ollama 时配 `llm.base_url=http://127.0.0.1:11434/v1`、`api_key=ollama`、`ollama_base_url`（留空自动推导） |
| `local_model.parallel` | 必须设为 `1`。LM Studio 默认 parallel=4 会让 KV cache ×4 溢出显存，速度掉 4 倍；Ollama 在服务级设 `OLLAMA_MAX_LOADED_MODELS=1` / `OLLAMA_NUM_PARALLEL=1` |
| `routes` | 标签 → 模型 + prompt 模板的路由规则，顺序匹配第一条 |
| `agent.lease_timeout_minutes` | 自愈租约超时（默认 30 分钟）。工单停在「处理中」超过此值没回填，就判定 worker 崩溃并自动退回 Todo 重跑。要大于单条工单最长执行时间 |
| `agent.research_fallback_patterns` | 无标签工单的时效信号词表（默认含"今天/最新/股价"等），命中即自动开联网 + research 模板。设为空列表 `[]` 可关闭兜底 |
| `agent.research_fallback_model` | 兜底命中时切入的模型，默认 `qwen3.5-4b-uncensored-hauhaucs-aggressive`（本地复测 6/6 稳定触发 `web_search`；旧默认 `qwen/qwen3-8b` 仅 2/6）。空串 / 不设则维持默认模型，可一键回退 |
| `agent.repeat_comment_window` | 跨 run 重复结论评论抑制窗口，默认 3；设 0 关闭抑制 |
| `agent.dod_enabled` | L2 DoD 生成器 + 证据核验器总开关，默认 `false`。打开后 `Ready for AI` 只写 DoD 评论、不执行正文；`Human Review` 按 DoD 逐条核验证据 |
| `agent.dod_model` | DoD 生成用的模型，留空用 `llm.default_model`；只生成候选文本，是否保留由规则决定 |
| `agent.dod_use_model` | `true`（默认）= 模型出候选再由规则过滤；`false` = 纯规则候选，离线/测试用 |
| `agent.dod_min_items` / `dod_max_items` | DoD 最少/最多条数，默认 3 / 8；边界条目优先保留 |
| `agent.resource_gate.enabled` | 资源闸门总开关。内存/显存不足时整轮延后，不领工单、不加载模型 |
| `local_model.idle_unload` | 空闲主动卸载：agent 模型闲置超过 `idle_seconds` 且无活跃工单时自动卸载，不碰你手动加载的模型 |
| `routes[].enable_tools` | 该路由是否允许 agentic 工具调用（联网搜索）。只给调研类路由开 |
| `routes[].provider` / `base_url` / `api_key` | 路由级 provider 端点（NET-1）。填 `provider: deepseek` + `base_url` 让该路由走云端；`api_key` 建议留空走环境变量。不填 = 用全局本地端点 |
| `agent.research_fallback_provider` / `_base_url` / `_api_key` | 无标签时效兜底路径的云端端点（NET-1），留空 = 本地 |
| `web_search.provider` | 搜索后端：`tavily`（默认）或 `deepseek`（NET-3）。两者输出格式一致 |
| `webhook.enabled` | 内嵌接收器总开关，默认 `false`（纯轮询）。打开后同进程提供 `POST /webhook`（HMAC-SHA256 验签 + 去重，收到即提前 tick 一轮）与 `GET /events`（SSE 推看板刷新信号） |
| `webhook.port` / `webhook.bind` | 接收器端口（默认 8765）/ 绑定地址。必须绑宿主 LAN IP，不能绑 `127.0.0.1`——Plane 容器经 `host.docker.internal` 访问的是宿主 LAN IP |
| `webhook.secret_env` / `sse_token_env` | 只写**环境变量名**，不写密钥本身。默认 `PLANE_WEBHOOK_SECRET` / `PLANE_AGENT_SSE_TOKEN`；真实值不进 config、git、日志 |
| `webhook.allowed_origins` | SSE 的 Origin 白名单，留空从 `plane.base_url` 推导。SSE token 走 `X-SSE-Token` 请求头，不放 URL（防泄露） |
| `TAVILY_API_KEY` | 环境变量，Tavily 搜索 key（不写进 config/仓库）。免费 1000 次/月，无需卡 |
| `DEEPSEEK_API_KEY` | 环境变量，DeepSeek **模型** key（NET-4）。不写进 config/仓库 |
| `DEEPSEEK_SEARCH_API_KEY` | 环境变量，DeepSeek **搜索** key（NET-3）。与模型 key 分字段，便于分别轮换 |
| `command` | `executor: command` 时执行的命令。推荐 argv 列表写法，见下方安全边界 |
| `command_env_allowlist` | 允许显式透传给子进程的额外环境变量名列表，默认空 |
| `command_timeout` | 子进程超时秒数，默认 900 |

**路由示例**（config.example.yaml 已含）

```yaml
routes:
  - labels: ["调研", "research"]
    model: "qwen3.5-4b-uncensored-hauhaucs-aggressive"
    prompt: "research"
    enable_thinking: false
    enable_tools: true      # 允许联网搜索（需对应 provider 的 key）
    # 走 DeepSeek 云端时取消注释（key 用 DEEPSEEK_API_KEY 环境变量）：
    # provider: "deepseek"
    # base_url: "https://api.deepseek.com"
    # model: "deepseek-flash"
  - labels: ["代码", "code", "coding"]
    model: "qwen2.5-coder-7b-instruct"
    prompt: "code"
```

## 模型路由与显存管理

- **路由优先级**：显式标签路由 > 无标签时效兜底 > 默认。兜底命中时自动开联网、用 research 模板，并切到 `agent.research_fallback_model`（默认 `qwen3.5-4b-uncensored-hauhaucs-aggressive`）。显式标签始终优先——打了"代码"标签的工单即使含时效词也不会被兜底改写。只有默认路径才用 `llm.default_model`。
- **生成预算按路线分级**：research 路径（显式「调研」标签 + 无标签时效兜底）用 6000 token——`routes[调研].max_tokens` 与 `agent.research_fallback_max_tokens` 分别控制，缺键/空串/非正整数回退全局 `llm.max_tokens`。代码等其它路线仍用全局 1600，翻倍重试兜底照常。理由：混合思考模型 reasoning 会吃掉大部分预算，1600→3200 时正文为 0，6000 实测可正常收尾。
- **工具调用现状**：兜底与「调研」路由默认已切到 `qwen3.5-4b-uncensored-hauhaucs-aggressive`，本地基准 `tests/bench_toolcall.py` 场景 A 连续 6 次均触发 `web_search`（旧默认 `qwen/qwen3-8b` 为 2/6，已撤回其"可宣称治本"的陈述）。**真机工单 L2 复验尚未完成**，因此仍不宣称问题已结项；未触发工具时继续走 G21-2 的诚实降级（列出该搜的关键词）与 SEQ-4 的 advisory 留痕防编造。历史实测记录见 `CHANGELOG.md` 的 SEQ-5 条目。
- **8GB 显存装不下两个 7-8B 模型**。gateway 默认只卸载 agent 自己加载过的模型（LM Studio 按 `lms ps`、Ollama 按 `/api/ps` 精确匹配，**不再全量卸载**），你手动加载的模型不会被误卸。要恢复旧的"全卸"行为可设 `local_model.unload_others_before_load: true`（Ollama 侧为 `unload_all`）。
- **资源闸门**：`agent.resource_gate.enabled` 打开后，本机内存/显存不足就整轮延后——不领工单、不加载模型；已排队的 outbox 补发不受影响。`unload_on_busy` 会在忙时顺手卸掉 agent 模型腾地方。
- **空闲卸载**：`local_model.idle_unload` 打开后，agent 模型闲置超过 `idle_seconds` 且没有活跃工单时自动卸载（模型 TTL 默认 900 秒）。手动触发用 `plane-agent unload`，`--all --yes` 才卸全部。
- 可观测：`plane-agent doctor` 的 `resources` 块看实时 RAM/VRAM 与闸门判定；`plane-agent trace` 看 `resource_defer` / `model_load` / `model_unload` / `model_load_failed` 四类资源事件。
- LM Studio 的 `settings.json` 里 `jitModelTTL` 会覆盖 gateway 传的 `--ttl`，以 LM Studio 设置为准。
- 模型 ID：LM Studio 用 `/models` 返回的短 id，Ollama 用 `ollama list` 的 ID；都不是完整 gguf 文件路径。Ollama 的 `/v1/models` 会返回 `model:latest`，配置写裸名 `coder7b-local` 也能匹配（网关内 `normalize_model_id` 统一收口），doctor 不会误报。
- Ollama 的 `num_ctx` 在 Modelfile 里固化（默认 16384），改 `local_model.context_length` 不会实时生效；显存上限靠服务级环境变量 `OLLAMA_MAX_LOADED_MODELS=1` / `OLLAMA_NUM_PARALLEL=1`，重启 Ollama 生效。

## 联网调研

调研类路由开启 `enable_tools` 并配置搜索 key 后，执行器进入 agentic 循环：模型判断需要查证时输出 `web_search` 工具调用 → 本地执行搜索（默认 Tavily，`web_search.provider: deepseek` 时走 DeepSeek Search API）→ 结果以统一格式以 `role=tool` 回填 → 模型基于结果作答并标注来源，最多 3 轮防死循环。联网路径（含云端 DeepSeek）不触发本地 `lms load/unload`；云端模型也不会进本地卸载集合。`plane-agent doctor` 的 `cloud_endpoint` 字段显示云端端点连通性（未配置为 `null`）。

- 工具调用能力取决于模型：`qwen3.5-4b-uncensored-hauhaucs-aggressive` 本地基准 6/6 稳定输出 `tool_calls`、拿到结果不编造；旧默认 `qwen/qwen3-8b` 仅 2/6；coder-7b（代码模型）不会用工具，所以只给调研路由开。
- 没有 key 或搜索失败时，工具返回明确的降级文本，模型会把事实列入「风险与不确定性」而不是编造。
- 搜索结果按长度截断，保护本地模型有限的上下文：单次回填上限 `web_search.max_chars=2000`、单次执行最多 `agent.max_tool_calls=4` 次调用（原 4000 / 6）。工具结果逐轮累积在同一段 messages 里，收紧这两项 + 把 `local_model.context_length` 提到 16384（8GB 卡真机加载验证通过），才能容纳 6000 预算。实测 prompt 峰值 4973，`4973+6000=10973 < 16384−1024`，留有余量。

## 本地后端：LM Studio 或 Ollama

两套后端都支持，聊天统一走 OpenAI 兼容 `/v1/chat/completions`，`local_model.provider` 只决定**加载/卸载/观测**走哪套原生 API。默认 `lmstudio`，向后兼容；切 Ollama 的最小改动：

```yaml
llm:
  base_url: "http://127.0.0.1:11434/v1"
  api_key: "ollama"
  default_model: "coder7b-local"      # 用 ollama list 里的 ID
local_model:
  provider: "ollama"
  # ollama_base_url 留空 = 从 llm.base_url 去掉 /v1 自动推导
```

- 调研/代码路由的模型名也要改成 Ollama 里的 ID（如 `hauhaucs-local` / `coder7b-local`），否则 doctor 会报不可用。
- 8GB 卡建议 Ollama 服务级设 `OLLAMA_MAX_LOADED_MODELS=1` / `OLLAMA_NUM_PARALLEL=1`（用户环境变量，重启生效），避免双模型挤爆显存。
- 工具调用依赖模型自带 function calling：Ollama 导入 GGUF 时要确认 `ollama show` 有 `tools` 字段；部分 GGUF 自带恒等模板会把工具调用输出为裸 JSON，需在 Modelfile 里写显式 ChatML + 工具模板。
- 真机双跑证据与回滚备份见 [`docs/P3-Ollama真机双跑验收记录.md`](docs/P3-Ollama真机双跑验收记录.md)。

## 秒级唤醒与看板自动刷新（可选）

默认行为是纯轮询：worker 每 2 分钟拉一轮，看板手动刷新。想更跟手，可以打开下面两样，它们互不依赖、可只用其一。

### 1. Webhook 接收器：工单变动秒级唤醒

`webhook.enabled: true` 后，`watch` 进程内嵌一个 HTTP 服务（默认 8765 端口），提供两个端点：

- `POST /webhook`：Plane 工单变动时回调。HMAC-SHA256 裸 hex 验签（`PLANE_WEBHOOK_SECRET`）、raw body 校验、1MB 体积限制、SQLite 去重（WAL + 7 天 TTL）。收到即提前 tick 一轮 `run_once`，不替代轮询——`wakeup()` 对所有事件一视同仁，过滤只发生在前端看板刷新。
- `GET /events`：SSE 推流，给浏览器油猴脚本发"数据变了"的结构化信号。token 走 `X-SSE-Token` 请求头，Origin 白名单校验，不放 URL（防泄露）。

在 Plane 里建 webhook：URL 填 `http://<宿主LAN-IP>:8765/webhook`，secret 与配置里的 `PLANE_WEBHOOK_SECRET` 一致，事件选 issue 相关。注意 `webhook.bind` 必须绑宿主 LAN IP 而非 `127.0.0.1`——Plane 容器经 `host.docker.internal` 到达的是宿主 LAN IP，绑回环收不到回调。

### 2. 油猴脚本：看板只在"该刷"时刷

脚本在 [`scripts/userscript/plane-autorefresh.user.js`](scripts/userscript/plane-autorefresh.user.js)（v0.10-state-sig），装到油猴/篡改猴后，**刷新必须同时过三闸 + 状态判据**：

| 闸 | 判据 | 不满足时 |
| --- | --- | --- |
| 操作者闸 | SSE 帧里的 `actor` 不等于当前登录用户（`/api/users/me/` 取 ID 并缓存） | 自己改的 → 不刷；拿不到 actor/me → 保守不刷 |
| 静默闸 | 连续 30 秒无键鼠操作（`keydown/input/pointerdown/scroll/focusin` 计时） | 忙时事件**入队延后不丢弃**，5 分钟兜底丢弃 |
| 相关性闸 | SSE 帧里的 `project` 与当前 URL 的 project UUID 一致 | 别的项目的变动 → 不刷；判不出 → 保守不刷 |
| 状态判据 | `computeStateSig()` 只取工单集合 + 每单 `state`，按 id 排序；**不含 `updated_at`** | 评论/改描述/改字段只动 `updated_at` → 不刷；只有 state 或集合变化才刷 |

刷新前还有 TOCTOU 二次检查 + 签名复核（数据相对上次刷新没变则不刷）+ 5 秒冷却，多个事件合并成一次刷新。SSE 断线后自动回退轮询（25 秒一轮），走同一套闸门。

**用户侧一次性配置**（浏览器控制台，token 只存 localStorage，脚本内无明文）：

```js
localStorage.setItem('plane-autorefresh:sse-token', '<你的 SSE token>');
localStorage.setItem('plane-autorefresh:sse-url', 'http://<宿主LAN-IP>:8765/events');
```

没配 token 时 SSE 连不上，会回退纯轮询；换账号/清 cookie 后需清 `plane-autorefresh:me-id` 让操作者闸重新取 ID。若浏览器还装着旧脚本（只认 `changed` 行、无三闸、或签名含 `updated_at`），会恢复"频繁刷新"问题，必须更新到 v0.10。

设计取舍与验收口径见 [`docs/看板刷新三闸验收记录.md`](docs/看板刷新三闸验收记录.md)。脚本行为测试（含端到端时序与变异体对照）：`node tests/userscript_three_gates.test.js`。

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

Plane 侧状态是权威，本地 `state/agent.db` 只是去重与历史记录。领取工单时 PATCH 状态到 `AI Developing`，Plane 会写入 `updated_at` 作为租约起点；执行期间 worker 只发/改进度评论（不动 issue），完成才 PATCH 到 `Human Review` 刷新时间戳。

- 如果 worker 崩溃/被强杀，工单会卡在 `AI Developing`。下一轮轮询发现它停留超过 `lease_timeout_minutes` 且没回填，就发一条说明评论、退回 `Ready for AI`（闸门关闭时为 Backlog）、清掉本地去重标记，**下一轮轮询直接重领执行，不用人工拖**。
- 停在 `Human Review` 的工单不会被误判为崩溃——租约只认 `AI Developing` 状态名。
- 本地 `done` 标记只在可领取阶段防止「用户没改过的需求重复跑」；它不阻塞租约自愈——崩溃时它本就来不及写。
- 用户手动改了工单描述/状态（`updated_at` 漂移），也会触发重跑，不需要重新指派。

调参建议：`lease_timeout_minutes` 要大于「模型冷启动 + 单次最长执行」的时间。8GB 显存换载约 40 秒、调研任务一轮工具调用约 30 秒，默认 30 分钟足够宽松；若你跑长脚本，按最坏情况调大。

## 已知限制与打磨项

- **Plane CE 无插件体系**，本框架通过 REST API v1 集成，无法作为 Plane 内嵌插件。
- `md_to_html` 对数字编号列表、紧凑标题渲染不全，报告在 Plane 里可能显示偏平（L2 打磨项）。
- 联网搜索依赖 Tavily（免费额度 1000 次/月）；无 key 时调研任务退回「基于既有知识加工 + 标注待核实」。
- Plane v1 的 `issue.labels` 返回标签 id 字符串列表，路由通过项目 labels 接口做 id→name 映射（已处理）。
- **Triage 分诊默认关闭**：`agent.triage_enabled=false`。打开后先观察几天"只出建议"的判断质量，再决定是否让它写 priority/labels；查重是 `difflib` 模糊匹配，不是语义向量。查重会对全项目工单逐一比对，个人自用（个位数工单）无感；工单多到上百后若变慢，可在 `find_duplicate` 里加标题粗筛。
- **Plane CE 没有原生"任务完成弹窗"**：只有应用内铃铛红点（需打开 Plane 点开看），本包不提供桌面/网页弹窗。
- **webhook 默认关闭，纯轮询兜底**：不配 webhook 时 worker 靠 `watch` 常驻每 2 分钟拉一轮，工单从建好到被领取最多等一个轮询周期。打开 webhook 需把接收器绑到宿主 LAN IP（Plane 容器经 `host.docker.internal` 访问），并确保宿主与 Plane 容器网络可达。
- **看板刷新三闸的浏览器真机未验**：代码层与端到端时序测试通过，但"编辑时零刷新/静默后刷一次/别人改才刷"这类体感必须在带油猴的真实浏览器里人工确认；本仓库不提供浏览器自动化验收。

## 支持的 Plane 版本

- CE v1.5.x（REST API `/api/v1`）
