"""恢复通知乱序、迟到与外部恢复证据测试。"""
from __future__ import annotations

import unittest

from flap_budget.models import EpisodeStatus
from flap_budget.state_machine import FlapConfig, FlapStateMachine

from .helpers import firing, notice, resolved, t


class RecoveryOrderingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = FlapConfig(lateness_tolerance_seconds=60)
        self.machine = FlapStateMachine(self.config)

    def test_late_resolved_event_is_marked(self) -> None:
        events = [
            firing("a", 0),
            resolved("a", 30, arrival_at=200),
        ]
        result = self.machine.run(events)
        self.assertEqual(result.late_events, 1)
        evidence = result.recovery_evidence[0]
        self.assertTrue(evidence.late)
        self.assertFalse(evidence.on_time)
        self.assertEqual(evidence.source, "resolved_event")

    def test_on_time_event_is_not_late(self) -> None:
        events = [firing("a", 0), resolved("a", 30, arrival_at=40)]
        result = self.machine.run(events)
        self.assertEqual(result.late_events, 0)
        self.assertFalse(result.recovery_evidence[0].late)

    def test_events_arriving_out_of_order_are_replayed_by_event_time(self) -> None:
        events = [
            resolved("a", 90, arrival_at=95),
            firing("a", 60, arrival_at=92),
            resolved("a", 30, arrival_at=91),
            firing("a", 0, arrival_at=90),
        ]
        result = self.machine.run(events)
        self.assertEqual(len(result.episodes), 1)
        episode = result.episodes[0]
        self.assertEqual(episode.status, EpisodeStatus.RESOLVED)
        self.assertEqual(episode.started_at, t(0))
        self.assertEqual(episode.ended_at, t(90))
        self.assertEqual(len(episode.event_ids), 4)

    def test_late_external_notice_closes_open_episode(self) -> None:
        events = [firing("a", 0), resolved("a", 20), firing("a", 40)]
        notices = [notice("a", recovered_seconds=120, arrival_seconds=500)]
        result = self.machine.run(events, notices=notices)

        self.assertEqual(len(result.episodes), 1)
        episode = result.episodes[0]
        self.assertEqual(episode.status, EpisodeStatus.RESOLVED)
        self.assertEqual(episode.ended_at, t(120))
        evidence = result.recovery_evidence[-1]
        self.assertEqual(evidence.source, "external")
        self.assertTrue(evidence.late)
        self.assertEqual(evidence.episode_id, episode.episode_id)

    def test_notice_arriving_before_delayed_resolved_event_keeps_one_episode(self) -> None:
        # 恢复通知先到（100s），迟到的 resolved 事件后到（事件时间 110s，到达 400s）。
        events = [
            firing("a", 0, arrival_at=0),
            resolved("a", 110, arrival_at=400),
        ]
        notices = [notice("a", recovered_seconds=100, arrival_seconds=105)]
        result = self.machine.run(events, notices=notices)

        self.assertEqual(len(result.episodes), 1)
        self.assertEqual(result.episodes[0].ended_at, t(110))
        sources = [evidence.source for evidence in result.recovery_evidence]
        self.assertIn("external", sources)
        self.assertIn("resolved_event", sources)

    def test_orphan_notice_without_episode_still_emits_evidence(self) -> None:
        config = FlapConfig(
            episode_merge_seconds=60, lateness_tolerance_seconds=60
        )
        events = [firing("a", 0), resolved("a", 10)]
        notices = [notice("a", recovered_seconds=300, arrival_seconds=305)]
        result = FlapStateMachine(config).run(events, notices=notices)
        orphan = [evidence for evidence in result.recovery_evidence if not evidence.episode_id]
        self.assertEqual(len(orphan), 1)


if __name__ == "__main__":
    unittest.main()
