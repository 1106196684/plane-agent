# plane-agent `AGENTS.md` 规则

> 状态：**已生效**，已落盘 `F:/plane-agent/AGENTS.md`。规则变更须经用户确认，不由任一方会话自行修改。  
> 目标读者：研发会话（执行模型，当前为 coder-7b / hauhaucs），开工前必读。  
> 语域：技术术语直述。每条规则包含「为什么」（历史证据）与「怎么做」（可机械执行的检查动作），不依赖模型自行判断。

---

## 0. 项目事实与分工边界

- 项目：个人自用 Plane CE 本地 AI 工作台，本地模型经 Ollama 驱动 agent。
- 分工：本会话只出需求/方案/诊断/验收；研发会话负责所有代码、配置、测试、commit。本草案不授权任何一方改对方职责内的文件。
- 真实条件（已核 `config.json` + 真机实测）：
  - **本地端点 Ollama**（`llm.base_url=http://127.0.0.1:11434/v1`，`provider=ollama`）；Ollama 已装 `coder7b-local` / `hauhaucs-local` / `qwen3.5-local` / `kaelri/hy-mt2`。
  - **日常默认路由两条**：`hauhaucs-local`（调研）+ `coder7b-local`（代码）。
  - **deepseek 已实地启用**（2026-12-06）：`config.json` 追加第三条 route（`labels: 云端/deepseek/cloud/复杂推理` → `deepseek-flash`，`provider: deepseek`，`base_url: https://api.deepseek.com`），key 由 `DEEPSEEK_API_KEY` 环境变量注入、不写明文。`parse_routes()` 统一收口：云端 route 未写 key 时回退 `providers.deepseek_api_key`（否则 executor 拿空 key → 401）。真机验证 `deepseek-flash` HTTP 200、内容回传正常、无 reasoning 泄漏。
  - **qwen3.5-local 已实地导入 Ollama**（2026-12-06）：从本地 `Qwen3.5-4B-Uncensored-HauhauCS-Aggressive_Q8_0.gguf` 导入（与 `hauhaucs-local` 共享 blob、不额外占盘）；architecture=qwen35、4.2B、Q8_0、ctx 16384，具备 tools/thinking/completion。真机验证：纯聊天无 reasoning 泄漏、两轮工具调用通过。注意本地**只有这一个 4B qwen3.5**，非 9b。
  - 无 Claude / Codex 订阅。
- 规则为何仍写成机械检查步骤：不是因为「7b 判断力不足」——即使换成 qwen3.5 或 deepseek，执行模型也不会自动读到仓库外的历史教训，更不会自发做全量 Grep。规则的价值是**把隐性经验显性化、可复现**，与模型强弱无关。禁止写成「要有全局视角」这类抽象要求。
- 应用范围：规则写入仓库根目录 `AGENTS.md` 后，研发会话每次开工必读；冲突时以本文件为准，除非用户显式改需求。

## 0.1 模型资源分层（落地边界）

| 资源               | 当前状态       | 在本项目中    | 适用定位               |
| ---------------- | ---------- | -------- | ------------------ |
| `coder7b-local`  | 已接入 Ollama | 代码任务默认路由 | 日常执行               |
| `hauhaucs-local` | 已接入 Ollama | 调研路由     | 联网调研、时效兜底          |
| `qwen3.5-local`  | 已导入 Ollama（4B Q8_0） | 交叉验证可用 | 架构评审、疑难 bug 交叉验证 |
| deepseek（线上）     | 已启用（route + env key） | 按标签走云端 | 架构评审、疑难 bug 交叉验证 |

- **按需选模型，不锁死路由**：qwen3.5-local 与 deepseek 均已实地启用，可用于架构评审、疑难 bug 交叉验证；日常默认仍走 `coder7b-local`（代码）+ `hauhaucs-local`（调研）。deepseek 按工单标签 `云端/deepseek/cloud/复杂推理` 命中 route 走云端；key 走 `DEEPSEEK_API_KEY` 环境变量，勿明文写配置。云端 route 未写 key 时由 `parse_routes()` 统一回退，禁止在每个 executor 各写一遍。
- **交叉验证口径（M6，2026-12-06 修正）**：`qwen3.5-local` 只有 4.2B，**不能算强模型票**。架构选型/疑难 bug 的共识票只认 deepseek；4B qwen3.5 仅做**执行层复核**（读代码找遗漏、检查清单逐条过），不参与架构共识投票。只有一个强模型时，改为**同模型换角度问两次**（一次问根因、一次问反例），比拉 4B 凑票可靠。止损触发：同一 bug 连续 3 轮未定位，或两轮不同角度都低于 60% 信心 → 考虑砍功能/换方案。
- **数据外发边界**：deepseek 是线上服务，发送代码、日志、工单正文前须用户确认外发范围；凭据与内部地址默认不外发。交叉验证优先传送脱敏后的问题描述，而非原始仓库内容。`check_all.py` 的 `egress` 步扫描云端调用源码中的内网地址/明文凭据模式。

