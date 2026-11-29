"""通知决策与投递接口。

重要约定：本库**不发送任何通知**。引擎只产出
:class:`~flap_budget.models.NotificationDecision`，默认使用
:class:`NoopNotifier` 丢弃所有投递动作。调用方如需对外通知，必须自行实现
:class:`Notifier` 并承担幂等、重试与渠道责任。
"""
from __future__ import annotations

from typing import List, Protocol

from .models import BlockReason, NotificationDecision, NotifyAction


class Notifier(Protocol):
    """通知投递协议。库内置实现均不产生外部副作用。"""

    def send(self, decision: NotificationDecision) -> None:
        ...


class NoopNotifier:
    """默认实现：什么都不发，仅保留接口便于注入测试替身。"""

    def send(self, decision: NotificationDecision) -> None:
        return None


class LoggingNotifier:
    """把决策记录在内存列表中，仍然不产生任何网络/外发副作用。"""

    def __init__(self) -> None:
        self.sent: List[NotificationDecision] = []

    def send(self, decision: NotificationDecision) -> None:
        self.sent.append(decision)


def blocked_decision(
    alert_id: str,
    episode_id: str,
    group_key: str,
    action: NotifyAction,
    reason: BlockReason,
    at: object,
    suppressing_rule_id: str = "",
) -> NotificationDecision:
    return NotificationDecision(
        alert_id=alert_id,
        episode_id=episode_id,
        group_key=group_key,
        action=action,
        blocked=True,
        block_reason=reason,
        at=at,  # type: ignore[arg-type]
        suppressing_rule_id=suppressing_rule_id,
    )


def allowed_decision(
    alert_id: str,
    episode_id: str,
    group_key: str,
    action: NotifyAction,
    at: object,
) -> NotificationDecision:
    return NotificationDecision(
        alert_id=alert_id,
        episode_id=episode_id,
        group_key=group_key,
        action=action,
        blocked=False,
        block_reason=BlockReason.NONE,
        at=at,  # type: ignore[arg-type]
    )
