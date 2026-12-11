# L2 DoD 生成器 + 证据核验器 —— 设计说明

> 状态：实验特性，默认关闭（`agent.dod_enabled: false`）。本文件只描述本切片，不改既有执行语义。

## 1. 定位与边界

plane-agent 的角色是「承诺的管理者」：只定义承诺（DoD）、核验承诺（证据 → 结论），
不写正文制品、不替人签字。本切片只服务 Ready for AI 与 Human Review 两个收口点。
关闭开关时，`run_once` 完全走旧路径，行为与改动前逐字一致。

## 2. 状态机挂接点（只按状态名判定，不改状态语义）

`worker.run_once()` 在 `needs_human` 处理之后、终态/租约/人工闸门判定之前，插入两个分支：

| 当前状态 | 分支 | 动作 | 状态结果 |
|---|---|---|---|
| `Ready for AI` | `run_dod_define` | 信息够 → 写 DoD 评论；不执行正文 | 保持 `Ready for AI`（外部执行方接手） |
| `Ready for AI` | `run_dod_define` | 信息不足 → 列具体缺口 | 复用 `triage_clarifying` 真值表行 → `Clarifying` |
| `Human Review` | `run_dod_verify` | 按 DoD 逐条核验证据 | 通过 → 保持 `Human Review` 等人工签 |
| `Human Review` | `run_dod_verify` | 缺证据 | 复用 `verification_failed` 真值表行 → retry 目标（gate=True 为 `Ready for AI`） |

- 不新增状态、不新增真值表事件：澄清复用 `EVENT_TRIAGE_CLARIFY`，退回复用
  `EVENT_VERIFY_FAILED`，R2「状态决策单一纯函数」不被绕过。
- 所有状态写入仍经 `Worker._write_state()`（outbox + 回读校验）；新增可选
  `key_suffix`，让同一工单可反复澄清/退回而不撞同一幂等键。
- 永不写 `Done`：通过只发「通过（待人工签字）」结论。

## 3. 数据存哪

- **唯一可编辑事实源：工单评论**。DoD 写入一条带 `<!--plane-agent-dod:v1-->` 标记的
  评论，人工可直接在 Plane 编辑；每轮重新读取、解析，所以改完立即生效，无需重启。
- **本地 sqlite `dod` 表**（`state.py`）：只存快照（items/gaps/status/source）、核验
  幂等水位（verify_sig/last_result/last_missing）与轮次计数。进程重启可从评论恢复。
- 核验结论写入带 `<!--plane-agent-dod-verdict:v1-->` 标记的评论；核验时把 DoD 与
  结论评论排除出证据池，避免「证据：」字样自证。

## 4. 规则校验在哪（确定性，非 prompt）

全部在 `plane_agent/core/dod.py`，纯函数、不调 Plane/LLM：

- `is_observable(item)`：evidence 必须命中可观察材料白名单（URL / 文件名 / 链接 /
  附件 / 截图 / 命令输出 / 日志 / 返回码 / 清单 / diff…）；text 不得含「体验良好」
  「功能完善」「稳定可靠」等空洞词（否定语境除外）。**不可观察的候选不得输出**。
- `filter_candidates(...)`：逐条过滤 + 去重；保证 ≥`dod_min_items`、≤`dod_max_items`、
  至少 1 条 boundary。
- `assess_gaps(issue)`：按「目标用户/场景、交付物形态、验收口径、范围边界、参考素材」
  五个槽位返回**具体**缺口；缺口 ≥2 才转 Clarifying，不写笼统的「信息不足」。
- `verify_items(items, evidence)`：逐条 fail-closed 匹配；显式 `DoD N：…` > 具体材料
  出现 > 关键词重合。缺失返回 `[(编号, 条目)]`，结论按编号回落。
- 模型只经 `generate(use_model=True)` 出候选 JSON，随后一律过上述规则；模型不可用
  或输出非法时，规则候选保底，不阻断。

## 5. 验收标准对应证据

| # | 证据 |
|---|---|
| 1 | `test_dod_worker.test_complete_issue_gets_observable_dod`：≥3 条、全可观察、带证据、含 boundary |
| 2 | `test_dod_worker.test_one_sentence_issue_goes_clarifying_with_specific_gaps`：无 DoD、`Clarifying`、≥2 项具体缺口 |
| 3 | `test_dod_worker.test_missing_one_item_rejects_with_exact_reference`：退回且理由含「第 3 条」 |
| 4 | `test_dod_worker.test_human_edited_dod_takes_effect_without_restart`：同进程改 DoD 后按新条目核验 |
| 5 | `test_dod_rules.TestObservableRule`：正例/反例 + `filter_candidates` 丢弃空洞条目 |
| 6 | `test_dod_worker.TestSwitchOff`：开/关同一输入对比；全量既有测试仍通过 |

## 6. 如何回滚

- **一键关**：`agent.dod_enabled: false`（默认值）。两条分支整块跳过；不写 DoD/结论、
  不改状态；`dod` 表只增不读，不影响旧路径。
- **代码级回滚**：`run_once` 的 DoD 分支是独立 `if` 块，删除即恢复原流程；
  `state.py` 的新表为 `CREATE TABLE IF NOT EXISTS`，旧库升级无感。
- **清理**：可手动删除工单上的 DoD/核验评论；本地 `dod` 表可整表清空，不影响
  issues/runs/outbox。

## 7. 已知边界（本切片不做）

- 不生成正文制品、不做自动执行；`Ready for AI` 的定义阶段不调用执行器。
- 证据匹配是规则启发式：无编号时可能漏判/误判；建议执行方用 `DoD N：<材料>` 交证据。
- 不做附件 API（Plane CE 无通用附件接口），证据只从评论正文读取。
- `dod_use_model: true` 需要本地/云端模型可用；不可用时自动退规则候选。