---

## 1. 铁律（违反即验收不通过）

### R1 同类逻辑必须收口，禁止补丁式演化

**为什么**：历史反复出现「修一处漏多处」。

- 状态流转：5 条失败回退分支目标冲突，只修被触发的 1 条 → 同类问题反复复现（诊断文档 `plane-agent-状态流转系统性诊断-为何反复出错.md`）。
- 看板刷新判据：签名计算散落服务端广播、前端 SSE 路径、前端轮询兜底 3 处，均含 `updated_at` → 修一处另两处继续误刷（SIG 批前）。
- 失败移交评论：`too_short` / `verification_failed` / `abstention` / `exception` 四条路径各自直发评论，无统一清理 → 四条全部残留。

**怎么做**：

1. 动手前用 Grep 列出待改逻辑在代码中的所有出现位置，写入需求单的「同类实现清单」。
2. 需求单必须明确「统一收口到哪个函数/模块」，禁止以「逐一修改 N 处」作为方案。
3. 验收口径用端到端场景，例如「同一工单 N 种失败各一次都能自愈」，不用「逐个补丁已打」的打勾表。

### R2 状态决策与判据必须是单一纯函数

**为什么**：状态机的真值表在 `state_machine.py:77-86`，但各失败分支各写各的目标状态，导致真值表与实际行为脱节。刷新判据同理。

**怎么做**：

1. 状态流转只允许经 `decide_next_state(outcome, gate)` 一类的纯函数决策，任何分支不得直接写目标状态。
2. 判据函数全脚本唯一（如 `computeStateSig`），所有调用点强制共用，禁止复制第二份。
3. 任何新增 outcome × 闸门组合，必须先补真值表测试再改实现。

### R3 测试有效性优先于测试数量

**为什么**：三闸批 28 项测试全绿，但漏掉 `lastSig` 双写掐死轮询刷新的 bug；补到 44 项并用变异体对照才真正覆盖。Oil 的方法论也明确「定期删掉凑数的表面单测」。

**怎么做**：

1. 每个 bug 修复必须附**变异体对照**：把判据改回旧写法，测试必须失败；否则该测试无效，不得计入覆盖。
2. 验收时先读测试断言内容，再信通过数；只报通过数不报断言视为没验。
3. 门禁 `scripts/check_all.py` 六步全绿是必要条件，不是充分条件。

### R4 文档与代码同步

**为什么**：工作目录已积累大量诊断文档与需求单，代码改完后若不同步，会成为「把后续 Agent 带偏」的负债。历史坑：方案初稿写 `updated_by_id`，真实 webhook payload 是 `activity.actor.id`；方案写变量 `WEBHOOK_ALLOWED_HOSTS`，实际还有 `WEBHOOK_ALLOWED_IPS`。

**怎么做**：

1. 改代码时同步更新直接对应的诊断/需求文档，或在该文档顶部标注「已被 commit X 取代」。
2. 涉及外部接口字段、配置项名称的文档，必须以源码/实测为准，不得沿用方案初稿的假设。
3. 定期（每批改动后）巡检工作目录文档，清理与当前 HEAD 不符的内容。

### R5 双副本与版本号一致

**为什么**：油猴脚本存在 `scripts/userscript/plane-autorefresh.user.js` 与工作目录副本，两份不一致会导致浏览器实际运行旧版本；历史出现「装了新脚本但旧脚本实例残留」的排查成本。

**怎么做**：

1. 改油猴脚本后两份 md5 必须一致。
2. `@version` 必须递增。
3. 浏览器侧验证必须「关页重开 + 清空 console 历史」，不能用 F5 后看历史日志判断。

---

## 2. 已知坑清单（历史证据，改动相关模块时必查）

