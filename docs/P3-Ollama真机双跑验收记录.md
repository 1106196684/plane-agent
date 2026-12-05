# P3 · Ollama 迁移真机双跑验收记录

日期：2026-12-05
范围：按资料库《plane-agent：LM Studio → Ollama 迁移方案》执行 P3 真机验收；在 P0/P1/P2 已完成基础上，切换配置、重启 Ollama、真实 Plane 工单端到端、LM Studio 同题对比、旧功能回归。

## 1. 验收结论

**通过。** Ollama provider 下完整业务链已跑通：webhook 唤醒 → watch 领取 → 状态闸门 → 模型加载 → 工具调用/结论 → 评论写回 → `Human Review`。LM Studio 对比跑与 DeepSeek 云端路径未退化，webhook 去重与 SSE 推送通过。

最终配置保留在 **Ollama**：

- `local_model.provider: ollama`
- `local_model.ollama_base_url: http://127.0.0.1:11434`
- `llm.base_url: http://127.0.0.1:11434/v1`
- `llm.default_model: coder7b-local`
- 调研路由：`hauhaucs-local`
- 代码路由：`coder7b-local`

回滚配置备份：`state/p3-backups/config.json.before-ollama-20261205-123233`。

## 2. 备份与切换

| 项目 | 结果 |
|---|---|
| 原配置备份 | `state/p3-backups/config.json.before-ollama-20261205-123233` |
| Ollama 验收态配置备份 | `state/p3-backups/config.json.ollama-validated-20261205-123734` |
| 切换前状态记录 | `state/p3-backups/preflight-20261205.json` |
| watch 处理 | 切换前 `Stop-ScheduledTask Plane Agent Watch`，确认无 `pythonw.exe watch_run.py` 残留；切换后重新启动 |
| Ollama 并发参数 | `OLLAMA_MAX_LOADED_MODELS=1`、`OLLAMA_NUM_PARALLEL=1` 随服务进程启动 |
| 端点验证 | `/api/tags`、`/v1/models` 均返回 `coder7b-local:latest`、`hauhaucs-local:latest` |

切换过程中发现一处兼容性问题：Ollama `/v1/models` 返回带 `:latest` 的模型 ID，而配置使用裸名，导致 doctor 误报 `model_available=false`。已在共享层新增 `normalize_model_id` / `same_model_id`，doctor 与 Ollama 网关统一按“裸名 == `:latest`”处理，避免逐处补丁。

## 3. 真实工单端到端

### 3.1 Ollama 调研路由 + 工具调用

| 项 | 值 |
|---|---|
| 工单 | GROWTH-29 `[P3验收] Ollama 工具调用与状态回填` |
| issue_id | `bbda8c15-1b55-4b49-af48-935324379013` |
| 路由 | `调研` 标签 → `hauhaucs-local`，`prompt=research` |
| 触发 | 创建即 `Ready for AI`，webhook 事件 `issue` 分发 |
| 状态流转 | `Ready for AI` → `AI Developing` → `Human Review` |
| 工具 | `web_search({'query': 'Plane project management official website'})`，1 轮工具循环 |
| 耗时 | 22s（12:35:57 → 12:36:19） |
| 结论 | 正确说明 Plane 是开源项目管理平台，并给出 `https://plane.so`、`https://github.com/makeplane/plane` |
| 状态回填 | `patch_issue` 入 outbox，`Human Review` 成功 |

证据：`state/watch.log` 805–827 行；run `#30` 事件 `prompt/conclusion/verify` 均 `status=ok`。

### 3.2 LM Studio 同题对比跑

| 项 | 值 |
|---|---|
| 同一工单 | GROWTH-29 重置回 `Ready for AI` 后重跑 |
| 模型 | `qwen3.5-4b-uncensored-hauhaucs-aggressive` |
| 生命周期 | `lms load --gpu max --parallel 1 --ttl 28800` |
| 工具 | `web_search`，1 轮工具循环 |
| 耗时 | 25s（12:37:47 → 12:38:13） |
| 结论 | 与 Ollama 跑同向，均给出 Plane 官方站与 GitHub 来源 |
| 旧模型卸载 | watch 日志记录 `定向卸载 ... (match=exact)` |

证据：`state/watch.log` 830–858 行；run `#31` 状态 ok。

### 3.3 Ollama 默认代码路由

| 项 | 值 |
|---|---|
| 工单 | GROWTH-30 `[P3验收] Ollama 默认代码路由` |
| issue_id | `de782a9d-cb79-4b19-9855-b5dac196ed66` |
| 路由 | 无标签 → 默认 `coder7b-local` |
| 资源闸门 | 前 30s `free_not_sustained`，随后 `free_sustained` 放行 |
| 状态流转 | `Ready for AI` → `AI Developing` → `Human Review` |
| 耗时 | 6s（12:39:33 → 12:39:40） |
| 结论 | 正确说明 list 可变、tuple 不可变；未调用工具 |
| 显存 | coder 加载后约 6068/8188 MB；`unload` 后 `ollama ps` 为空 |

证据：`state/watch.log` 859–885 行；run `#32` 状态 ok。

## 4. 旧功能回归

| 功能 | 结果 | 证据 |
|---|---|---|
| webhook 真实投递 | 通过 | 真实 Plane 状态/评论变更持续触发 `webhook 事件 ... 已分发` |
| webhook 签名 | 通过 | 裸 hex HMAC 手动投递返回 200 |
| webhook 去重 | 通过 | 同一 payload 二次投递返回 200，日志 `重复投递，忽略` |
| SSE 刷新 | 通过 | `X-SSE-Token` + 合法 Origin 返回 200；webhook 后收到 `data: changed` |
| DeepSeek 云端路径 | 通过 | doctor 可达/模型在列/key 已配置；直连 `deepseek-flash` 返回 `OK` |
| CLI unload | 通过 | Ollama 定向卸载 `coder7b-local:latest`，`ollama ps` 为空 |
| 资源闸门 | 通过 | 低空闲时 `free_not_sustained` 正确延迟，空闲满足后放行 |
| 日志脱敏 | 通过 | 凭据扫描 0 命中；报告与日志未回显 token |

## 5. 代码改动（P3 期间）

- `plane_agent/models/gateway_common.py`：新增 `normalize_model_id` / `same_model_id`。
- `plane_agent/models/gateway.py`：导出新别名比较函数。
- `plane_agent/models/gateway_ollama.py`：`ensure_model` 与定向卸载改用统一别名比较。
- `plane_agent/cli.py`：`_probe_llm` 使用统一别名比较，修复 `:latest` 误报。
- `tests/test_gateway_ollama.py`、`tests/test_cli_observability.py`：新增别名归一化与 doctor 可用性测试。

## 6. 门禁

`python scripts/check_all.py` 全绿：

- AST：91 files parsed
- 单测：430 tests OK
- 评测：20/20
- Prompt 卫生：9 tests
- `git diff --check`：no output
- 凭据扫描：91 files scanned, 0 hits

## 7. 状态与回滚

- 当前 `config.json` 为 Ollama 验收态；watch 计划任务运行中。
- 当前 Ollama 服务由本会话后台 `ollama serve` 保证；用户级并发参数已设置。若长期运行，建议以本机 Ollama 常驻方式启动。
- 回滚：`cp state/p3-backups/config.json.before-ollama-20261205-123233 config.json`，然后重启 watch；原 LM Studio 模型与 Ollama 导入模型均未删除。
- 本轮 **未 commit、未 push**。
