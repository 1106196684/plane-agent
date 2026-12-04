"""工单运行的结局模型（Outcome）——「这一轮以什么方式结束」的声明式表达。

## 为什么需要这一层

`worker.handle_issue` 原本有 5 条失败分支（缺信息 / 能力不足 / 弃答 / 产出过短 /
校验失败）加 1 条异常分支，每条都重复同一组动作：

    写三段式摘要 → 发结论评论 → 回退状态 → 抛出

每新增一种失败模式，就要把这四步再抄一遍，且抄的时候参数容易漂移
（哪条写 memory、哪条直发评论、哪条带指纹抑制、哪条 run_id 为空）。
这是「补丁式演化」的物理载体：**结局逻辑散落在 6 处，而不是 1 处**。

本模块把「结局」声明成不可变数据，由 `Worker._settle()` 统一执行。
新增失败模式 = 新增一个 Outcome 实例，不再复制收尾代码。

## 字段语义（全部是「要做什么」，不含判断逻辑）

- `kind`            语义标签，仅用于日志与测试断言，不参与分支
- `output`          产出正文；写摘要与 SkipIssue detail 用
- `comment_html`    已渲染好的评论 HTML；空串 = 不发评论
- `direct_comment`  True = 直发 add_comment（不走结论指纹抑制）。
                    仅「工单缺信息」用——它发生在领取前，没有 run 上下文
- `memory_status`   非空 = 写「未交付（原因）」摘要
- `memory_error`    非空 = 写失败摘要（优先于 status，与原 _save_run_memory 一致）
- `state_event`     非空 = 走 _write_state 回退到可重试态
- `skip_reason`     非空 = 抛 SkipIssue(reason, output[:200])
- `progress_fail`   是否把进度第 2 步标 fail（默认 True，too_short 分支为 False）
- `guard_state`     _write_state 包 try/except（仅异常分支需要：不能盖掉原异常）
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Outcome:
    """一次工单运行的结局。构造后不可变，由 _settle() 消费。"""

    kind: str
    output: str = ""
    comment_html: str = ""
    direct_comment: bool = False
    memory_status: str = ""
    memory_error: str = ""
    state_event: str = ""
    skip_reason: str = ""
    progress_fail: bool = True
    guard_state: bool = False