| 坑                          | 历史证据                                         | 当前状态                                                | 规则化要求                                                              |
| -------------------------- | -------------------------------------------- | --------------------------------------------------- | ------------------------------------------------------------------ |
| 失败回退分支目标冲突                 | 5 条分支，4 条在 RAM 闸门下成死路                        | SM 批（SM-1~6）待出正式清单                                  | 走 R1/R2，禁止逐分支打补丁                                                   |
| 刷新判据用 `updated_at`         | 评论改 updated_at 即误刷；三处散落                      | SIG 批已收口，HEAD `d653240`                             | 不得回退；新增判据走 R2                                                      |
| 轮询刷新被 `sig === lastSig` 掐死 | 修复前 `lastSig` 单变量双写                          | 已修复，HEAD `6bfb204`，`lastSeenSig`/`lastReloadSig` 拆分 | 不得合并回单变量                                                           |
| 失败移交评论残留                   | 四条失败路径全部残留                                   | 未闭环，见第 7 节                                          | 禁止新增「只清一处」的补丁                                                      |
| Plane 配置改后只 restart        | `plane.env` 改后仅 restart，192 条 webhook 投递 400 | 已知部署约束                                              | 改配置必须 `docker compose --env-file plane.env up -d --force-recreate` |
| webhook payload 字段名        | 真实字段 `activity.actor.id`                     | 已确认                                                 | 以实测为准，不照抄方案初稿                                                      |
| SSE token 两端一致             | 浏览器填错导致 403；`setx` 只对新进程生效                   | 已配通                                                 | 服务端 token 变更后必须重启 watch 进程，浏览器端同步                                  |
| 手机/iPad 用不了 SSE            | `127.0.0.1` 指向设备自身                           | 本期不处理                                               | 不得记录为新 bug                                                         |
| VRAM 判据时机错（自身占用后读）         | `evaluate_gate` 每轮开头判，模型可能仍 keep_alive    | GATE 批已收口：移到 `_ensure_model` 加载前，GATE-2c 修正判据值，HEAD 见 CHANGELOG | 判据值 = 裸 `vram_free` + agent-owned 已加载占用（net_free）；加载前 owned=0 退化为裸 free；非 agent 占用禁止加回 |
| 显存重复计算自锁（已加载仍后置）            | 裸 free 已扣自身占用，判据又拿它当「剩余不足」          | GATE-2c 已修：net_free = 裸 free + agent-owned 占用         | 多轮路径模型仍 keep_alive，「加载前必未加载」假设不成立；禁止无条件用裸 free 判已加载场景       |
| 资源阈值散落多份硬编码                | config/resources/health/worker 各一份 4096/2048    | GATE 批已收口：`get_resource_gate()` 单一来源，HEAD c2b9f5b       | 禁止 `gc.get("...", <硬编码>)` 第二份默认值                                     |
| 健康探测凭据键名错 + 测试恒绿          | `health.py` 用 `api_key`，测试 mock 同错键           | GATE 批已修：统一 `plane.api_token`，401/403 独立状态，HEAD c2b9f5b | 测试 mock 必须用真实键名，且带变异体对照                                           |
| status 事件/实时口径混用（STATUS-1）   | defer 事件裸显存 + 实时占用拼一行，同屏「不足」与「净够」矛盾 | v0.14.2 已修：三值同一次实时采样；defer 仅作 600s 内带时间的历史标注 | `created_at` 是 SQLite `datetime('now')` 的 UTC 值，按 UTC 解析；展示层测试用真实 dataclass 而非 MagicMock，防字段名拼错被掩盖 |
| 残留锁沉默停摆（LOCK-1/3）             | 锁只看 mtime；持锁进程已退出仍干等 900s   | v0.15.0 已修：acquire 校验持锁 PID 存活，死 PID 写 stale 事件后立即接管；status 第四行显示锁状态，连续跳过 10 次升 WARNING | Windows 判存活用 `OpenProcess`+`GetExitCodeProcess`，禁止 `os.kill(pid,0)`（真会结束进程）；阈值单一来源 `LOCK_MAX_AGE_SEC` |
| 终态工单每轮白拉评论 / 429 沉默限流（API-1） | `_iter_bot_issues` 不过滤状态，`reply_to_comments` 无条件 `comments()`；429 被吞成 warning 后每轮重来 | v0.16.0 已修：终态 + updated_at 漂移判据复用处理循环口径；PlaneClient 类级 429 冷却，冷却期 comments() 返回空 | 429 实证是**全局**限流（5 工单均中），退避必须在 PlaneClient 类级——watch 每轮重建实例，实例级状态等于无退避；人工追评靠 updated_at 漂移保留，不能一刀切跳过终态 |
| 代码类工单假完成（CODE-1/2）           | `missing_item` 只认「N 条/项/个」，不认「10关」；残缺 HTML 判完成 | v0.16.0 已修：计数单位加「关」且取命中最大值；`incomplete_artifact` 只在产出自称完整产物（围栏奇偶 / HTML 收尾）时判失败 | 「版/章/页」会让「网页版」误命中；`_expected_count` 取第一个会被「做一个…10关」的「一个」吃掉——必须取 max。纯自然语言方案不触发门禁，case-016 不回归 |
| 元数据每轮全量拉取（API-2/3）           | `labels()`/`states()` 每轮 API；空闲期仍 15s 轮询 | v0.16.0 已修：labels 类级 300s TTL；连续 N 轮无活切 60s 间隔，webhook/有活立即恢复 | `states()` 禁止缓存——状态流转写完要回读权威值，缓存旧 ID 会让目标解析失效；Plane v1.5.1 对 `updated_at__gte` 静默忽略（实测），issues 增量不可接 |
| verify 事件无判据现场（B-1）            | 15/15 条 `codes=[]`，无法判断判据是否部署、为何没命中 | v0.17.0 已修：`verify_observability()` 与 `verify_output` 共用判据量；事件带 6 个可观测字段，二次校验记 `revised` | 根因是判据未部署（事件最晚 12-07，v0.16.0 12-08 19:19 才提交），不是判据缺失；不得据错误诊断加强判据，避免误拦手写合格产出 |
| 代码路由吃全局 1600 预算（B-3）         | 代码工单物理性写不完，`completion=353` vs `output_len=1037` | v0.17.0 已修：代码路由显式 `max_tokens=6000`，模板同步 | 全局 `llm.max_tokens` 不动，调研/云端路由不受影响；1600→3200 正文为 0（混合思考模型实测） |
| f-string 内反斜杠（审计 B1）            | `too_short` evidence 把 re.sub 塞进 f-string 表达式且含 `\\s` | v0.18.0 已修：先算 `body_chars` 再格式化，正则回退 `r'\s'` | Python 3.10/3.11 禁止 f-string 表达式含反斜杠（3.13 才绿）；本机只有 3.13，靠 AST 走查兜住 |
| 租约回退幂等键固定 run:None（审计 B2）  | outbox sent 行永久占位，第二次崩溃 patch 被 INSERT OR IGNORE 吞掉 | v0.18.0 已修：`_patch_key()` 对无 run 事件带 UTC 微秒戳，每次独立 | 事件型写入不该用永久幂等键；run 粒度键保持不变（幂等语义保留） |
| 入队当发出 / 假完成链（审计 B3）        | `_write_state`/`_deliver` 返回 `key in enqueued`，run_once 无条件 done=1 | v0.18.0 已修：`op_status_by_key()` 权威判定 sent；未发出记失败、不标 done | flush 失败可能停 pending/dead；变异体"入队当发出"必须让测试变红 |
| review 状态回退 completed（审计 B4）    | 找不到 Human Review 就回退第一个 completed（默认 Done），静默违反"绝不自己标 Done" | v0.18.0 已修：`_resolve_review_state()` 三处收口，精确匹配、找不到返回 None + 拒绝写入 | 三处散落（worker 两分支 + state_machine）必须同时改；测试须提供 Done 候选，否则"不回退"与"没得回退"无法区分（假绿） |

