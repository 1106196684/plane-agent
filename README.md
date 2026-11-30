# plane-agent

面向 Plane 社区版（Plane CE）的自托管 AI 员工框架。安装一个 agent，让它领取指派给自己的工单、按标签路由到本地或云端模型、回填状态、实时更新进度、并回复同事的评论。

> 状态：Alpha。当前支持 Plane CE v1.5.x（REST API v1）。

## 它做什么

- 领取指派给 bot 的工单，自动流转状态（Backlog → In Progress → Done）
- 按工单标签路由到不同模型 / prompt 模板（例如「调研」标签走通用模型，「代码」标签走 coder 模型）
- 用一条实时更新的进度评论汇报中间步骤，不刷屏
- 同事在评论区留言时自动回复（引用式，去重）
- 四道质量守卫：缺信息不领单、产出过短不标完成、结果被截断翻倍重试、思考型模型空正文报警

## 架构

```
plane_agent/
  adapter/plane.py     # 唯一接触 Plane API 的模块（版本隔离在这里）
  core/worker.py       # 轮询 / webhook 入口
  core/router.py       # 标签 → 模型 / prompt 路由
  core/state.py        # sqlite 状态库
  executors/base.py    # Executor 抽象基类 = 插件接口
  executors/llm.py     # OpenAI 兼容 /chat/completions
  executors/command.py # 跑本地命令
  executors/demo.py    # 验证链路
  models/gateway.py    # 模型加载策略 + 云端回退
  models/providers.py  # lmstudio / openai 兼容
  prompts/*.md         # 任务类型模板
```

## 快速开始

```bash
pip install -e .
cp config.example.yaml config.yaml
# 编辑 config.yaml，填入 Plane token、bot user_id、工作区 slug

plane-agent doctor     # 自检配置与连通性
plane-agent once       # 跑一轮
plane-agent watch      # 持续轮询
```

## 配置

密钥不写进仓库。`config.yaml` 是公开模板，真实密钥建议用环境变量注入（优先级高于文件）。

## 支持的 Plane 版本

- CE v1.5.x（REST API `/api/v1`）
