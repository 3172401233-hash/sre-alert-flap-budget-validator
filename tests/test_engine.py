"""引擎级测试：抑制规则、多根因共享预算、错误分组与不发送通知。"""
from __future__ import annotations

import unittest

from flap_budget.engine import FlapBudgetEngine
from flap_budget.models import (
    BlockReason,
    NotifyAction,
    SuppressionRule,
)
from flap_budget.notifications import LoggingNotifier, NoopNotifier
from flap_budget.state_machine import FlapConfig

from .helpers import firing, resolved, t


class EngineTest(unittest.TestCase):
    def _rule(self) -> SuppressionRule:
        return SuppressionRule(
            source_selector={"role": "root"},
            target_selector={"role": "leaf"},
            rule_id="root-suppresses-leaf",
        )

    def test_suppression_blocks_fire_but_never_hides_recovery(self) -> None:
        events = [
            firing("root", 0, labels={"role": "root"}),
            firing("leaf", 10, labels={"role": "leaf"}),
            resolved("leaf", 200, labels={"role": "leaf"}),
            resolved("root", 210, labels={"role": "root"}),
        ]
        engine = FlapBudgetEngine(
            FlapConfig(), suppression_rules=[self._rule()]
        )
        output = engine.evaluate(events)

        leaf = output.results["leaf"]
        self.assertEqual(leaf.suppressed_episode_ids, ["leaf#ep1"])
        decisions = leaf.notification_decisions
        fire = next(item for item in decisions if item.action == NotifyAction.FIRE)
        recover = next(item for item in decisions if item.action == NotifyAction.RECOVER)
        self.assertTrue(fire.blocked)
        self.assertEqual(fire.block_reason, BlockReason.SUPPRESSED)
        self.assertEqual(fire.suppressing_rule_id, "root-suppresses-leaf")
        # 关键修复点：持续故障的恢复证据与恢复通知不得被抑制规则隐藏。
        self.assertFalse(recover.blocked)
        self.assertEqual(recover.block_reason, BlockReason.NONE)
        self.assertTrue(
            any(
                evidence.episode_id == "leaf#ep1"
                for evidence in leaf.recovery_evidence
            )
        )

    def test_no_suppression_after_source_resolved(self) -> None:
        events = [
            firing("root", 0, labels={"role": "root"}),
            resolved("root", 30, labels={"role": "root"}),
            firing("leaf", 100, labels={"role": "leaf"}),
            resolved("leaf", 120, labels={"role": "leaf"}),
        ]
        engine = FlapBudgetEngine(
            FlapConfig(), suppression_rules=[self._rule()]
        )
        output = engine.evaluate(events)
        leaf = output.results["leaf"]
        self.assertEqual(leaf.suppressed_episode_ids, [])
        fire = next(
            item
            for item in leaf.notification_decisions
            if item.action == NotifyAction.FIRE
        )
        self.assertFalse(fire.blocked)

    def test_error_group_identifies_root_cause_and_shared_budget_overrun(self) -> None:
        events = []
        # 两个根因 + 一个被抑制叶子，同组共享预算 3。
        for index, alert_id in enumerate(("root1", "root2")):
            base = index * 10
            events.extend(
                [
                    firing(alert_id, base, group_key="gX", labels={"role": "root"}),
                    resolved(alert_id, base + 2, group_key="gX", labels={"role": "root"}),
                    firing(alert_id, base + 4, group_key="gX", labels={"role": "root"}),
                    resolved(alert_id, base + 6, group_key="gX", labels={"role": "root"}),
                ]
            )
        events.extend(
            [
                firing("leaf", 1, group_key="gX", labels={"role": "leaf"}),
                resolved("leaf", 7, group_key="gX", labels={"role": "leaf"}),
            ]
        )
        engine = FlapBudgetEngine(
            FlapConfig(episode_budget=99),
            suppression_rules=[self._rule()],
            shared_group_budgets={"gX": 3.0},
        )
        output = engine.evaluate(events)

        group = output.error_groups["gX"]
        self.assertEqual(group.root_cause_alert_ids, ("root1", "root2"))
        self.assertEqual(group.suppressed_alert_ids, ("leaf",))
        # 每个根因 3 次反转、叶子 1 次，共 7 > 共享预算 3。
        self.assertEqual(group.total_budget_consumed, 7.0)
        self.assertTrue(group.over_budget)
        group_overruns = [item for item in output.overruns if item.scope == "group"]
        self.assertEqual(len(group_overruns), 1)
        self.assertIn("root1", group_overruns[0].contributing_alerts)
        self.assertIn("leaf", group_overruns[0].contributing_alerts)

    def test_default_notifier_sends_nothing_and_logging_notifier_records_locally(
        self,
    ) -> None:
        events = [firing("a", 0, group_key="g1"), resolved("a", 10, group_key="g1")]
        engine = FlapBudgetEngine(FlapConfig())
        self.assertIsInstance(engine.notifier, NoopNotifier)
        output = engine.evaluate(events)
        self.assertEqual(len(output.notification_decisions), 2)

        logging_notifier = LoggingNotifier()
        engine2 = FlapBudgetEngine(FlapConfig(), notifier=logging_notifier)
        engine2.evaluate(events)
        # LoggingNotifier 只在进程内记录，仍然没有任何外发通道。
        self.assertEqual(len(logging_notifier.sent), 2)

    def test_unknown_resolve_emits_blocked_recovery_decision(self) -> None:
        events = [
            resolved("a", 0, group_key="g1"),
            firing("a", 10, group_key="g1"),
            resolved("a", 20, group_key="g1"),
        ]
        engine = FlapBudgetEngine(FlapConfig())
        output = engine.evaluate(events)
        blocked = [
            decision
            for decision in output.notification_decisions
            if decision.block_reason == BlockReason.UNKNOWN_RESOLVE
        ]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0].action, NotifyAction.RECOVER)


if __name__ == "__main__":
    unittest.main()
