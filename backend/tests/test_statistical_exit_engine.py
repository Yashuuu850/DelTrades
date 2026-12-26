import unittest

from app.services.statistical_exit_engine import (
    ExitSignalThresholds,
    SignalConfirmation,
    decide_exit,
    evaluate_exit_signal,
)


class StatisticalExitEngineTests(unittest.TestCase):
    def test_signal_reports_zscore_reason_and_values(self):
        features = {"available": True, "z_scores": {20: 2.5},
                    "returns": {5: 0.01, 20: 0.02},
                    "volatility": {5: 2.0, 60: 1.0}}
        signal = evaluate_exit_signal(features, thresholds=ExitSignalThresholds(2, 3, 0.5))
        self.assertTrue(signal["generated"])
        self.assertEqual(signal["reason"], "z_score_threshold")
        self.assertEqual(signal["values"]["z_score"], 2.5)

    def test_missing_features_do_not_signal_and_reversal_can_signal(self):
        self.assertFalse(evaluate_exit_signal({"available": False})["generated"])
        signal = evaluate_exit_signal(
            {"available": True, "z_scores": {}, "returns": {5: -0.02, 20: 0.01},
             "volatility": {}},
            thresholds=ExitSignalThresholds(4, 3, 0.01),
        )
        self.assertEqual(signal["reason"], "momentum_reversal")

    def test_confirmation_counts_distinct_valid_observations_only(self):
        confirmer = SignalConfirmation(required_observations=2)
        signal = {"generated": True}
        self.assertEqual(confirmer.observe(1, signal, "a")["count"], 1)
        self.assertFalse(confirmer.observe(1, signal, "a")["confirmed"])
        self.assertTrue(confirmer.observe(1, signal, "b")["confirmed"])
        self.assertEqual(confirmer.observe(1, {"generated": False}, "c")["count"], 0)
        self.assertEqual(confirmer.observe(1, {"generated": True, "valid_observation": False}, "d")["count"], 0)

    def test_decisions_block_unverified_or_invalid_state_and_confirm_exit(self):
        signal = {"generated": True, "reason": "z_score_threshold", "evaluated_at": "now"}
        confirmation = {"confirmed": True}
        self.assertEqual(decide_exit(signal=signal, confirmation=confirmation, trade_state="open",
                                     quote_valid=False, position_verified=True)["decision"], "BLOCKED")
        self.assertEqual(decide_exit(signal=signal, confirmation=confirmation, trade_state="open",
                                     quote_valid=True, position_verified=False)["decision"], "BLOCKED")
        self.assertEqual(decide_exit(signal=signal, confirmation=confirmation, trade_state="closed",
                                     quote_valid=True, position_verified=True)["decision"], "BLOCKED")
        self.assertEqual(decide_exit(signal=signal, confirmation=confirmation, trade_state="open",
                                     quote_valid=True, position_verified=True)["decision"], "EXIT_CONFIRMED")


if __name__ == "__main__":
    unittest.main()
