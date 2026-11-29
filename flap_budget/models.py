"""领域模型与通用工具。

所有时间均使用 ``datetime``（建议传入 timezone-aware 的 UTC 时间）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


class AlertState(str, Enum):
    """告警观测状态。"""

    FIRING = "firing"
    RESOLVED = "resolved"


class EpisodeStatus(str, Enum):
    """Episode 生命周期状态。"""

    OPEN = "open"
    RESOLVED = "resolved"
    TIMEOUT_CLOSED = "timeout_closed"


class NotifyAction(str, Enum):
    """通知决策动作。"""

    FIRE = "fire"
    RECOVER = "recover"
    NONE = "none"


class BlockReason(str, Enum):
    """通知被拦截的原因。"""

    NONE = "none"
    SILENCED = "silenced"
    SUPPRESSED = "suppressed"
    BUDGET_EXCEEDED = "budget_exceeded"
    UNKNOWN_RESOLVE = "unknown_resolve"


@dataclass(frozen=True)
class AlertEvent:
    """一条告警状态变化观测。

    ``arrival_at`` 为系统实际收到时间，缺省取 ``ts``（即假定按序到达）。
    """

    alert_id: str
    state: AlertState
    ts: datetime
    group_key: str
    labels: Mapping[str, str] = field(default_factory=dict)
    arrival_at: Optional[datetime] = None

    def effective_arrival(self) -> datetime:
        return self.arrival_at if self.arrival_at is not None else self.ts


@dataclass(frozen=True)
class Silence:
    """静默窗口（维护期）。支持 ``alert_id`` 精确匹配或 ``label_selector`` 标签匹配。"""

    starts_at: datetime
    ends_at: datetime
    alert_id: Optional[str] = None
    label_selector: Optional[Mapping[str, str]] = None
    reason: str = ""

    def covers(self, alert_id: str, labels: Mapping[str, str], ts: datetime) -> bool:
        if not (self.starts_at <= ts < self.ends_at):
            return False
        if self.alert_id is not None:
            return self.alert_id == alert_id
        if self.label_selector is not None:
            return labels_match(self.label_selector, labels)
        return True


@dataclass(frozen=True)
class SuppressionRule:
    """抑制规则：``source`` 处于 firing 时抑制 ``target``。

    两侧均通过标签选择器匹配，可跨 GroupKey 生效（上游根因抑制下游告警）。
    """

    source_selector: Mapping[str, str]
    target_selector: Mapping[str, str]
    rule_id: str = ""


@dataclass(frozen=True)
class RecoveryNotice:
    """外部恢复通知（与事件流分开到达，可能迟到）。"""

    alert_id: str
    recovered_at: datetime
    group_key: str
    arrival_at: Optional[datetime] = None
    source: str = "external"

    def effective_arrival(self) -> datetime:
        return self.arrival_at if self.arrival_at is not None else self.recovered_at


@dataclass(frozen=True)
class Episode:
    """一次连续故障：从首次 firing 到 resolved（或被水线超时关闭）。

    快速抖动不会产生新 episode——firing 落在上一 episode 的合并窗口内会被并入。
    """

    episode_id: str
    alert_id: str
    group_key: str
    started_at: datetime
    last_event_at: datetime
    ended_at: Optional[datetime]
    status: EpisodeStatus
    event_ids: Tuple[str, ...]
    flap_count: int
    flap_score: float
    budget_consumed: float
    budget_exceeded: bool
    silenced_transitions: int
    suppressed: bool


@dataclass(frozen=True)
class RecoveryEvidence:
    """恢复证据：resolved 事件、外部恢复通知或水线超时。"""

    alert_id: str
    episode_id: str
    recovered_at: datetime
    source: str
    on_time: bool
    late: bool
    silence_overlap: bool


@dataclass(frozen=True)
class BudgetOverrun:
    """预算超限记录（单告警或 GroupKey 共享预算）。"""

    scope: str
    key: str
    budget: float
    consumed: float
    episode_id: Optional[str]
    at: datetime
    contributing_alerts: Tuple[str, ...] = ()


@dataclass(frozen=True)
class NotificationDecision:
    """针对单个 episode 的通知决策。

    库本身不会发送通知，只产出决策，由调用方决定是否投递。
    """

    alert_id: str
    episode_id: str
    group_key: str
    action: NotifyAction
    blocked: bool
    block_reason: BlockReason
    at: datetime
    suppressing_rule_id: str = ""


@dataclass(frozen=True)
class ErrorGroup:
    """按 GroupKey 聚合的故障分组及根因信息。"""

    group_key: str
    alert_ids: Tuple[str, ...]
    episodes: Tuple[str, ...]
    root_cause_alert_ids: Tuple[str, ...]
    suppressed_alert_ids: Tuple[str, ...]
    total_flap_score: float
    total_budget_consumed: float
    shared_budget: Optional[float]
    over_budget: bool


def labels_match(selector: Mapping[str, str], labels: Mapping[str, str]) -> bool:
    """标签选择器：selector 中的每个键值都必须出现在 labels 中。"""

    return all(labels.get(key) == value for key, value in selector.items())


def merge_intervals(
    intervals: Sequence[Tuple[datetime, datetime]]
) -> List[Tuple[datetime, datetime]]:
    """合并重叠/相接的时间区间，用于多个静默窗口重叠的场景。"""

    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda item: item[0])
    merged: List[Tuple[datetime, datetime]] = [ordered[0]]
    for start, end in ordered[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def is_silenced_at(
    silences: Iterable[Silence],
    alert_id: str,
    labels: Mapping[str, str],
    ts: datetime,
) -> bool:
    """判断某告警在某时刻是否被任意静默窗口覆盖。"""

    return any(silence.covers(alert_id, labels, ts) for silence in silences)


def silence_intervals_for(
    silences: Iterable[Silence],
    alert_id: str,
    labels: Mapping[str, str],
) -> List[Tuple[datetime, datetime]]:
    """取适用于某告警的全部静默区间并合并重叠部分。"""

    intervals = [
        (silence.starts_at, silence.ends_at)
        for silence in silences
        if (
            silence.alert_id == alert_id
            or (
                silence.alert_id is None
                and silence.label_selector is not None
                and labels_match(silence.label_selector, labels)
            )
            or (silence.alert_id is None and silence.label_selector is None)
        )
    ]
    return merge_intervals(intervals)
