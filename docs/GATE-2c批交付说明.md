# GATE-2c 批交付说明（v0.14.1）

> 基线：`46b73bc`（v0.14.0 GATE 批 + token/鉴权头修复）→ 本批 commit hash = 83de5ad。
> 依据：产品会话《plane-agent 显存重复计算自锁修正批（GATE-2c）正式需求清单》。
> 语域：技术术语直述。

## 1. 根因与修正口径

**现象**：v0.14.0 上线后，coder7b 已加载（`model_load path=reply`），下一轮仍被 `model_deferred_vram`（裸 free 1447 < 5120）整轮后置，工单永远跑不完。

**根因**：GATE-2a 假设「加载前模型必未加载，裸 free 即真实余量」。多轮路径（reflection / reply / 同工单多轮）下模型仍 keep_alive，裸 free 已扣掉自身占用；判据再拿它当「剩余不足」，同一份显存被重复计算 → 自锁。

**统一判据**（加载前 / 加载后两个时机共用）：

```
net_free = vram_free_mb + agent_loaded_vram_mb
可加载 ⇔ net_free >= min_free_vram_mb
```

| 场景 | 裸 free | 自身占用 | net_free | 门槛 | 判定 |
|---|---|---|---|---|---|
| 已加载、游戏未抢（贪吃蛇） | 1447 | 5632 | 7079 | 5120 | 继续 ✅ |
| 已加载、游戏抢到临界 | 692 | 5632 | 6324 | 5120 | 继续 ✅ |
| 已加载、游戏抢过头 | 100 | 1000 | 1100 | 5120 | 后置 ✅ |
| 未加载、外部占用多 | 4096 | 0 | 4096 | 5120 | 后置（游戏保护保留）✅ |

## 2. 改动落点

| 项 | 文件 | 实现 |
|---|---|---|
| 判据函数 | `core/resources.py` `vram_can_load()` | 新增 `agent_loaded_vram_mb` 入参；返回三元组 `(can, required, net_free)`；默认 0 退化裸 free；fail-open 保留 |
| 网关接口 | `models/gateway_base.py` `ModelGateway` | 新增抽象方法 `loaded_agent_vram_mb(cfg) -> int` |
| Ollama 实现 | `models/gateway_ollama.py` | 复用 `_loaded_ps()` 解析 `/api/ps` 的 `size_vram`（字节→MB 向下取整），只累计 agent-owned；查询失败返回 0 |
| LMS 实现 | `models/gateway_lms.py` | 复用 `_PS_SIZE_RE` 解析 `lms ps` size token，只累计 agent-owned；失败返回 0。**LMS 真机未验**（本机 `lms ps` 退出码 1，无有效样本） |
| worker 收口 | `core/worker.py` | 新增 `_vram_decision(path, model, issue_id)` 作为唯一判据点；`_assert_vram_for_issue` / `_ensure_model` 都调它；事件 payload 补 `agent_loaded_vram_mb` / `net_free_mb`；`ModelDeferred` 携带对账字段 |
| 闸门开关 | `core/worker.py` | `_vram_decision` 尊重 `resource_gate.enabled=false`（评测 harness 关闸门时跳过显存采样，避免测试随开发机显存波动） |
| 规则文档 | `AGENTS.md:107` + 新增一行 | 「禁止加回自身占用」改为 net_free 口径，注明多轮假设失效 |
| 状态出口 | `cli.py` doctor/status | 显存行展示「裸显存 + agent 占用 = 净余量」；新增 `_safe_loaded_vram_mb()` 防御包装 |

## 3. 三项待决策（按推荐值执行）

| 决策项 | 采用 | 理由 |
|---|---|---|
| `min_free_vram_mb` | **维持 5120** | 本批只修自锁，门槛另议 |
| LMS 兼容范围 | **Ollama 为准，LMS 给实现标注未验** | 用户当前部署 Ollama |
| 事件字段命名 | **`net_free_mb` + `agent_loaded_vram_mb`** | 便于 trace 对账 |

## 4. 测试与门禁

- 新增 GATE-2c 专项测试 13 项：已加载不后置、游戏抢到临界仍继续、真不够仍后置、preflight 同口径、未加载退化裸 free、云端免判、占用查询失败降级、纯函数 net_free 公式、网关占用解析（Ollama/LMS）。
- 变异体对照 2 项实测：
  - 删掉加回逻辑（只用裸 free）→「已加载不后置」用例变红（复现自锁）；
  - 判据恒 True →「net=1100 仍后置」用例变红。
- 修复测试隔离缺陷：`test_model_load_event.py` 在 setUp 关资源闸门，避免依赖真机显存；doctor 加 `_safe_loaded_vram_mb` 防御 MagicMock 导致的 JSON 序列化失败。
- 九步门禁全绿：**475 单测 / 20 评测 / 9 prompt / AST / 版本 / 油猴双副本 / 外发边界 / diff / 凭据 0**。

## 5. 真机验证结果（2026-12-07）

- `status` 实测：`裸显存 1463MB + agent占用 5219MB = 净 6682MB`，net 6682 > 5120 → 判定放行，自锁判定逻辑在真机生效。
- 贪吃蛇工单端到端（工单跑完、trace 无 `model_deferred_vram`）待用户真机确认。

## 6. 待定项（本批不改）

1. **门槛与实测占用差距**：`min_free_vram_mb=5120` 是按 coder7b 权重估算，`/api/ps` 实测占用约 5220MB。裸 free 落在 5120~5220 区间时，加载前判据可能误判「可加载」而 OOM。是否上调另议。
2. **status 历史 defer 文案矛盾**：status 读到旧的 `model_deferred_vram` 事件时，第二行仍显示「显存不足，模型未加载」，但第三行净余量已放行——两行矛盾。属可观测性展示问题，不影响判定。→ **已由 v0.14.2（STATUS-1 批）修复**：三值同一次实时采样，defer 仅作 600s 内带时间的历史标注，不再混用口径。
3. **Plane 429 归类**：健康探测把 HTTP 429（限流）归入「Plane 不可达」，语义不准。另议。
4. **LMS 真机未验**：本机 `lms ps` 退出码 1，解析实现已给但无真实样本。

## 7. 部署注意

参数/代码变更后须**重启 watch 进程**才生效（`config.json` 与代码模块只在进程启动时加载）。本批只改代码与文档，未改 `config.json`，但新代码需重启才加载。

## 8. 验收边界

- **代码层已验证**：门禁全绿、专项测试、变异体对照、status 真机输出 net_free。
- **待用户真机确认**：贪吃蛇工单跑完、多轮连续不后置、游戏抢显存仍保护、已加载+游戏抢过头仍后置、status 三值对账。
- 结论按分支写，不合并声明「全过」。
