# GATE 批真机验收步骤（v0.14.0）

> 基线：`c2b9f5b`（代码）/ `0429cea`（文档），tag `v0.14.0`
> 实测时间：2026-12-07 10:55
> 口径：区分「代码层已验证」与「待真机确认」，不合并声明通过。

---

## 0. 实测状态快照

| 项 | 实测值 | 判据 | 结论 |
|---|---|---|---|
| watch 进程 | PID 33596，启动 10:39:28 | 晚于改动 12-06 13:23 | 新代码已加载，**无需重启** |
| `status` 命令 | 三行输出正常 | GATE-6 | 通过 |
| 生效阈值 | 显存 5120 / RAM 1024 | GATE-1 | 已生效 |
| 当前显存 | 6924 MB | > 5120 | 可加载 |
| 当前 RAM | 3787 MB | > 1024 | 可加载 |
| 模型加载 | `ollama ps` 空 | 空闲即卸 | 符合预期 |
| Plane API | `users/me/` → **401** | 应为 200 | **阻塞，见 §1** |

---

## 1. 前置阻塞项：Plane token 失效（401）

**现象**：`python -m plane_agent.cli status` 第一行显示 `Plane 鉴权失败 | HTTP 401`。

**原因**：Plane 容器 3 分钟前重建，config 中的 token 与当前实例不匹配。旧代码用错键名（`api_key`）从未真正鉴权，GATE-3 修正后首次暴露该问题——这是 GATE-3 的价值，不是新 bug。

**修复步骤**：

1. Plane Web 界面 → 工作区设置 → API Tokens → 为 bot 成员重新生成 token。
2. 二选一写入：
   - 改 `config.json` 的 `plane.api_token`；或
   - 设用户级环境变量 `PLANE_AGENT_TOKEN`（`watch_run.py` 启动时会注入）。
3. **改完必须重启 watch**（见 §2），配置只在进程启动时读取。
4. 脱敏验证（只打印状态码，不回显 token）：

```bash
cd F:/plane-agent && "C:/Users/11061/.workbuddy/binaries/python/versions/3.13.12/python.exe" -c "
import json, urllib.request
d=json.load(open('config.json',encoding='utf-8'))
p=d['plane']; req=urllib.request.Request(p['base_url'].rstrip('/')+'/api/v1/users/me/')
req.add_header('Authorization','Bearer '+p['api_token'])
print(urllib.request.urlopen(req,timeout=5).status)
"
```

预期输出 `200`。若仍 401，说明 token 未生效或复制有误。

---

## 2. 重启 watch（正确姿势）

### 什么时候必须重启
- 改了 `config.json`（token、阈值、bind、白名单）——配置只在启动时读取。
- 代码文件有更新（git pull 后）。

### 什么时候不需要
- 只看 `status` / `health.txt`。
- 当前进程已是新代码，直接建工单测试即可。

### 重启命令（PowerShell）

```powershell
Stop-ScheduledTask -TaskName 'Plane Agent Watch'
Start-Sleep -Seconds 2
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*watch_run.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-ScheduledTask -TaskName 'Plane Agent Watch'
```

### 验证重启成功

```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*watch_run.py*' } | Select-Object ProcessId, CreationDate
```

出现**新 PID + 新启动时间**即成功。再跑一次 `python -m plane_agent.cli status` 确认阈值与状态。

> 注意：停止 watch 会中断正在处理的工单，验收前确认没有 in-flight 任务。

---

## 3. 验收清单

### A. 健康四态（GATE-3 / GATE-6）

| # | 场景 | 操作 | 判据 | 状态 |
|---|---|---|---|---|
| A1 | Plane 鉴权失败 | 无需操作 | `status` 显示「Plane 鉴权失败 \| HTTP 401」 | **已实测** |
| A2 | 空闲待命 | 修好 token 后等 60 秒 | `status` 显示「空闲待命」 | 待验（依赖 §1） |
| A3 | Plane 不可达 | `docker stop plane-app-proxy-1`，等 60 秒 | `status` 显示「Plane 不可达」 | 可选（会影响其他服务，验完 `docker start` 恢复） |
| A4 | RAM 不足 | 需占用 RAM 至可用 <1024MB | `status` 显示「RAM 不足」 | 不建议真机模拟；代码层测试已覆盖 |

### B. 资源策略（GATE-1 / GATE-2a / GATE-2b）

| # | 场景 | 操作 | 判据 | 状态 |
|---|---|---|---|---|
| B1 | 阈值生效 | `python -m plane_agent.cli status` | 第三行「显存需 5120MB / RAM 门槛 1024MB」 | **已实测** |
| B2 | 空闲即卸 | 跑完一单后等 60 秒，执行 `ollama ps` | 无 agent 模型（coder7b-local 等） | 待验 |
| B3 | 显存不足后置 | 开游戏占显存至 <5120MB，建工单贴「代码」标签 | `status` 显示「显存不足，模型未加载」；`ollama ps` 无 agent 模型；工单未被领取 | 待验 |
| B4 | 显存恢复后领取 | 关游戏，等显存 >5120MB，建工单贴「代码」标签 | 工单 30 秒内被领取 | 待验 |

### C. 端到端状态流转

| # | 场景 | 操作 | 判据 | 状态 |
|---|---|---|---|---|
| C1 | agent 唤醒 | 建测试工单贴「代码」标签 | 30 秒内转 `AI Developing` 并领取 | 待验（依赖 §1） |
| C2 | 状态流转 | 观察工单 | `Ready for AI → AI Developing → Human Review` | 待验 |
| C3 | 无半截产出 | B3 显存不足时观察工单 | 无 Plane 字段写入、无评论 | 待验 |

### D. 看板刷新真机（油猴脚本，三闸/SIG 遗留）

需带油猴脚本的真实浏览器逐条确认（代码层与端到端时序测试已通过，体感必须人工验）：
- [ ] 自己编辑工单时零刷新
- [ ] 静默 30 秒后刷一次
- [ ] 别人改工单才刷
- [ ] 忙时入队不丢弃
- [ ] 分诊/回复评论等 SSE 信号不误触发刷新
- [ ] `updated_at` 漂移不会误刷
- [ ] 手机/iPad 不参与（bind 已收窄到 `127.0.0.1`）
- [ ] 双副本脚本 md5 一致（门禁已卡）

---

## 4. 验收记录

| 项 | 结果 | 备注 |
|---|---|---|
| A1 Plane 鉴权失败 | 通过 | 实测 10:55 |
| A2 空闲待命 | | |
| A3 Plane 不可达 | | |
| B1 阈值生效 | 通过 | 实测 10:55 |
| B2 空闲即卸 | | |
| B3 显存不足后置 | | |
| B4 显存恢复领取 | | |
| C1 唤醒 | | |
| C2 状态流转 | | |
| C3 无半截产出 | | |
| D 看板 8 条 | | |

> 验收结论按分支写，不得把「代码层已验证」合并成「真机全过」。
