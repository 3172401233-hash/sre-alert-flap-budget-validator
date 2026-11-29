"""静默窗口（含多窗口重叠）测试。"""
from __future__ import annotations

import unittest

from flap_budget.models import BlockReason, NotifyAction, Silence
from flap_budget.state_machine import FlapConfig, FlapStateMachine

from .helpers import firing, resolved, t


class SilenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = FlapConfig(episode_budget=5)
        self.machine = FlapStateMachine(self.config)

    def test_transitions_inside_silence_do_not_consume_budget(self) -> None:
        events = [
            firing("a", 0),
            resolved("a", 20),
            firing("a", 40),
            resolved("a", 60),
            firing("a", 80),
            resolved("a", 100),
        ]
        silences = [Silence(starts_at=t(10), ends_at=t(90))]
        result = self.machine.run(events, silences=silences)
        episode = result.episodes[0]
        # 20/40/60/80 四处反转落在静默内；只有 100s 的 resolved 计费。
        self.assertEqual(episode.silenced_transitions, 4)
        self.assertEqual(episode.flap_count, 1)
        self.assertEqual(episode.budget_consumed, 1.0)
        self.assertFalse(episode.budget_exceeded)

    def test_overlapping_silence_windows_are_merged(self) -> None:
        events = [
            firing("a", 0),
            resolved("a", 25),
            firing("a", 55),
            resolved("a", 80),
        ]
        silences = [
            Silence(starts_at=t(0), ends_at=t(40)),
            Silence(starts_at=t(30), ends_at=t(70)),
        ]
        result = self.machine.run(events, silences=silences)
        episode = result.episodes[0]
        # 25s、55s 均被合并后的静默区间覆盖；80s 恢复计费。
        self.assertEqual(episode.silenced_transitions, 2)
        self.assertEqual(episode.budget_consumed, 1.0)

    def test_label_selector_silence_matches_only_target_alert(self) -> None:
        events_a = [
            firing("a", 0, labels={"env": "prod"}),
            resolved("a", 20, labels={"env": "prod"}),
        ]
        events_b = [
            firing("b", 0, labels={"env": "dev"}),
            resolved("b", 20, labels={"env": "dev"}),
        ]
        silences = [Silence(starts_at=t(0), ends_at=t(100), label_selector={"env": "prod"})]

        result_a = FlapStateMachine().run(events_a, silences=silences)
        result_b = FlapStateMachine().run(events_b, silences=silences)
        self.assertEqual(result_a.episodes[0].silenced_transitions, 1)
        self.assertEqual(result_b.episodes[0].silenced_transitions, 0)

    def test_recovery_inside_silence_is_marked(self) -> None:
        events = [firing("a", 0), resolved("a", 50)]
        silences = [Silence(starts_at=t(40), ends_at=t(80))]
        result = self.machine.run(events, silences=silences)
        evidence = result.recovery_evidence[0]
        self.assertTrue(evidence.silence_overlap)

    def test_firing_fully_inside_silence_blocks_fire_decision(self) -> None:
        from flap_budget.engine import FlapBudgetEngine

        events = [firing("a", 50), resolved("a", 120)]
        silences = [Silence(starts_at=t(40), ends_at=t(80))]
        engine = FlapBudgetEngine(FlapConfig(), silences=silences)
        output = engine.evaluate(events)
        decisions = output.results["a"].notification_decisions

        fire = next(decision for decision in decisions if decision.action == NotifyAction.FIRE)
        recover = next(
            decision for decision in decisions if decision.action == NotifyAction.RECOVER
        )
        self.assertTrue(fire.blocked)
        self.assertEqual(fire.block_reason, BlockReason.SILENCED)
        # 恢复发生在静默外，必须放行。
        self.assertFalse(recover.blocked)


if __name__ == "__main__":
    unittest.main()
