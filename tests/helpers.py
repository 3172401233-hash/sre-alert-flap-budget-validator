"""测试公共工具。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flap_budget.models import AlertEvent, AlertState, RecoveryNotice

BASE = datetime(2026, 11, 30, 0, 0, 0, tzinfo=timezone.utc)


def t(seconds: float) -> datetime:
    return BASE + timedelta(seconds=seconds)


def firing(
    alert_id: str,
    seconds: float,
    group_key: str = "g1",
    labels=None,
    arrival_at=None,
) -> AlertEvent:
    return AlertEvent(
        alert_id=alert_id,
        state=AlertState.FIRING,
        ts=t(seconds),
        group_key=group_key,
        labels=labels or {},
        arrival_at=t(arrival_at) if arrival_at is not None else None,
    )


def resolved(
    alert_id: str,
    seconds: float,
    group_key: str = "g1",
    labels=None,
    arrival_at=None,
) -> AlertEvent:
    return AlertEvent(
        alert_id=alert_id,
        state=AlertState.RESOLVED,
        ts=t(seconds),
        group_key=group_key,
        labels=labels or {},
        arrival_at=t(arrival_at) if arrival_at is not None else None,
    )


def notice(
    alert_id: str,
    recovered_seconds: float,
    group_key: str = "g1",
    arrival_seconds=None,
    source: str = "external",
) -> RecoveryNotice:
    return RecoveryNotice(
        alert_id=alert_id,
        recovered_at=t(recovered_seconds),
        group_key=group_key,
        arrival_at=t(arrival_seconds) if arrival_seconds is not None else None,
        source=source,
    )