---

## 3. 改动前机械检查清单

### 3.1 状态流转类改动

- [ ] Grep 列出所有目标状态写入点，数量与需求单「同类实现清单」一致。
- [ ] 新增 outcome × 闸门组合已先补真值表测试。
- [ ] 所有写入经 `decide_next_state` 单一函数，无直写。
- [ ] 端到端场景覆盖：同一工单 N 种失败各一次都能自愈。

### 3.2 刷新/判据类改动

- [ ] Grep `computeStateSig`（或等价判据函数）调用点，全部共用单点实现。
- [ ] 判据字段不含 `updated_at`，按 id 排序。
- [ ] SSE 路径对 `issue_comment` 早退不入队。
- [ ] 轮询兜底路径与 SSE 路径判据一致。
- [ ] 变异体对照：把判据改回含 `updated_at`，测试必须失败。
- [ ] 双副本 md5 一致、`@version` 递增。

### 3.3 配置/部署类改动

- [ ] 有 `docker compose --env-file ... up -d --force-recreate` 步骤。
- [ ] 环境变量变更附进程重启要求（`setx` 只对新进程生效）。
- [ ] 凭据不明文写入代码、文档或 commit。

### 3.4 评论/outbox 类改动

- [ ] 涉及失败移交评论时，先确认第 7 节待决策项是否已定，未定不得擅自实现清理逻辑。
- [ ] 进度评论清理沿用 `progress.py:74-84` 既有机制，不新建第二套。

