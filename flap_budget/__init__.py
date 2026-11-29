"""Flap budget 状态机：告警抖动评分、episode 边界与预算消耗计算。

本包只做状态计算与分组，不发送任何通知，详见 ``flap_budget.notifications``。
"""
from __future__ import annotations

from .models import (
    AlertEvent,
    AlertState,
    BlockReason,
    BudgetOverrun,
    Episode,
    EpisodeStatus,
    ErrorGroup,
    NotifyAction,
    RecoveryEvidence,
    RecoveryNotice,
    Silence,
    SuppressionRule,
    is_silenced_at,
    labels_match,
    merge_intervals,
)
from .notifications import LoggingNotifier, NoopNotifier, NotificationDecision, Notifier
from .state_machine import AlertResult, FlapConfig, FlapStateMachine
from .engine import EvaluationResult, FlapBudgetEngine

__all__ = [
    "AlertEvent",
    "AlertState",
    "AlertResult",
    "BlockReason",
    "BudgetOverrun",
    "Episode",
    "EpisodeStatus",
    "ErrorGroup",
    "EvaluationResult",
    "FlapBudgetEngine",
    "FlapConfig",
    "FlapStateMachine",
    "LoggingNotifier",
    "NoopNotifier",
    "NotifyAction",
    "NotificationDecision",
    "Notifier",
    "RecoveryEvidence",
    "RecoveryNotice",
    "Silence",
    "SuppressionRule",
    "is_silenced_at",
    "labels_match",
    "merge_intervals",
]
