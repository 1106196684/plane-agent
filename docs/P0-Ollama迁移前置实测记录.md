# P0 · Ollama 迁移前置实测记录

日期：2026-12-05 · 会话边界：执行会话（P0+P1+P2，P3 真机验收未做）

## 结论

P0 **通过**，可以进入代码阶段。两个目标 GGUF 已导入 Ollama，`ollama show` 均声明 `tools`，且在 **OpenAI 兼容端点**上跑通了真实两轮工具调用；`reasoning_effort:"none"` 未出现 reasoning 泄漏。8GB 显存并发参数已写入用户级环境变量（需重启 Ollama 生效）。

## 环境事实

| 项 | 实测 |
|---|---|
| Ollama 版本 | `0.40.21`，服务监听 `127.0.0.1:11434` |
| 导入前模型 | 仅 `kaelri/hy-mt2:1.8b-q8_0`（翻译模型），`ollama ps` 空 |
| 目标 GGUF | coder 7B Q4_K_M（文件名结尾有一个空格）、hauhaucs 4B Q8_0，均存在 |
| 导入后 | `coder7b-local:latest` 4.7GB、`hauhaucs-local:latest` 4.5GB |

## 导入与模板

Modelfile 写在 gitignored 的 `state/ollama/`，避免把本机绝对路径写进仓库：

- `coder7b-local.Modelfile`：`FROM` 精确指向带尾随空格的 GGUF；`PARAMETER num_ctx 16384`；显式 ChatML + 工具模板。
- `hauhaucs-local.Modelfile`：`FROM` 指向 Q8_0 GGUF；`PARAMETER num_ctx 16384`；沿用 GGUF 自带模板。

**关键坑**：coder 7B 的 GGUF 自带模板是 `{{ .Prompt }}`（恒等），首次导入后虽然 `ollama show` 声明 `tools`，模型却把工具调用输出成裸 JSON 文本或 ```json 代码块，兼容端点无法解析成 `tool_calls`。改为显式 ChatML 模板（工具定义放 system、工具结果放 `<tool_response>`、调用只输出 JSON 且无其它文本）后，工具循环正常。hauhaucs 4B 用原模板即通过，无需改动。

`ollama show` 最终能力：

- `coder7b-local`：`completion` + `tools`，`num_ctx=16384`
- `hauhaucs-local`：`completion` + `tools` + `thinking`，`num_ctx=16384`

## 工具调用与思考开关实测

用 `POST /v1/chat/completions`，带一个真实的 `web_search` tool schema，两轮对话：

1. 第一轮要求先搜索天气 → 检查 `choices[0].message.tool_calls` 非空、参数含 `query`；
2. 回填 `tool_call_id` + 工具结果 → 检查第二轮有正文、无 `tool_calls` 循环。

| 模型 | 第一轮 tool_calls | 参数正确 | 第二轮正文 | reasoning 泄漏 |
|---|---|---|---|---|
| coder7b-local | 1 | 是 | 「北京今天多云，局部有阵雨，建议带伞。」 | 否 |
| hauhaucs-local | 1 | 是 | 「北京今天多云且局部有阵雨，建议带伞。」 | 否 |

两轮请求均带 `reasoning_effort:"none"`；hauhaucs 是 thinking 模型，正文未见 `<think>` / reasoning 段落。

## 显存与并发

- 探测期间 `ollama ps` 同时只出现 1 个 agent 模型；测试结束后显式 `keep_alive:0` 卸载，`ollama ps` 回到空。
- 已设置用户级环境变量：`OLLAMA_MAX_LOADED_MODELS=1`、`OLLAMA_NUM_PARALLEL=1`，并回读确认。
- **生效前提**：Ollama 服务需重启；本会话未重启 Ollama，避免打断当前服务。配置里 `num_ctx 16384` 固化在 Modelfile，改 yaml 不会实时生效。

## 未覆盖

- P3 真机工单验收（领取 → 状态回填 → 来源链接 → 看板刷新）未执行；`config.json` 未切换到 ollama provider，当前运行行为仍为 LM Studio。
- GGUF 元数据未自写解析器读取；能力判断以 `ollama show` + 真实工具调用为准。