---

## 4. 测试分层执行（M2）

**为什么要分层**：46 个测试文件全量跑约 20 秒，改一行油猴脚本也要等全量——视频作者的原话是"一小时跑十次、二十分钟在等"。

**怎么做**：

1. 改**单模块**：`python scripts/check_all.py --only unit --tests test_router_fallback`（可重复 `--tests` 指定多个）。
2. 改**状态机 / prompt / 跨模块 / 发版**：跑全量 `python scripts/check_all.py`（含 eval + prompt）。
3. **CI 保持全量**（`.github/workflows/ci.yml` 不动），云端兜底，本地按需分层。
4. 验收时**只认全量结果**；局部跑通过不等于可交付，必须补一次全量。

## 5. 验收口径

1. 十一步门禁 `scripts/check_all.py` 全绿（AST / 版本一致 / 油猴双副本 / 外发边界 / 单测 / 评测 / prompt / diff / 凭据；anchors 按需）。
2. 专项测试全绿，且含变异体对照证据。
3. 版本号：`pyproject.toml` 是单一来源，CHANGELOG 顶部必须与它一致（`version` 步硬卡）。
4. 双副本 md5 一致、`@version` 递增（`userscript` 步硬卡 md5；`@version` 与仓库版本是两套体系，只打印不硬卡相等）。
5. 端到端真机场景（由用户勾选），不以「逐 patch 打勾」代替。
6. 验收结论必须区分「代码层已验证」与「待用户真机确认」，不得合并声明为「全过」。
7. **规则单轨（M5）**：验收判据以本文件为唯一基线；产品会话 memory 只做过程记录，不作为验收依据。出验收意见时标注依据本文件哪一条（R1~R5 可直接引用）。发现新坑**先补本文件，再进需求单**——顺序反了就会重演"规则只在 memory 里"。
8. **需求单五段（M7）**：产品会话出需求单必须套 `docs/需求单模板.md` 的五段结构（改动范围 / 做法 / 边界 / 待决策 / 验收方式），缺任一段不交研发会话。

---

## 6. 提交规范

- 默认 **commit 但不推送**；推送须用户显式指令。
- commit message 标明批次代号（如 `SIG`、`SM`）与改动范围。
- 提交前确认工作区无无关文件；凭据零明文。
- pre-commit hook（`scripts/pre-commit-hook.sh` → 拷到 `.git/hooks/pre-commit`）跑轻量子集：AST / version / userscript / egress / secret，不跑单测以免拖慢提交。全量门禁由 `check_all.py` 与 CI 负责。
- 发版打 tag：`git tag v<version>`，便于回滚。`config.json` 改动前备份到 `state/config.bak/`。

---

## 7. 待决策项（禁止当成已定规则实现）

| 项                       | 现状                                      | 需用户定方向                       |
| ----------------------- | --------------------------------------- | ---------------------------- |
| 失败移交评论残留                | 四条失败路径评论在后续成功后仍挂评论区                     | 是否清理 / 标注「已解决」               |
| 失败回滚目标                  | 一律回 Ready for AI 自动重跑，不停 Clarifying     | 哪些失败类型应停下来等人核实               |
| SM 批状态机收口               | 诊断已出，正式清单未出                             | 用户确认后再交研发会话                  |
| qwen3.5 / deepseek 交叉验证 | 两者均已启用，可用于交叉验证；日常默认路由仍为 coder7b + hauhaucs | 何时切入交叉验证、deepseek 外发内容边界 |

上述四项在本文件落地时保留为「待决策」章节，研发会话不得自行选择实现。

---

## 维护说明

- 本文件由产品/验收会话起草、用户确认后交研发会话落盘，为研发会话开工前必读的规则基线。
- 产品/验收会话出验收意见时以该文件为规则基线。
- 规则变更须经用户确认，不由任一方会话自行修改。
