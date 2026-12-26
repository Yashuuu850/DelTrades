import unittest
from datetime import datetime, timedelta, timezone

from app.services.statistical_engine import (
    PriceObservation,
    bid_ask_spread,
    calculate_combined_position,
    calculate_leg_position,
    classify_volatility_regime,
    fractional_rate_of_change as _fractional_rate_of_change,
    momentum as _momentum,
    preceding_z_score as _preceding_z_score,
    quote_is_fresh,
    rolling_mean as _rolling_mean,
    rolling_statistics as _rolling_statistics,
    rolling_stddev as _rolling_stddev,
    volatility_ratio as _volatility_ratio,
)


BASE = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
MAX_GAP = 10


def _with_age(kwargs):
    kwargs.setdefault("max_age_seconds", MAX_GAP)
    return kwargs


def rolling_mean(*args, **kwargs):
    return _rolling_mean(*args, **_with_age(kwargs))


def rolling_stddev(*args, **kwargs):
    return _rolling_stddev(*args, **_with_age(kwargs))


def rolling_statistics(*args, **kwargs):
    return _rolling_statistics(*args, **_with_age(kwargs))


def preceding_z_score(*args, **kwargs):
    return _preceding_z_score(*args, **_with_age(kwargs))


def momentum(*args, **kwargs):
    return _momentum(*args, **_with_age(kwargs))


def fractional_rate_of_change(*args, **kwargs):
    return _fractional_rate_of_change(*args, **_with_age(kwargs))


def volatility_ratio(*args, **kwargs):
    return _volatility_ratio(*args, **_with_age(kwargs))


def series(values, *, start=BASE, step=1):
    return [PriceObservation(start + timedelta(seconds=i * step), value)
            for i, value in enumerate(values)]


def evaluation_time(points):
    return points[-1].timestamp if points else BASE


