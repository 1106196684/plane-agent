# GATE 批交付说明（v0.14.0）

> 基线 HEAD `9f50913`（v0.13.0）→ 本批 commit hash = c2b9f5b。
> 依据：产品会话《plane-agent 闸门与可观测性批（GATE）正式需求清单》。

## 1. 三条用户决策的落点

| 用户决策 | 落地文件 | 参数/位置 |
| --- | --- | --- |
| RAM 门槛 1024MB（1G），不是 2048/4096 | `plane_agent/core/config.py` `_default_cfg()` + `config.json` `agent.resource_gate` | `min_free_ram_mb: 1024` |
| 显存不够模型开销时不加载模型，把显存让给游戏 | `plane_agent/core/resources.py` `vram_can_load()` + `worker.py` `_ensure_model()` / `_assert_vram_for_issue()` | `min_free_vram_mb: 5120` |
| 空闲即卸载，加载耗时可接受，省电优先 | `config.py` + `config.json` `local_model.idle_unload` + `worker.py` `_maybe_idle_unload()` | `idle_seconds: 60` |

另两项推荐值（清单列为待决策，用户未回按推荐执行并标注）：
- `min_free_vram_mb = 5120`：权重 4270MB + 上下文 KV cache 约 512MB + 安全余量约 338MB。判据是「加载后仍留得下上下文和工作空间」的总余量，不是单纯权重。
- `idle_seconds = 60`：足够防抖，同时满足省电优先。

## 2. VRAM 判据为何从 evaluate_gate 移到 _ensure_model

旧版在 `resources.evaluate_gate` 每轮 run 开头判 VRAM，此时 agent 模型可能仍因 keep_alive 加载着，读到的是**被自己占用后**的显存余量——据此决定「要不要加载」是错的时机。

GATE-2a 把判据移到 `worker._ensure_model` 调 `gateway.ensure_model` **之前**：
- 此刻模型按「空闲即卸」策略已卸载，裸 `vram_free` 即真实余量；
- 不需要「加回自身占用」的补偿计算（旧补丁在错误时机下的绕路，已删除）；
- 显存不足直接抛 `ModelDeferred`，四处调用点统一在 `run_once` 收口为整轮后置，不写任何 Plane 字段、不写失败标记、不重置空闲卸载计时。

门槛口径：5120MB = 权重 + 上下文 + 余量。用户举例「剩 4G、模型 3.6G，加载后剩 0.4G 撑不住上下文」→ 4096 < 5120 → 后置，不让游戏卡。

## 3. 卸载触发条件三分

| 触发 | 行为 | 理由 |
| --- | --- | --- |
| `vram_low` | 卸载让路 | 把显存给游戏 |
| `ram_low` | 不卸载 | 模型占显存不占内存，卸了内存一点不增加 |
| 空闲 60s | 卸载省电 | 用户明确加载时间可接受 |

## 4. 门禁与测试

九步门禁全绿：93 AST / 459 单测 / 20 评测 / 9 prompt / diff 干净 / 凭据 0。
新增 GATE 专项测试覆盖：加载前判据、后置零 Plane 写入、云端模型免判、变异体对照、鉴权三态、卸载按 reason 区分。

## 5. 部署注意（必读）

**配置变更需重启 watch 进程才生效**——`config.json` 只在进程启动时读取。改完本批配置后必须重启 watch，否则仍按旧的 4096/2048/60/300 运行。

config.json 已备份到 `state/config.bak/config.json.bak-GATE-<timestamp>`。

## 6. 验收边界

- **代码层已验证**：门禁全绿、专项测试通过、变异体对照有效。
- **待用户真机确认**：Plane 启动后验健康四态（空闲/Plane 不可达/鉴权失败/RAM 不足）、看板刷新 8 条、状态流转端到端。不得合并声明「全过」。
- **本批未做**：失败评论清理/标注、失败回滚目标、SSE token 轮换、手机 SSE。前两项用户已拍板方向（标注已解决 / 停 Clarifying），但属状态流转改造，另出正式需求单；后两项用户明确本期不做。

## 7. 暴露面变更

- `webhook.bind` 从 `0.0.0.0` 收窄到 `127.0.0.1`：仅本机浏览器可用 SSE，手机/iPad 不在本期范围。
- `webhook.allowed_origins` 显式写 `http://localhost:8080` 与 `http://192.168.31.13:8080`。
- `cli.py` 新增 `status` 子命令：`python -m plane_agent.cli status`，三行内看状态、原因、关键数字。
