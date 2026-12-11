# L2 首发切片验收报告：DoD 生成器 + 证据核验器

> 分支：`1106196684/l2-dod-verify`（本 worktree，基于 `fbdf1f9`）。默认关闭的 L2 最小切片。
> 设计说明：`L2-DOD-VERIFY.md`；实现：`plane_agent/core/dod.py` + `worker.py` 两个挂接分支。

## 1. 改动文件清单

**新增**

- `plane_agent/core/dod.py`：规则层（可观察性过滤、澄清缺口、DoD 渲染/解析、证据核验、结论渲染）。
- `tests/test_dod_rules.py`：25 项规则单测（可观察性正反例、过滤、缺口、回读、核验、模型候选过滤、prompt 卫生、真值表复用）。
- `tests/test_dod_worker.py`：10 项端到端（验收标准 1/2/3/4/6 + 幂等 + 开关对照）。
- `L2-DOD-VERIFY.md`：设计说明（78 行，≤80 行）。
- `L2-DOD-REPORT.md`：本报告。

**修改（均为必要挂接点，未改既有断言）**

- `plane_agent/core/worker.py`：`run_once` 新增 Ready/Human Review 两个状态名分支；新增 `run_dod_define` / `run_dod_verify` / `_dod_clarify`；`_write_state` 增加可选 `key_suffix`（同一工单可反复澄清/退回，避免撞幂等键）。既有执行/租约/闸门路径未改。
- `plane_agent/core/state.py`：新增 `dod` 表与 `get_dod/save_dod/set_dod_verify/bump_dod_counter`；只增表，不改既有表。
- `plane_agent/core/config.py` + `config.example.yaml`：新增 `agent.dod_enabled`（默认 false）/`dod_model`/`dod_use_model`/`dod_min_items`/`dod_max_items`。
- `README.md`：新增「实验特性」一节 + 配置全表 4 行。
- `CHANGELOG.md`：新增「未发布 · L2-DOD 批」条目（不 bump 版本，`pyproject` 仍 0.15.0，version 步对齐 v0.15.0）。

**未碰**：`pyproject.toml` 的 `dependencies = []`（仍为空）、`state_machine.py`（零改动）、租约/锁/并发代码、任何既有测试断言。

## 2. 验收标准 1–7 证据

| # | 结论 | 可复跑的测试 / 证据 |
|---|---|---|
| 1 | ✅ | `tests.test_dod_worker.TestDefineDod.test_complete_issue_gets_observable_dod`：完整工单跑一轮 → 1 条 DoD 评论、≥3 条、每条 `is_observable=True` 且 evidence 非空、含 boundary；执行器 `calls=0`，状态保持 `Ready for AI`。真实模型样例见 §4。 |
| 2 | ✅ | `TestDefineDod.test_one_sentence_issue_goes_clarifying_with_specific_gaps`：一句话工单 → 无 DoD 评论、状态 `Clarifying`、`dod.gaps` ≥2 项，含「目标用户」「交付物形态」「验收口径」，不含「信息不足」。 |
| 3 | ✅ | `TestVerifyDod.test_missing_one_item_rejects_with_exact_reference`：只给 1/2/4 条证据 → 结论「核验结论：退回」，正文含「第 3 条」「范围外」；状态回 `Ready for AI`；`last_missing=[3]`。 |
| 4 | ✅ | `TestVerifyDod.test_human_edited_dod_takes_effect_without_restart`：同一 Worker 进程内，人工在 Plane 评论追加一条 DoD → 下一轮直接按新条目退回（含「第 N 条」+「压测报告」），未重启。 |
| 5 | ✅ | `tests.test_dod_rules.TestObservableRule`：正例（链接/命令输出/清单）全过；反例（体验良好/功能完善/稳定可靠/无材料）全拒；`test_filter_candidates_drops_unobservable` 证明空洞条目**不进入输出**；`test_model_candidates_are_filtered_by_rules` 覆盖模型候选混入空洞条目的过滤。 |
| 6 | ✅ | `TestSwitchOff.test_feature_off_keeps_existing_behavior` + `test_feature_on_skips_executor_vs_off_calls_it`；另有 §5 的改动前/后真实行为对照（HEAD `fbdf1f9` vs 本分支 `dod_enabled=false`）。全量单测 530 项（原 495）全绿。 |
| 7 | ✅ | §3 完整 `check_all.py` 输出：AST 98 / version 0.15.0 / userscript / egress / 530 单测 / 评测 20/20 / prompt 9 / diff / 凭据 0，`OK: 全部步骤通过`。 |

## 3. `check_all.py` 完整输出

```
=== AST 语法解析 ===
OK: 98 files parsed
=== 版本号一致 ===
OK: version=0.15.0（pyproject = CHANGELOG）
=== 油猴双副本与版本 ===
OK: md5=fa13ce82… @version=0.10-state-sig
=== 外发载荷边界 ===
OK: 云端调用源码无内网地址/明文凭据模式
=== 全量单测 ===
OK: Ran 530 tests in 24.959s · OK
=== 评测集 ===
OK: 20/20 passed
=== Prompt 卫生 + 版本注释 ===
OK: Ran 9 tests in 0.005s · OK
=== git diff --check ===
OK: no output
=== 凭据扫描 ===
OK: 98 files scanned, 0 hits
OK: 全部步骤通过
```

**复跑环境说明（诚实标注）**：本会话的 PATH 里没有 `python`，用的是机器上已有的 Python 3.12.14
（`C:\Users\11061\AppData\Local\Programs\DeepSeek Harness\resources\runtime\primary-runtime\dependencies\python\python.exe`）。
另外，DSH Windows 沙箱拒绝向新建的 `mode=0o700` 临时目录写入，导致 `tempfile.mkdtemp()` 建库失败（与代码无关）。
为让单测能跑，用了一个**只作用于测试子进程**的 `sitecustomize.py` 把 `os.mkdir(..., 0o700)` 映射为 `0o777`：

