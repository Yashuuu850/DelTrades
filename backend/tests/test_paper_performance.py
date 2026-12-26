import json
import unittest
from types import SimpleNamespace

from app.services.paper_performance import build_paper_performance


def signal(decision="HOLD", reason="z_score_threshold"):
    return {"reason": reason, "decision": {"decision": decision}}


def fill(symbol, quantity, price, entry_price, pnl, timestamp):
    return {"symbol": symbol, "quantity": quantity, "price": price,
            "entry_price": entry_price, "gross_realised_pnl": pnl,
            "net_realised_pnl": None, "fees": None, "timestamp": timestamp}


def trade(trade_id, strategy, status, pnl, signals, exits):
    return SimpleNamespace(
        id=trade_id, exit_strategy=strategy, paper_exit_status=status,
        paper_realised_gross_pnl=pnl, paper_realised_net_pnl=None,
        paper_signal_log=json.dumps(signals), paper_exit_log=json.dumps(exits),
    )


class PaperPerformanceTests(unittest.TestCase):
    def test_completed_wins_losses_and_grouping_exclude_partial_exits(self):
        records = [
            trade(1, "statistical", "filled", 1.0,
                  [signal("BLOCKED"), signal("EXIT_CONFIRMED")],
                  [{"mode": "paper", "status": "filled", "reason": "z_score_threshold",
                    "fills": [fill("C", 1, 11, 10, 1, "2026-01-02T00:00:00+00:00")]}]),
            trade(2, "target_or_stop", "filled", -2.0, [],
                  [{"mode": "paper", "status": "filled", "fills": [
                      fill("P", 2, 8, 9, -2, "2026-01-03T00:00:00+00:00")]}]),
            trade(3, "statistical", "partial", 9.0, [signal("EXIT_CANDIDATE")],
                  [{"mode": "paper", "status": "partial", "fills": [
                      fill("C", 1, 12, 10, 2, "2026-01-04T00:00:00+00:00")]}]),
            trade(4, "statistical", None, None, [signal("BLOCKED", "position_unverified")], []),
        ]
        report = build_paper_performance(records)
        self.assertEqual(report["total_exit_signals"], 4)
        self.assertEqual(report["blocked_exit_signals"], 2)
        self.assertEqual(report["total_paper_exits"], 2)
        self.assertEqual(report["incomplete_paper_exits"], 1)
        self.assertEqual(report["winning_paper_exits"], 1)
        self.assertEqual(report["losing_paper_exits"], 1)
        self.assertEqual(report["gross_realised_pnl"], -1.0)
        self.assertIsNone(report["net_realised_pnl"])
        self.assertTrue(report["fees_unknown"])
        groups = {group["exit_condition"]: group for group in report["grouped_by_exit_condition"]}
        self.assertEqual(groups["statistical"]["completed_exits"], 1)
        self.assertEqual(groups["statistical"]["incomplete_exits"], 1)
        self.assertEqual(groups["target_or_stop"]["losing_exits"], 1)
        self.assertFalse(report["recent_paper_exits"][0]["complete"])

    def test_missing_pnl_is_unknown_and_legacy_or_malformed_logs_are_safe(self):
        complete_without_pnl = trade(
            8, None, "filled", None, [],
            [{"mode": "paper", "status": "filled", "fills": [
                fill("C", 1, 10, None, None, "2026-01-05T00:00:00+00:00")] }],
        )
        legacy = SimpleNamespace(id=9, exit_strategy=None, paper_exit_status=None,
                                 paper_signal_log="not-json", paper_exit_log="{}")
        report = build_paper_performance([complete_without_pnl, legacy])
        self.assertEqual(report["total_paper_exits"], 1)
        self.assertIsNone(report["gross_realised_pnl"])
        self.assertEqual(report["gross_pnl_unknown_completed_exits"], 1)
        self.assertEqual(report["winning_paper_exits"], 0)
        self.assertEqual(report["losing_paper_exits"], 0)
        self.assertEqual(len(report["recent_paper_exits"]), 1)
        self.assertEqual(report["grouped_by_exit_condition"][0]["exit_condition"], "unknown")

    def test_historical_exit_events_sort_by_timestamp_and_respect_limit(self):
        historical = trade(10, "statistical", "filled", 0.0, [], [
            {"mode": "paper", "status": "filled", "fills": [
                fill("C", 1, 10, 10, 0, "2025-01-01T00:00:00+00:00")]},
            {"mode": "paper", "status": "partial", "fills": [
                fill("P", 1, 9, 10, -1, "2025-02-01T00:00:00+00:00")]},
        ])
        report = build_paper_performance([historical], recent_limit=1)
        self.assertEqual(len(report["recent_paper_exits"]), 1)
        self.assertEqual(report["recent_paper_exits"][0]["timestamp"], "2025-02-01T00:00:00+00:00")

    def test_reliability_summary_detects_malformed_and_duplicate_persisted_records(self):
        repeated = SimpleNamespace(
            id=12, exit_strategy="statistical", paper_exit_status="partial",
            paper_realised_gross_pnl=None, paper_realised_net_pnl=None,
            paper_signal_log=json.dumps([
                {"observation_id": "q1"}, {"observation_id": "q1"},
            ]),
            paper_exit_log=json.dumps([
                {"mode": "paper", "status": "partial", "observation_id": "q2",
                 "fills": [{"symbol": "C", "quantity": 1, "price": 10}]},
                {"mode": "paper", "status": "partial", "observation_id": "q2",
                 "fills": [{"symbol": "C", "quantity": 1, "price": 10}]},
            ]),
        )
        malformed = SimpleNamespace(id=13, exit_strategy=None, paper_exit_status=None,
                                    paper_signal_log="bad", paper_exit_log="bad")
        reliability = build_paper_performance([repeated, malformed])["reliability_summary"]
        self.assertEqual(reliability["duplicate_signal_observations"], 1)
        self.assertEqual(reliability["duplicate_paper_exit_observations"], 1)
        self.assertEqual(reliability["duplicate_paper_fills"], 1)
        self.assertEqual(reliability["malformed_signal_logs"], 1)
        self.assertEqual(reliability["malformed_exit_logs"], 1)
        self.assertFalse(reliability["records_recoverable"])
        self.assertFalse(reliability["long_duration_reliability_claimed"])


if __name__ == "__main__":
    unittest.main()