class StatisticalEngineTests(unittest.TestCase):
    def test_all_rolling_means_and_population_standard_deviations(self):
        points = series(list(range(1, 61)))
        stats = rolling_statistics(points, max_gap_seconds=MAX_GAP, now=evaluation_time(points))
        self.assertEqual(stats[5]["mean"], 58.0)
        self.assertEqual(stats[20]["mean"], 50.5)
        self.assertEqual(stats[60]["mean"], 30.5)
        self.assertAlmostEqual(stats[5]["stddev"], ((5**2 - 1) / 12) ** 0.5)
        self.assertAlmostEqual(stats[20]["stddev"], ((20**2 - 1) / 12) ** 0.5)
        self.assertAlmostEqual(stats[60]["stddev"], ((60**2 - 1) / 12) ** 0.5)

    def test_warmup_requirements_for_5_20_60_and_zscore(self):
        for window in (5, 20, 60):
            points = series([float(x) for x in range(1, window)])
            self.assertIsNone(rolling_mean(points, window, max_gap_seconds=MAX_GAP,
                                           now=evaluation_time(points)))
            self.assertIsNone(rolling_stddev(points, window, max_gap_seconds=MAX_GAP,
                                             now=evaluation_time(points)))
        five = series([1, 2, 3, 4, 5])
        self.assertIsNone(preceding_z_score(five, 5, max_gap_seconds=MAX_GAP,
                                            now=evaluation_time(five)))
        six = series([1, 2, 3, 4, 5, 6])
        self.assertAlmostEqual(preceding_z_score(six, 5, max_gap_seconds=MAX_GAP,
                                                 now=evaluation_time(six)), 3 / (2**0.5))

    def test_zscore_uses_only_preceding_points_and_handles_zero_std(self):
        constant = series([3, 3, 3, 3, 3, 100])
        self.assertIsNone(preceding_z_score(constant, 5, max_gap_seconds=MAX_GAP,
                                            now=evaluation_time(constant)))
        points = series([2, 4, 6, 8, 10, 12])
        score = preceding_z_score(points, 5, max_gap_seconds=MAX_GAP,
                                  now=evaluation_time(points))
        self.assertAlmostEqual(score, (12 - 6) / (8**0.5))
        # A future point only changes the score for that new point.
        extended = points + [PriceObservation(BASE + timedelta(seconds=6), 1000)]
        self.assertAlmostEqual(preceding_z_score(extended, 5, max_gap_seconds=MAX_GAP,
                                                  now=evaluation_time(extended)),
                               (1000 - 8) / (8**0.5))
        self.assertAlmostEqual(preceding_z_score(points, 5, max_gap_seconds=MAX_GAP,
                                                 now=evaluation_time(points)), score)

    def test_extreme_finite_prices_do_not_crash_zscore(self):
        points = series([1e308, 1e308, 1e308, 1e308, 1e308, 1e308])
        result = preceding_z_score(points, 5, max_gap_seconds=MAX_GAP,
                                   now=evaluation_time(points))
        self.assertTrue(result is None or result == 0)
        self.assertEqual(rolling_mean(points, 5, max_gap_seconds=MAX_GAP,
                                      now=evaluation_time(points)), 1e308)
        self.assertEqual(rolling_stddev(points, 5, max_gap_seconds=MAX_GAP,
                                        now=evaluation_time(points)), 0)
        tiny_to_huge = series([1e-308, 1e308])
        self.assertIsNone(fractional_rate_of_change(
            tiny_to_huge, max_gap_seconds=MAX_GAP, now=evaluation_time(tiny_to_huge)))

    def test_momentum_roc_and_lookback_indexing(self):
        points = series([10, 12, 15])
        self.assertEqual(momentum(points, 2, max_gap_seconds=MAX_GAP,
                                  now=evaluation_time(points)), 5)
        self.assertAlmostEqual(fractional_rate_of_change(points, 2, max_gap_seconds=MAX_GAP,
                                                         now=evaluation_time(points)), 0.5)
        self.assertIsNone(momentum(points[:2], 2, max_gap_seconds=MAX_GAP,
                                   now=evaluation_time(points[:2])))
        self.assertIsNone(fractional_rate_of_change(points[:2], 2, max_gap_seconds=MAX_GAP,
                                                    now=evaluation_time(points[:2])))

    def test_missing_observations_break_continuity_instead_of_compacting(self):
        points = series([1, None, 3, 5])
        now = evaluation_time(points)
        self.assertIsNone(rolling_mean(points, 3, max_gap_seconds=MAX_GAP, now=now))
        self.assertIsNone(momentum(points, 2, max_gap_seconds=MAX_GAP, now=now))
        self.assertIsNone(fractional_rate_of_change(points, 2, max_gap_seconds=MAX_GAP, now=now))

    def test_long_gap_resets_history_and_requires_new_warmup(self):
        points = [PriceObservation(BASE, 1), PriceObservation(BASE + timedelta(seconds=1), 2),
                  PriceObservation(BASE + timedelta(seconds=100), 3),
                  PriceObservation(BASE + timedelta(seconds=101), 4)]
        now = evaluation_time(points)
        self.assertIsNone(rolling_mean(points, 3, max_gap_seconds=MAX_GAP, now=now))
        self.assertIsNone(momentum(points, 2, max_gap_seconds=MAX_GAP, now=now))

    def test_missing_gap_limit_is_unavailable_and_invalid_order_is_rejected(self):
        points = series([1, 2, 3])
        self.assertIsNone(rolling_mean(points, 2, now=evaluation_time(points)))
        duplicate = points + [PriceObservation(points[-1].timestamp, 4)]
        with self.assertRaises(ValueError):
            rolling_mean(duplicate, 2, max_gap_seconds=MAX_GAP, now=evaluation_time(duplicate))
        out_of_order = [points[1], points[0]]
        with self.assertRaises(ValueError):
            rolling_mean(out_of_order, 1, max_gap_seconds=MAX_GAP, now=BASE + timedelta(seconds=2))
        future = [PriceObservation(BASE + timedelta(seconds=5), 1)]
        with self.assertRaises(ValueError):
            rolling_mean(future, 1, max_gap_seconds=MAX_GAP, now=BASE)

    def test_stale_latest_observation_makes_statistics_unavailable(self):
        points = series([1, 2, 3])
        now = evaluation_time(points) + timedelta(seconds=6)
        self.assertIsNone(rolling_mean(points, 2, max_gap_seconds=MAX_GAP,
                                       max_age_seconds=5, now=now))
        self.assertIsNone(momentum(points, 1, max_gap_seconds=MAX_GAP,
                                   max_age_seconds=5, now=now))

    def test_volatility_ratio_and_regime_threshold_boundaries(self):
        points = series([float(x) for x in range(1, 61)])
        expected = rolling_stddev(points[-5:], 5, max_gap_seconds=MAX_GAP,
                                  now=evaluation_time(points)) / rolling_stddev(
                                      points, 60, max_gap_seconds=MAX_GAP, now=evaluation_time(points))
        self.assertAlmostEqual(volatility_ratio(points, 5, 60, max_gap_seconds=MAX_GAP,
                                                now=evaluation_time(points)), expected)
        flat = series([2] * 60)
        self.assertIsNone(volatility_ratio(flat, 5, 60, max_gap_seconds=MAX_GAP,
                                           now=evaluation_time(flat)))
        self.assertEqual(classify_volatility_regime(0.5, 0.5, 1.5), "normal")
        self.assertEqual(classify_volatility_regime(0.49, 0.5, 1.5), "low")
        self.assertEqual(classify_volatility_regime(1.5, 0.5, 1.5), "normal")
        self.assertEqual(classify_volatility_regime(1.51, 0.5, 1.5), "high")
        self.assertIsNone(classify_volatility_regime(None, 0.5, 1.5))
        with self.assertRaises(ValueError):
            classify_volatility_regime(1, 1, 1)

    def test_freshness_and_spread_validation(self):
        now = BASE
        self.assertTrue(quote_is_fresh(now - timedelta(seconds=5), now, 5))
        self.assertFalse(quote_is_fresh(now - timedelta(seconds=6), now, 5))
        self.assertFalse(quote_is_fresh(now + timedelta(seconds=1), now, 5))
        self.assertFalse(quote_is_fresh(None, now, 5))
        spread = bid_ask_spread(9, 11, quote_timestamp=now, now=now,
                                max_quote_age_seconds=5)
        self.assertEqual(spread, {"spread": 2, "midpoint": 10, "spread_percent": 20})
        self.assertIsNone(bid_ask_spread(None, 11, quote_timestamp=now, now=now,
                                         max_quote_age_seconds=5))
        self.assertIsNone(bid_ask_spread(9, 11, quote_timestamp=now - timedelta(seconds=6),
                                         now=now, max_quote_age_seconds=5))
        for bid, ask in ((0, 1), (-1, 2), (float("nan"), 1), (1, float("inf"))):
            with self.subTest(bid=bid, ask=ask), self.assertRaises(ValueError):
                bid_ask_spread(bid, ask, quote_timestamp=now, now=now,
                               max_quote_age_seconds=5)
        with self.assertRaises(ValueError):
            bid_ask_spread(11, 10, quote_timestamp=now, now=now,
                           max_quote_age_seconds=5)

    def test_invalid_prices_and_configuration(self):
        for bad in (0, -1, float("nan"), float("inf")):
            points = series([1, bad])
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rolling_mean(points, 1, max_gap_seconds=MAX_GAP, now=evaluation_time(points))
        points = series([1, 2])
        with self.assertRaises(ValueError):
            rolling_mean(points, 0, max_gap_seconds=MAX_GAP, now=evaluation_time(points))
        with self.assertRaises(ValueError):
            rolling_mean(points, 1, max_gap_seconds=0, now=evaluation_time(points))

    def test_valuation_uses_actual_unequal_sizes_and_unknown_fees_stay_unknown(self):
        call = calculate_leg_position(8, 10, 2, 0.5, entry_fees=1,
                                      estimated_liquidation_costs=0.5,
                                      quote_timestamp=BASE, now=BASE,
                                      max_quote_age_seconds=5)
        self.assertEqual(call["liquidation_value"], 8)
        self.assertEqual(call["entry_cost"], 10)
        self.assertEqual(call["unrealised_pnl"], -3.5)
        combined = calculate_combined_position(
            call_bid=8, put_bid=4,
            call_entry_average_fill_price=10, put_entry_average_fill_price=5,
            call_current_quantity=2, put_current_quantity=3,
            call_contract_value=0.5, put_contract_value=2,
            call_entry_fees=0.4, put_entry_fees=0.6,
            call_estimated_liquidation_costs=0.2, put_estimated_liquidation_costs=0.3,
            call_quote_timestamp=BASE, put_quote_timestamp=BASE,
            now=BASE, max_quote_age_seconds=5,
        )
        self.assertEqual(combined["call_liquidation_value"], 8)
        self.assertEqual(combined["put_liquidation_value"], 24)
        self.assertEqual(combined["combined_liquidation_value"], 32)
        self.assertEqual(combined["call_entry_cost"], 10)
        self.assertEqual(combined["put_entry_cost"], 30)
        self.assertEqual(combined["combined_entry_cost"], 40)
        self.assertAlmostEqual(combined["combined_unrealised_pnl"], -9.5)
        unknown_fees = calculate_combined_position(
            8, 4, 10, 5, 2, 3, 0.5, 2,
            call_quote_timestamp=BASE, put_quote_timestamp=BASE,
            now=BASE, max_quote_age_seconds=5,
        )
        self.assertIsNone(unknown_fees["combined_unrealised_pnl"])
        self.assertEqual(unknown_fees["combined_unrealised_pnl_before_fees"], -8)

    def test_unavailable_or_stale_position_quotes_do_not_produce_valuation(self):
        common = {"now": BASE, "max_quote_age_seconds": 5}
        self.assertIsNone(calculate_leg_position(None, 10, 1, quote_timestamp=BASE, **common))
        self.assertIsNone(calculate_leg_position(10, None, 1, quote_timestamp=BASE, **common))
        self.assertIsNone(calculate_leg_position(10, 9, 1, quote_timestamp=None, **common))
        self.assertIsNone(calculate_leg_position(10, 9, 1,
                                                 quote_timestamp=BASE - timedelta(seconds=6), **common))
        with self.assertRaises(ValueError):
            calculate_leg_position(10, 9, -1, quote_timestamp=BASE, **common)
        self.assertIsNone(calculate_combined_position(
            10, 5, 9, 4, 1, 1,
            call_quote_timestamp=BASE, put_quote_timestamp=BASE - timedelta(seconds=6),
            **common,
        ))


if __name__ == "__main__":
    unittest.main()