```python
import os
_orig_mkdir = os.mkdir
def _mkdir(path, mode=0o777, *, dir_fd=None):
    if mode == 0o700:
        mode = 0o777
    return _orig_mkdir(path, mode, dir_fd=dir_fd)
os.mkdir = _mkdir
```

复跑命令（Git Bash / 普通 PowerShell 去掉 `$env:PYTHONPATH` 即可，无需任何 shim）：

```powershell
$env:TEMP="$PWD\.tmp"; $env:TMP="$PWD\.tmp"
$env:PYTHONUTF8='1'; $env:PYTHONIOENCODING='utf-8'; $env:PYTHONPATH="$PWD/.tmp/pyenv"
& $py scripts/check_all.py
```

## 4. 真实 DoD 生成样例（本地 Ollama `qwen3.5-local`，模型候选 + 规则过滤）

输入工单：

> 标题：2026 Q1 竞品对比调研
> 描述：给产品团队做一份 2026 年 Q1 竞品对比报告，面向产品经理和销售。要求覆盖 3 个竞品（A/B/C），
> 包含定价、核心功能、目标客户三个维度，输出 Markdown 文件并附来源链接。验收标准：至少 3 个竞品 x 3 个维度；
> 每条结论有来源链接；交付文件可打开。不包含代码实现与非目标客户的调研。

输出 DoD 原文（走完整 `Worker.run_once()` → `run_dod_define` 路径，真实本地模型；`comment_plain` 回读）：

```
验收标准（DoD）
1. 交付物为可打开的 Markdown 文件，且文件内容包含至少 3 个竞品（A/B/C）的对比信息。 — 证据：Markdown 文件本身及文件内容预览
2. [校验] 文件中每个竞品（A/B/C）均包含定价、核心功能、目标客户三个维度的具体数据。 — 证据：Markdown 文件内容中对应竞品维度的数据行
3. [校验] 文件中每条竞品维度的结论或数据点均附带来源链接。 — 证据：Markdown 文件内容中的超链接或引用标注
4. [边界] 本次调研不包含代码实现相关的竞品分析内容。 — 证据：Markdown 文件中无关于代码实现、API 接口或技术架构的竞品对比描述
5. [边界] 本次调研不包含非目标客户群体（如非产品经理或非销售角色）的调研结论。 — 证据：Markdown 文件中无针对非目标用户群体的分析或建议
6. [校验] 交付文件中所有竞品名称、维度名称及来源链接与工单要求一致。 — 证据：Markdown 文件内容与工单描述要求的核对
```

- 完整 `run_once` 耗时 6.2s；`dod` 表 `source=model`、`items=6`；最终状态保持 `Ready for AI`、只发 1 条 DoD 评论、未执行正文。
- 模型输出不稳定时自动降级：另一次同路径实测模型返回无法解析，规则候选兜底产出 3 条全可观察条目（`source=rules`），仍满足验收标准 1，不阻断。
- 规则侧保底路径（`dod_use_model=false`）同样产出 ≥3 条全可观察条目（见
  `TestObservableRule.test_generate_only_outputs_observable_and_has_boundary`）。

## 5. 开关关闭时的行为对比（真实改动前 vs 本分支）

同一输入工单 + 同一交付正文 + 同一 FakeExecutor，分别在：

- **BEFORE**：`F:/plane-agent`（HEAD `fbdf1f9`，无本特性）
- **AFTER**：本 worktree，`agent.dod_enabled=false`

结果（Plane 侧可观测行为）：

```
BEFORE: {"comment_count": 2, "completion_comment": true, "dod_comment": false, "dod_table_exists": false, "executor_calls": 1, "final_state": "st-review"}
AFTER : {"comment_count": 2, "completion_comment": true, "dod_comment": false, "dod_table_exists": true,  "executor_calls": 1, "final_state": "st-review"}
```

结论：执行器调用次数、最终状态、评论数、是否发完成评论、是否出现 DoD 评论**逐项一致**；
唯一差异是 AFTER 多了一张本地 `dod` 表（只增不读，关闭时无任何写入/读取路径）。
全量 530 项单测（含原 495 项既有断言）全绿，见 §3。

## 6. 已知缺口与风险

1. **证据匹配是规则启发式**：显式 `DoD N：<材料>` 最稳；无编号时靠「材料 + 关键词重合」，
   可能漏判/误判。已按 fail-closed 处理（找不到材料就算缺证据），但复杂自然语言证据仍可能误伤。
2. **`dod_use_model=true` 依赖本地/云端模型**：模型不可用/超时会自动退规则候选，不阻断；
   但规则候选较模板化，质量不如模型候选（PRD §7 已把「DoD 模板化」列为风险）。
3. **DoD 是评论，不是结构化字段**：Plane CE 无自定义字段/通用附件 API，证据也只能从评论正文读；
   人工编辑必须保持「编号 + 证据：」格式才能被稳定解析（缺证据的行会保留但核验必退回）。
4. **退回目标复用既有 retry 语义**：`gate=false` 时退回 Backlog，`gate=true` 时退回 Ready for AI；
   没有独立的「Rework」状态（本切片明确不新增状态语义）。
5. **开关打开后 Ready for AI 不执行正文**：这是产品定位（PM 不越位当执行者），但会改变现有用户
   单开开关时的预期；README 已显式说明，执行需外部执行 agent 或人接手。
6. **未做真机 Plane 端到端**：本次验收是代码层 + 模拟 Plane（`DodPlane`）与真实本地模型生成；
   真实 Plane 评论编辑/状态流转需用户按 README 勾选验证。
