import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from app.services.option_quote_store import OptionQuote
from app.services.statistical_exit_valuation import LegValuationInput, PositionValuationInput, value_position


NOW = datetime.now(timezone.utc)


def leg(symbol, *, bid=10, ask=11, bid_size=10, qty=2, entry_qty=3,
        entry=8, multiplier=0.1, entry_fees=0.2, exit_costs=0.1,
        age=1, depth=()):
    stamp = NOW - timedelta(seconds=age)
    quote = OptionQuote(symbol, bid, bid_size, ask, 20, stamp, stamp, NOW - timedelta(seconds=age),
                        100, update_identity=(int(stamp.timestamp() * 1_000_000), bid, bid_size, ask, 20))
    return LegValuationInput(symbol, entry, entry_qty, qty, multiplier, entry_fees,
                             quote, depth, exit_costs)


def position(call=None, put=None, verified=True, snapshot_age=1):
    return PositionValuationInput(7, call or leg("C-BTC-100000-261231"),
                                  put or leg("P-BTC-100000-261231"), verified,
                                  NOW - timedelta(seconds=snapshot_age))


class ExitValuationTests(unittest.TestCase):
    def test_per_leg_and_combined_use_actual_unequal_quantities(self):
        result = value_position(position(call=leg("C", qty=2, entry_qty=4),
                                         put=leg("P", qty=3, entry_qty=3, bid=9)),
                                now=NOW, max_quote_age_seconds=8)
        self.assertTrue(result["available"])
        self.assertAlmostEqual(result["call"]["gross_liquidation_value"], 2.0)
        self.assertAlmostEqual(result["put"]["gross_liquidation_value"], 2.7)
        self.assertAlmostEqual(result["combined_gross_liquidation_value"], 4.7)
        self.assertTrue(result["net_pnl_available"])

    def test_unknown_fees_leave_net_pnl_unknown(self):
        result = value_position(position(call=leg("C", entry_fees=None),
                                         put=leg("P")), now=NOW, max_quote_age_seconds=8)
        self.assertTrue(result["available"])
        self.assertFalse(result["net_pnl_available"])
        self.assertIsNone(result["combined_net_unrealised_pnl"])

    def test_insufficient_top_bid_depth_reports_residual_and_no_full_value(self):
        result = value_position(position(call=leg("C", qty=5, entry_qty=5, bid_size=2),
                                         put=leg("P")), now=NOW, max_quote_age_seconds=8)
        self.assertFalse(result["available"])
        self.assertEqual(result["call"]["reason"], "insufficient_bid_depth")
        self.assertEqual(result["call"]["available_executable_quantity"], 2)
        self.assertEqual(result["call"]["residual_quantity"], 3)
        self.assertIsNone(result["combined_gross_liquidation_value"])

    def test_depth_levels_value_across_prices_only_if_full_quantity_covered(self):
        levels = ((10, 1), (9, 2))
        result = value_position(position(call=leg("C", qty=3, entry_qty=3, bid_size=1, depth=levels)),
                                now=NOW, max_quote_age_seconds=8)
        self.assertTrue(result["available"])
        self.assertAlmostEqual(result["call"]["gross_liquidation_value"], 2.8)

    def test_stale_quote_and_unverified_position_suppress_valuation(self):
        stale = value_position(position(call=leg("C", age=10)), now=NOW, max_quote_age_seconds=8)
        self.assertFalse(stale["available"])
        self.assertEqual(stale["call"]["reason"], "stale_or_future_quote")
        unknown = value_position(position(verified=False), now=NOW, max_quote_age_seconds=8)
        self.assertEqual(unknown["reason"], "exchange_position_unverified")

    def test_symbol_mismatch_invalid_multiplier_and_quantity_conflict_are_rejected(self):
        mismatch = value_position(position(call=replace(leg("OTHER"), symbol="C")), now=NOW,
                                  max_quote_age_seconds=8)
        self.assertEqual(mismatch["call"]["reason"], "quote_symbol_mismatch")
        invalid_multiplier = value_position(position(call=leg("C", multiplier=0)), now=NOW,
                                            max_quote_age_seconds=8)
        self.assertEqual(invalid_multiplier["call"]["reason"], "missing_or_invalid_entry_or_multiplier")
        conflict = value_position(position(call=leg("C", qty=4, entry_qty=3)), now=NOW,
                                  max_quote_age_seconds=8)
        self.assertEqual(conflict["call"]["reason"], "invalid_or_inconsistent_quantity")

    def test_malformed_quote_values_suppress_valuation_without_raising(self):
        crossed = value_position(position(call=leg("C", bid=12, ask=11)), now=NOW,
                                 max_quote_age_seconds=8)
        self.assertFalse(crossed["available"])
        malformed = value_position(position(call=leg("C", bid="bad")), now=NOW,
                                   max_quote_age_seconds=8)
        self.assertFalse(malformed["available"])


if __name__ == "__main__":
    unittest.main()
