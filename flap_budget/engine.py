"""编排引擎：把输入按 GroupKey/告警分组并驱动状态机。

引擎负责状态机之外的全部编排：

* 按 ``group_key`` 与 ``alert_id`` 分组，事件按事件时间重放（支持乱序/迟到标记）；
* 静默窗口匹配（含多窗口重叠，由状态机合并区间）；
* 抑制规则按通知时刻判定——抑制只拦截 firing，恢复通知永远不会被抑制规则隐藏；
* 多根因共享 GroupKey 预算，超限产生 group 级记录；
* 输出错误分组、预算超限与恢复证据。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from .models import (
    AlertEvent,
    AlertState,
    BlockReason,
    BudgetOverrun,
    Episode,
    ErrorGroup,
    NotifyAction,
    RecoveryEvidence,
    RecoveryNotice,
    Silence,
    SuppressionRule,
    is_silenced_at,
    labels_match,
)
from .notifications import (
    NoopNotifier,
    Notifier,
    allowed_decision,
    blocked_decision,
)
from .state_machine import AlertResult, FlapConfig, FlapStateMachine


@dataclass
class EvaluationResult:
    """整次评估的全部输出。"""

    results: Dict[str, AlertResult] = field(default_factory=dict)
    error_groups: Dict[str, ErrorGroup] = field(default_factory=dict)
    overruns: List[BudgetOverrun] = field(default_factory=list)
    recovery_evidence: List[RecoveryEvidence] = field(default_factory=list)
    notification_decisions: List["object"] = field(default_factory=list)
    watermark: Optional[datetime] = None

    def episodes_for(self, group_key: str) -> List[Episode]:
        return [
            episode
            for result in self.results.values()
            if result.group_key == group_key
            for episode in result.episodes
        ]


class FlapBudgetEngine:
    """Flap budget 评估入口。"""

    def __init__(
        self,
        config: Optional[FlapConfig] = None,
        silences: Optional[Sequence[Silence]] = None,
        suppression_rules: Optional[Sequence[SuppressionRule]] = None,
        shared_group_budgets: Optional[Mapping[str, float]] = None,
        notifier: Optional[Notifier] = None,
    ) -> None:
        self.config = config or FlapConfig()
        self.silences: List[Silence] = list(silences or [])
        self.suppression_rules: List[SuppressionRule] = list(suppression_rules or [])
        self.shared_group_budgets: Dict[str, float] = dict(shared_group_budgets or {})
        # 默认 NoopNotifier：库不发送任何通知。
        self.notifier: Notifier = notifier or NoopNotifier()
        self._cached_events: List[AlertEvent] = []

    def evaluate(
        self,
        events: Sequence[AlertEvent],
        notices: Optional[Sequence[RecoveryNotice]] = None,
        watermark: Optional[datetime] = None,
    ) -> EvaluationResult:
        self._cached_events = list(events)
        grouped_events: Dict[str, List[AlertEvent]] = defaultdict(list)
        group_of_alert: Dict[str, str] = {}
        labels_of_alert: Dict[str, Dict[str, str]] = {}
        for event in events:
            grouped_events[event.alert_id].append(event)
            group_of_alert[event.alert_id] = event.group_key
            labels_of_alert.setdefault(event.alert_id, {}).update(dict(event.labels))

        grouped_notices: Dict[str, List[RecoveryNotice]] = defaultdict(list)
        for notice in notices or []:
            grouped_notices[notice.alert_id].append(notice)

        machine = FlapStateMachine(self.config)
        output = EvaluationResult(watermark=watermark)

        for alert_id in sorted(grouped_events):
            result = machine.run(
                grouped_events[alert_id],
                grouped_notices.get(alert_id, []),
                self.silences,
                watermark,
            )
            self._decorate_suppression(result, labels_of_alert[alert_id])
            self._build_decisions(result, labels_of_alert[alert_id])
            output.results[alert_id] = result

        self._build_error_groups(output, group_of_alert, labels_of_alert)
        self._evaluate_group_budgets(output)

        for result in output.results.values():
            output.overruns.extend(result.overruns)
            output.recovery_evidence.extend(result.recovery_evidence)
            output.notification_decisions.extend(result.notification_decisions)
        output.overruns.sort(key=lambda item: (item.at, item.scope, item.key))
        output.recovery_evidence.sort(
            key=lambda item: (item.recovered_at, item.alert_id, item.episode_id)
        )
        self._cached_events = []
        return output

    # ------------------------------------------------------------------
    # 抑制
    # ------------------------------------------------------------------
    def _decorate_suppression(
        self, result: AlertResult, labels: Mapping[str, str]
    ) -> None:
        """标记被抑制的 episode（仅用于统计，不影响恢复证据生成）。"""

        for episode in result.episodes:
            rule = self._matching_rule(labels)
            if rule is None:
                continue
            if self._source_firing_during(rule, episode.started_at, episode.last_event_at):
                result.suppressed_episode_ids.append(episode.episode_id)

    def _matching_rule(
        self, target_labels: Mapping[str, str]
    ) -> Optional[SuppressionRule]:
        for rule in self.suppression_rules:
            if labels_match(rule.target_selector, target_labels):
                return rule
        return None

    def _source_firing_during(
        self,
        rule: SuppressionRule,
        start: datetime,
        end: datetime,
    ) -> bool:
        """source 在 [start, end] 内是否存在 firing 区间。

        用 resolved 事件闭合 firing 区间；没有显式 resolved 时，区间延伸到最后观测。
        """

        sources: Dict[str, List[AlertEvent]] = defaultdict(list)
        for event in self._all_events:
            if labels_match(rule.source_selector, event.labels):
                sources[event.alert_id].append(event)

        for source_events in sources.values():
            ordered = sorted(source_events, key=lambda item: item.ts)
            open_since: Optional[datetime] = None
            for event in ordered:
                if event.state == AlertState.FIRING:
                    if open_since is None:
                        open_since = event.ts
                elif open_since is not None:
                    if open_since <= end and event.ts >= start:
                        return True
                    open_since = None
            if open_since is not None and open_since <= end:
                return True
        return False

    # ------------------------------------------------------------------
    # 通知决策（默认不发送）
    # ------------------------------------------------------------------
    def _build_decisions(
        self, result: AlertResult, labels: Mapping[str, str]
    ) -> None:
        decisions = result.notification_decisions
        episode_by_id = {episode.episode_id: episode for episode in result.episodes}

        # 无 episode 可归属的 resolved（孤儿恢复）：记录为被拦截的恢复决策。
        for evidence in result.recovery_evidence:
            if evidence.episode_id:
                continue
            decision = blocked_decision(
                result.alert_id,
                "",
                result.group_key,
                NotifyAction.RECOVER,
                BlockReason.UNKNOWN_RESOLVE,
                evidence.recovered_at,
            )
            decisions.append(decision)
            self.notifier.send(decision)

        for episode in result.episodes:
            suppressed = episode.episode_id in result.suppressed_episode_ids
            rule = self._matching_rule(labels)

            # firing 通知：依次检查静默、抑制、预算。
            if is_silenced_at(self.silences, result.alert_id, labels, episode.started_at):
                fire_decision = blocked_decision(
                    result.alert_id,
                    episode.episode_id,
                    result.group_key,
                    NotifyAction.FIRE,
                    BlockReason.SILENCED,
                    episode.started_at,
                )
            elif suppressed:
                fire_decision = blocked_decision(
                    result.alert_id,
                    episode.episode_id,
                    result.group_key,
                    NotifyAction.FIRE,
                    BlockReason.SUPPRESSED,
                    episode.started_at,
                    suppressing_rule_id=rule.rule_id if rule else "",
                )
            elif episode.budget_exceeded:
                fire_decision = blocked_decision(
                    result.alert_id,
                    episode.episode_id,
                    result.group_key,
                    NotifyAction.FIRE,
                    BlockReason.BUDGET_EXCEEDED,
                    episode.started_at,
                )
            else:
                fire_decision = allowed_decision(
                    result.alert_id,
                    episode.episode_id,
                    result.group_key,
                    NotifyAction.FIRE,
                    episode.started_at,
                )
            decisions.append(fire_decision)
            self.notifier.send(fire_decision)

            # 恢复通知：仅静默可拦截；抑制规则不得隐藏真正持续故障的恢复。
            if episode.ended_at is None:
                continue
            if is_silenced_at(self.silences, result.alert_id, labels, episode.ended_at):
                recover_decision = blocked_decision(
                    result.alert_id,
                    episode.episode_id,
                    result.group_key,
                    NotifyAction.RECOVER,
                    BlockReason.SILENCED,
                    episode.ended_at,
                )
            else:
                recover_decision = allowed_decision(
                    result.alert_id,
                    episode.episode_id,
                    result.group_key,
                    NotifyAction.RECOVER,
                    episode.ended_at,
                )
            decisions.append(recover_decision)
            self.notifier.send(recover_decision)

        result.notification_decisions = sorted(
            decisions, key=lambda item: (item.at, item.action.value)  # type: ignore[attr-defined]
        )

    # ------------------------------------------------------------------
    # 错误分组与共享预算
    # ------------------------------------------------------------------
    def _build_error_groups(
        self,
        output: EvaluationResult,
        group_of_alert: Mapping[str, str],
        labels_of_alert: Mapping[str, Mapping[str, str]],
    ) -> None:
        members: Dict[str, List[str]] = defaultdict(list)
        for alert_id, group_key in group_of_alert.items():
            members[group_key].append(alert_id)

        for group_key, alert_ids in members.items():
            episodes: List[Episode] = []
            suppressed_ids: List[str] = []
            root_ids: List[str] = []
            total_score = 0.0
            total_budget = 0.0

            for alert_id in sorted(alert_ids):
                result = output.results[alert_id]
                episodes.extend(result.episodes)
                total_score += sum(episode.flap_score for episode in result.episodes)
                total_budget += result.total_budget_consumed
                if result.suppressed_episode_ids:
                    suppressed_ids.append(alert_id)
                else:
                    root_ids.append(alert_id)

            # 全部被抑制时回退：没有明确根因，避免根因列表为空。
            if not root_ids and alert_ids:
                root_ids = sorted(alert_ids)

            shared_budget = self.shared_group_budgets.get(group_key)
            over_budget = (
                shared_budget is not None and total_budget > shared_budget
            )
            output.error_groups[group_key] = ErrorGroup(
                group_key=group_key,
                alert_ids=tuple(sorted(alert_ids)),
                episodes=tuple(
                    sorted((episode.episode_id for episode in episodes))
                ),
                root_cause_alert_ids=tuple(root_ids),
                suppressed_alert_ids=tuple(suppressed_ids),
                total_flap_score=total_score,
                total_budget_consumed=round(total_budget, 9),
                shared_budget=shared_budget,
                over_budget=over_budget,
            )

    def _evaluate_group_budgets(self, output: EvaluationResult) -> None:
        for group_key, group in output.error_groups.items():
            budget = group.shared_budget
            if budget is None:
                continue
            running = 0.0
            overrun_emitted = False
            episodes = sorted(
                output.episodes_for(group_key),
                key=lambda episode: (episode.last_event_at, episode.episode_id),
            )
            contributors: List[str] = []
            for episode in episodes:
                running = round(running + episode.budget_consumed, 9)
                contributors.append(episode.alert_id)
                if not overrun_emitted and running > budget:
                    overrun_emitted = True
                    output.overruns.append(
                        BudgetOverrun(
                            scope="group",
                            key=group_key,
                            budget=budget,
                            consumed=running,
                            episode_id=episode.episode_id,
                            at=episode.last_event_at,
                            contributing_alerts=tuple(sorted(set(contributors))),
                        )
                    )

    @property
    def _all_events(self) -> List[AlertEvent]:
        return self._cached_events
