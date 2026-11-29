"""单条告警的 flap budget 状态机。

状态机在单条告警的时间线上工作，负责：

* episode 边界：resolved 后保留 episode，合并窗口内再次 firing 视为抖动并入，
  只有超过合并窗口的下一次 firing 才开启新 episode，避免抖动产生大量 episode；
* flap 分数：统计滚动 ``flap_window`` 内 firing/resolved 方向反转次数；
* 预算消耗：每次有效（非静默）状态反转消耗 ``transition_cost``，超出 episode
  预算即记录一次超限；
* 恢复证据：resolved 事件、外部恢复通知、水线超时三类证据，迟到会被标记。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

from .models import (
    AlertEvent,
    AlertState,
    BudgetOverrun,
    Episode,
    EpisodeStatus,
    RecoveryEvidence,
    RecoveryNotice,
    Silence,
    silence_intervals_for,
)


@dataclass(frozen=True)
class FlapConfig:
    """状态机参数（秒）。"""

    flap_window_seconds: float = 300.0
    episode_merge_seconds: float = 600.0
    episode_timeout_seconds: float = 3600.0
    transition_cost: float = 1.0
    episode_budget: float = 10.0
    lateness_tolerance_seconds: float = 60.0

    @property
    def flap_window(self) -> timedelta:
        return timedelta(seconds=self.flap_window_seconds)

    @property
    def merge_window(self) -> timedelta:
        return timedelta(seconds=self.episode_merge_seconds)

    @property
    def timeout_window(self) -> timedelta:
        return timedelta(seconds=self.episode_timeout_seconds)

    @property
    def lateness_tolerance(self) -> timedelta:
        return timedelta(seconds=self.lateness_tolerance_seconds)


@dataclass
class _EpisodeBuilder:
    episode_id: str
    alert_id: str
    group_key: str
    started_at: datetime
    last_event_at: datetime
    last_state: AlertState
    event_ids: List[str] = field(default_factory=list)
    transition_times: List[datetime] = field(default_factory=list)
    flap_count: int = 0
    silenced_transitions: int = 0
    budget_consumed: float = 0.0
    budget_exceeded: bool = False
    status: EpisodeStatus = EpisodeStatus.OPEN
    ended_at: Optional[datetime] = None

    @property
    def is_resolved(self) -> bool:
        return self.last_state == AlertState.RESOLVED


@dataclass
class AlertResult:
    """单条告警的完整计算结果（抑制标记与通知决策由引擎补充）。"""

    alert_id: str
    group_key: str
    labels: Dict[str, str]
    episodes: List[Episode] = field(default_factory=list)
    recovery_evidence: List[RecoveryEvidence] = field(default_factory=list)
    overruns: List[BudgetOverrun] = field(default_factory=list)
    notification_decisions: List["object"] = field(default_factory=list)
    suppressed_episode_ids: List[str] = field(default_factory=list)
    unknown_resolves: int = 0
    late_events: int = 0
    latest_flap_score: float = 0.0
    total_budget_consumed: float = 0.0


class FlapStateMachine:
    """按时间线重放一条告警的事件与恢复通知。"""

    def __init__(self, config: Optional[FlapConfig] = None) -> None:
        self.config = config or FlapConfig()

    def run(
        self,
        events: Sequence[AlertEvent],
        notices: Optional[Sequence[RecoveryNotice]] = None,
        silences: Optional[Sequence[Silence]] = None,
        watermark: Optional[datetime] = None,
    ) -> AlertResult:
        if not events:
            raise ValueError("FlapStateMachine.run 需要至少一条 AlertEvent")

        first = events[0]
        labels: Dict[str, str] = dict(first.labels)
        silences = list(silences or [])
        notices = list(notices or [])
        quiet_intervals = silence_intervals_for(silences, first.alert_id, labels)

        result = AlertResult(
            alert_id=first.alert_id, group_key=first.group_key, labels=labels
        )
        ordered_events = sorted(events, key=lambda event: event.ts)
        current: Optional[_EpisodeBuilder] = None
        episode_seq = 0

        timeline: List[Tuple[datetime, int, str, object]] = []
        for index, event in enumerate(ordered_events):
            timeline.append((event.ts, index, "event", event))
        for index, current_notice in enumerate(notices):
            timeline.append(
                (
                    current_notice.recovered_at,
                    len(ordered_events) + index,
                    "notice",
                    current_notice,
                )
            )
        timeline.sort(key=lambda item: (item[0], item[1]))

        def in_silence(ts: datetime) -> bool:
            return any(start <= ts < end for start, end in quiet_intervals)

        def is_late(occurred_at: datetime, arrived_at: datetime) -> bool:
            return arrived_at - occurred_at > self.config.lateness_tolerance

        def finalize(builder: _EpisodeBuilder) -> Episode:
            score = self._score_at(builder.transition_times, builder.last_event_at)
            episode = Episode(
                episode_id=builder.episode_id,
                alert_id=builder.alert_id,
                group_key=builder.group_key,
                started_at=builder.started_at,
                last_event_at=builder.last_event_at,
                ended_at=builder.ended_at,
                status=builder.status,
                event_ids=tuple(builder.event_ids),
                flap_count=builder.flap_count,
                flap_score=score,
                budget_consumed=builder.budget_consumed,
                budget_exceeded=builder.budget_exceeded,
                silenced_transitions=builder.silenced_transitions,
                suppressed=False,
            )
            result.episodes.append(episode)
            result.latest_flap_score = score
            result.total_budget_consumed = round(
                result.total_budget_consumed + builder.budget_consumed, 9
            )
            return episode

        def add_evidence(
            episode_id: str,
            recovered_at: datetime,
            source: str,
            arrived_at: datetime,
        ) -> None:
            late = is_late(recovered_at, arrived_at)
            result.recovery_evidence.append(
                RecoveryEvidence(
                    alert_id=first.alert_id,
                    episode_id=episode_id,
                    recovered_at=recovered_at,
                    source=source,
                    on_time=not late,
                    late=late,
                    silence_overlap=in_silence(recovered_at),
                )
            )

        def charge_transition(builder: _EpisodeBuilder, ts: datetime) -> None:
            if in_silence(ts):
                builder.silenced_transitions += 1
                return
            builder.flap_count += 1
            builder.transition_times.append(ts)
            before = builder.budget_consumed
            builder.budget_consumed = round(
                builder.budget_consumed + self.config.transition_cost, 9
            )
            if (
                before <= self.config.episode_budget
                and builder.budget_consumed > self.config.episode_budget
            ):
                builder.budget_exceeded = True
                result.overruns.append(
                    BudgetOverrun(
                        scope="alert",
                        key=builder.alert_id,
                        budget=self.config.episode_budget,
                        consumed=builder.budget_consumed,
                        episode_id=builder.episode_id,
                        at=ts,
                    )
                )

        def open_episode(event: AlertEvent) -> _EpisodeBuilder:
            nonlocal episode_seq
            episode_seq += 1
            builder = _EpisodeBuilder(
                episode_id="%s#ep%d" % (first.alert_id, episode_seq),
                alert_id=first.alert_id,
                group_key=first.group_key,
                started_at=event.ts,
                last_event_at=event.ts,
                last_state=AlertState.FIRING,
            )
            builder.event_ids.append(_event_ref(event))
            return builder

        for _, _, kind, item in timeline:
            if kind == "notice":
                current_notice = item  # type: RecoveryNotice
                notice_arrival = current_notice.effective_arrival()
                stale_resolved = (
                    current is not None
                    and current.is_resolved
                    and current_notice.recovered_at - current.last_event_at
                    > self.config.merge_window
                )
                if current is None or stale_resolved:
                    add_evidence(
                        current.episode_id if (current is not None and not stale_resolved) else "",
                        current_notice.recovered_at,
                        current_notice.source,
                        notice_arrival,
                    )
                    if current is not None and not stale_resolved:
                        current.ended_at = max(
                            current.ended_at or current_notice.recovered_at,
                            current_notice.recovered_at,
                        )
                        current.last_event_at = max(
                            current.last_event_at, current_notice.recovered_at
                        )
                else:
                    current.last_state = AlertState.RESOLVED
                    end_at = max(current_notice.recovered_at, current.last_event_at)
                    current.ended_at = end_at
                    current.last_event_at = end_at
                    add_evidence(
                        current.episode_id,
                        current_notice.recovered_at,
                        current_notice.source,
                        notice_arrival,
                    )
                continue

            event = item  # type: AlertEvent
            if event.alert_id != first.alert_id:
                raise ValueError("状态机收到了不同 alert_id 的事件")
            arrived_at = event.effective_arrival()
            if is_late(event.ts, arrived_at):
                result.late_events += 1

            if event.state == AlertState.FIRING:
                if current is None:
                    current = open_episode(event)
                    continue

                gap = event.ts - current.last_event_at
                if current.is_resolved and gap > self.config.merge_window:
                    # resolved 后超过合并窗口仍未恢复，旧 episode 以超时关闭。
                    current.status = EpisodeStatus.TIMEOUT_CLOSED
                    if current.ended_at is None:
                        current.ended_at = current.last_event_at
                    finalize(current)
                    add_evidence(
                        current.episode_id,
                        current.last_event_at,
                        "timeout",
                        current.last_event_at,
                    )
                    current = open_episode(event)
                    continue

                if current.is_resolved:
                    # 快速抖动：resolved -> firing 计入一次方向反转并并入同 episode。
                    charge_transition(current, event.ts)
                current.last_state = AlertState.FIRING
                current.status = EpisodeStatus.OPEN
                current.ended_at = None
                current.last_event_at = event.ts
                current.event_ids.append(_event_ref(event))

            else:  # AlertState.RESOLVED
                if current is None:
                    result.unknown_resolves += 1
                    add_evidence("", event.ts, "resolved_event", arrived_at)
                    continue
                if not current.is_resolved:
                    charge_transition(current, event.ts)
                current.last_state = AlertState.RESOLVED
                current.last_event_at = event.ts
                current.ended_at = event.ts
                current.status = EpisodeStatus.RESOLVED
                current.event_ids.append(_event_ref(event))
                add_evidence(
                    current.episode_id, event.ts, "resolved_event", arrived_at
                )

        if current is not None:
            if current.is_resolved:
                current.status = EpisodeStatus.RESOLVED
                if current.ended_at is None:
                    current.ended_at = current.last_event_at
            elif (
                watermark is not None
                and watermark - current.last_event_at > self.config.timeout_window
            ):
                current.status = EpisodeStatus.TIMEOUT_CLOSED
                current.ended_at = current.last_event_at
                add_evidence(
                    current.episode_id,
                    current.last_event_at,
                    "timeout",
                    current.last_event_at,
                )
            finalize(current)

        return result

    def _score_at(
        self, transition_times: Sequence[datetime], now: datetime
    ) -> float:
        """滚动窗口内的有效状态反转次数，即该 episode 当前的 flap 分数。"""

        window_start = now - self.config.flap_window
        return float(sum(1 for ts in transition_times if ts >= window_start))


def _event_ref(event: AlertEvent) -> str:
    return "%s@%s" % (event.state.value, event.ts.isoformat())
