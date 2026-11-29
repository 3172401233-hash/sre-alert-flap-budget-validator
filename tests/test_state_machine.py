"""短时抖动、预算超限、episode 合并与水线超时测试。"""
from __future__ import annotations

import unittest

from flap_budget.models import AlertState, EpisodeStatus
from flap_budget.state_machine import FlapConfig, FlapStateMachine

from .helpers import firing, resolved, t


class FlapStateMachineTest(unittest.TestCase):
    def setUp(self) -> None:
        # 300s 抖动窗口、600s episode 合并窗口、每次反转消耗 1、episode 预算 3。
        self.config = FlapConfig(
            flap_window_seconds=300,
            episode_merge_seconds=600,
            episode_timeout_seconds=1200,
            transition_cost=1,
            episode_budget=3,
        )
        self.machine = FlapStateMachine(self.config)

    def test_rapid_flap_keeps_single_episode(self) -> None:
        events = [
            firing("a", 0),
            resolved("a", 20),
            firing("a", 40),
            resolved("a", 60),
            firing("a", 80),
            resolved("a", 100),
        ]
        result = self.machine.run(events)

        self.assertEqual(len(result.episodes), 1)
        episode = result.episodes[0]
        self.assertEqual(episode.status, EpisodeStatus.RESOLVED)
        self.assertEqual(episode.started_at, t(0))
        self.assertEqual(episode.ended_at, t(100))
        # 5 次方向反转（R、F、R、F、R），都计入 flap 分数与预算。
        self.assertEqual(episode.flap_count, 5)
        self.assertEqual(episode.flap_score, 5.0)
        self.assertEqual(episode.budget_consumed, 5.0)
        self.assertTrue(episode.budget_exceeded)
        self.assertEqual(len(episode.event_ids), 6)
        self.assertEqual(len(result.overruns), 1)
        self.assertEqual(result.overruns[0].scope, "alert")
        self.assertEqual(result.overruns[0].consumed, 4.0)

    def test_flap_score_uses_rolling_window(self) -> None:
        events = [
            firing("a", 0),
            resolved("a", 5),
            firing("a", 10),
            resolved("a", 15),
            firing("a", 350),
            resolved("a", 360),
        ]
        result = self.machine.run(events)
        self.assertEqual(len(result.episodes), 1)
        episode = result.episodes[0]
        # 最后一次反转在 360s，滚动 300s 窗口 [60, 360] 排除 5/10/15s 的早期反转，
        # 仅覆盖 350/360 两次。
        self.assertEqual(episode.flap_count, 5)
        self.assertEqual(episode.flap_score, 2.0)

    def test_gap_beyond_merge_window_opens_new_episode(self) -> None:
        events = [
            firing("a", 0),
            resolved("a", 10),
            firing("a", 50),
            resolved("a", 60),
            firing("a", 1000),
            resolved("a", 1010),
        ]
        result = self.machine.run(events)
        self.assertEqual([ep.episode_id for ep in result.episodes], ["a#ep1", "a#ep2"])
        self.assertEqual(result.episodes[0].ended_at, t(60))
        # 旧 episode 在合并窗口外被新 firing 顶掉，按超时关闭。
        self.assertEqual(result.episodes[0].status, EpisodeStatus.TIMEOUT_CLOSED)
        self.assertEqual(result.episodes[1].started_at, t(1000))
        self.assertEqual(result.episodes[1].status, EpisodeStatus.RESOLVED)

    def test_unmatched_resolved_is_counted_as_unknown(self) -> None:
        events = [resolved("a", 5), firing("a", 10), resolved("a", 20)]
        result = self.machine.run(events)
        self.assertEqual(result.unknown_resolves, 1)
        self.assertEqual(len(result.episodes), 1)
        orphan = [evidence for evidence in result.recovery_evidence if not evidence.episode_id]
        self.assertEqual(len(orphan), 1)
        self.assertEqual(orphan[0].recovered_at, t(5))

    def test_watermark_timeout_closes_stale_open_episode(self) -> None:
        events = [firing("a", 0), resolved("a", 10), firing("a", 20)]
        # 最后事件在 20s，水线 2000s，远超 1200s 超时窗口。
        result = self.machine.run(events, watermark=t(2000))
        self.assertEqual(len(result.episodes), 1)
        episode = result.episodes[0]
        self.assertEqual(episode.status, EpisodeStatus.TIMEOUT_CLOSED)
        self.assertEqual(episode.ended_at, t(20))
        timeout_evidence = [
            evidence
            for evidence in result.recovery_evidence
            if evidence.source == "timeout"
        ]
        self.assertEqual(len(timeout_evidence), 1)

    def test_open_episode_within_timeout_stays_open(self) -> None:
        events = [firing("a", 0)]
        result = self.machine.run(events, watermark=t(100))
        self.assertEqual(result.episodes[0].status, EpisodeStatus.OPEN)
        self.assertIsNone(result.episodes[0].ended_at)

    def test_duplicate_same_state_does_not_charge_budget(self) -> None:
        events = [
            firing("a", 0),
            firing("a", 5),
            firing("a", 9),
            resolved("a", 30),
        ]
        result = self.machine.run(events)
        episode = result.episodes[0]
        self.assertEqual(episode.flap_count, 1)
        self.assertEqual(episode.budget_consumed, 1.0)
        self.assertFalse(episode.budget_exceeded)

    def test_replay_accepts_unsorted_events(self) -> None:
        events = [
            resolved("a", 100),
            firing("a", 0),
            firing("a", 80),
            resolved("a", 30),
        ]
        result = self.machine.run(events)
        self.assertEqual(len(result.episodes), 1)
        self.assertEqual(result.episodes[0].ended_at, t(100))


if __name__ == "__main__":
    unittest.main()
