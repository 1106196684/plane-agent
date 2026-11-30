# 变更说明

## v0.1.0-alpha · 2026-11-30

首个可发布版本。面向 Plane 社区版（CE v1.5.x）的自托管 AI 员工框架——安装一个 agent，让它领取指派给自己的工单、按标签路由模型、回填状态、实时更新进度、回复同事评论。

### 新增

- **可发布包骨架**：零第三方依赖（标准库 sqlite3 / json，YAML 可选），Plane API 全部收敛到 `adapter/plane.py`，版本隔离标注 CE v1.5.x。
- **Executor 插件接口**：`base.py` 抽象基类 + `llm` / `command` / `demo` 三种执行器，新增任务能力不改主程序。
- **标签路由**：`调研` → `qwen/qwen3-8b` + research 模板（关思考）；`代码` → `qwen2.5-coder-7b`；无标签 → 默认模型。规则写在 `config`，不改代码即可扩展。
- **模型网关**：LM Studio 按需加载、加载前自动卸载旧模型（8GB 显存单模型驻留）、`--parallel 1`、TTL 自动弹出、云端回退预留。
- **完整工单链路**：领取 → 单条实时进度评论 → Todo/In Progress/Done 状态流转 → 结果回填 → 评论回复。
- **四道质量守卫**：空/过短描述不领单、无实质产出不标完成、空 content / 截断自动重试、`seen_updated_at` 防重跑。
- **sqlite 执行历史**：记录每次执行的模型 / 模板 / 耗时 / 输出长度，支撑排障与 ROI 评估。
- **配置拆分**：`config.example.yaml` 公开模板，真实密钥走环境变量注入；`config.json` 已 `.gitignore` 排除。

### 修复

| 问题 | 根因 | 处理 |
|---|---|---|
| 标签路由失效 | Plane v1 的 `issue.labels` 返回 **id 字符串列表**（非对象列表），原逻辑只认 `{name}` | 改为 id→name 映射，worker 拉取项目 labels 接口构建缓存 |
| 显存溢出 | `lms load` 不自动卸载旧模型，qwen3-8b(5.03GB) + coder-7b(4.68GB) = 9.71GB 超 8GB | 加载目标模型前先 `lms unload --all` |
| 模型预检失效 | 全局只对默认模型 `ensure_model`，调研工单路由到未加载的 qwen3-8b 会失败 | 改为路由后按 `ctx.model` 实际加载 |
| 评论误回复 | 系统「🤖 已由…处理完毕」流水账被当成同事新消息 | 跳过以「🤖 已由」开头的评论 |
| prompt 找不到 | 传 `research` 不带 `.md` 后缀时找不到模板 | 加后缀兜底 |

### 验证

- 真实工单全链路跑通：普通任务（coder-7b，8.4s）、调研任务（qwen3-8b 冷启动 49.8s，research 模板产出三方案对比）。
- 缺信息守卫、标签路由单测、prompt 加载、sqlite 读写、`doctor` 自检（真实 Plane 连接）均通过。
- 15 个 Python 文件编译通过，零第三方依赖。

### 运维变更

- 旧 worker 的 Windows 计划任务 `Plane AI Agent 2min`（每 2 分钟）已**禁用**（非删除，可回退），新包正式接管，避免两个 worker 状态库独立导致重复处理工单。

### 已知限制

- 仅支持 Plane CE v1.5.x；社区版无插件体系，扩展走 REST API + Webhooks。
- 当前为轮询触发（L2 计划改为 webhook 事件驱动）。
- 8GB 显存下模型换载有约 40 秒冷启动代价。
- `md_to_html` 对数字编号列表 / 紧凑标题渲染不全，报告在 Plane 中显示偏平。
