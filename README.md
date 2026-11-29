# sre-alert-flap-budget-validator

告警 flap budget 状态机：输入告警状态、时间、GroupKey、静默（silence）、恢复通知与
抑制规则，计算每条告警的 flap 分数、episode 边界与预算消耗，并输出错误分组、预算超限
和恢复证据。

## 解决的问题

朴素去重把每次 firing/resolved 状态变化都当成新 episode，导致短时抖动产生大量噪音；
而抑制规则往往对整条告警生效，连真正持续故障的恢复通知也一起隐藏，值班无法确认故障结束。

本库的两条核心语义：

- **抖动合并**：resolved 后保留 episode，在 `episode_merge_seconds` 窗口内再次 firing
  视为同一次故障的抖动，只累计 flap 分数与预算，不新建 episode；只有超过合并窗口的下一次
  firing 才开启新 episode（旧 episode 以超时关闭）。
- **抑制不隐藏恢复**：抑制规则只拦截 firing 通知；恢复通知与恢复证据永远不会因为抑制规则
  被吞掉，静默窗口是恢复通知唯一的拦截原因。

## 概念与计算

- **Episode**：一次连续故障，从首次 firing 到 resolved / 外部恢复通知 / 水线超时。
- **flap 分数**：滚动 `flap_window_seconds` 窗口内的有效 firing↔resolved 方向反转次数。
- **预算消耗**：每次有效（非静默）状态反转消耗 `transition_cost`；同状态重复上报不计费。
  消耗超过 `episode_budget` 时产生一条 `alert` 级 `BudgetOverrun`。
- **静默重叠**：适用于某告警的静默窗口会先合并重叠区间；落在静默内的反转只计
  `silenced_transitions`，不消耗预算；静默内的 firing/recover 通知决策标记为 `silenced`。
- **共享预算**：同一 GroupKey 下所有 episode 的消耗累加，超过 `shared_group_budgets`
  配置时产生一条 `group` 级 `BudgetOverrun`，并在 `ErrorGroup.over_budget` 标记。
- **多根因**：未被抑制的组成员视为根因（`root_cause_alert_ids`），被抑制成员列入
  `suppressed_alert_ids`；全部被抑制时回退为整组都是候选根因。
- **迟到与乱序**：事件按事件时间重放，`arrival_at - ts > lateness_tolerance_seconds`
  标记为迟到；外部 `RecoveryNotice` 即使迟到也会闭合 episode 并产出恢复证据。

## 快速开始

```python
from datetime import datetime, timedelta, timezone
from flap_budget import (
    FlapBudgetEngine, FlapConfig, AlertEvent, AlertState,
    Silence, SuppressionRule,
)

base = datetime(2026, 11, 30, tzinfo=timezone.utc)
def t(seconds):
    return base + timedelta(seconds=seconds)

events = [
    AlertEvent("db",  AlertState.FIRING,   t(0), "g", {"role": "root"}),
    AlertEvent("api", AlertState.FIRING,   t(5), "g", {"role": "leaf"}),
    AlertEvent("api", AlertState.RESOLVED, t(30), "g", {"role": "leaf"}),
    AlertEvent("db",  AlertState.RESOLVED, t(40), "g", {"role": "root"}),
]

engine = FlapBudgetEngine(
    config=FlapConfig(episode_budget=3.0),
    silences=[Silence(starts_at=t(100), ends_at=t(200), alert_id="api")],
    suppression_rules=[
        SuppressionRule(
            source_selector={"role": "root"},
            target_selector={"role": "leaf"},
            rule_id="root-suppresses-leaf",
        )
    ],
    shared_group_budgets={"g": 5.0},
)
result = engine.evaluate(events, notices=[], watermark=t(4000))

result.error_groups       # GroupKey -> ErrorGroup（根因、被抑制成员、共享预算）
result.overruns           # alert / group 两级预算超限
result.recovery_evidence  # 恢复证据（resolved 事件、外部通知、超时；含迟到标记）
result.notification_decisions  # 仅决策，不发送
```

## 通知策略：本库不发送任何通知

`FlapBudgetEngine` 只做状态计算，产出
`NotificationDecision`（fire/recover、是否拦截、拦截原因），**没有任何网络、Webhook、
邮件或 IM 外发通道**。

- 默认注入 `NoopNotifier`，`send()` 为空操作。
- `LoggingNotifier` 只把决策追加到进程内列表，便于测试，同样不产生外发副作用。
- 需要真正通知时，调用方自行实现 `flap_budget.notifications.Notifier` 协议，
  并自行负责幂等键、重试、限流与渠道选择。

拦截原因优先级：`silenced` → `suppressed`（仅 fire）→ `budget_exceeded`。
恢复（recover）只可能被 `silenced` 拦截或因无法归属 episode 标记为 `unknown_resolve`，
不会被抑制规则隐藏。

## 目录结构

```
flap_budget/
  models.py          # 事件/静默/抑制/恢复通知模型与区间、标签工具
  state_machine.py   # 单告警状态机：episode、flap 分数、预算、恢复证据
  notifications.py   # 通知决策与 Notifier（默认空实现，不外发）
  engine.py          # 分组、抑制匹配、共享预算、错误分组编排
tests/               # unittest：抖动、静默重叠、恢复乱序/迟到、抑制、共享预算
```

## 运行测试

```bash
python -m unittest
```

代码使用标准库实现，兼容 Python 3.8.2（仅使用 `dataclasses`、`enum`、
`datetime`、`typing` 等标准库特性）。
