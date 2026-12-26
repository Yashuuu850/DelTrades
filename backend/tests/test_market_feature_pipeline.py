import unittest
from datetime import datetime, timedelta, timezone

from app.services.market_feature_pipeline import MarketFeaturePipeline
from app.services.option_quote_store import OptionQuote, OptionQuoteStore


class MarketFeatureTests(unittest.TestCase):
    SYMBOL = "C-BTC-X"

    def setup_store(self, count=65, gap=False):
        store = OptionQuoteStore(history_capacity=120, max_age_seconds=8,
                                 max_observation_gap_seconds=15)
        now = datetime.now(timezone.utc)
        start = now - timedelta(seconds=count)
        for i in range(count):
            stamp = start + timedelta(seconds=i)
            received = float(i + 1 + (20 if gap and i == count - 1 else 0))
            q = OptionQuote(self.SYMBOL, 10 + i / 10, 4, 11 + i / 10, 2,
                            stamp, stamp, stamp, received,
                            update_identity=(i,))
            store.accept(q, now_utc=stamp, now_monotonic=received)
        return store, now

    def test_windows_spread_imbalance_and_timestamp_features(self):
        store, now = self.setup_store()
        history = store.history(self.SYMBOL)
        test_now_monotonic = history[-1].received_monotonic
        feature_pipeline = MarketFeaturePipeline(store)
        features = feature_pipeline.features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=test_now_monotonic,
        )
        self.assertTrue(features["available"])
        self.assertAlmostEqual(features["spread"]["spread_percent"], 100 / 16.9)
        self.assertAlmostEqual(features["imbalance"], 1 / 3)
        self.assertEqual(features["midpoint"], 16.9)
        self.assertIsNotNone(features["returns"][60])
        self.assertIsNotNone(features["volatility"][60])
        self.assertIsNotNone(features["z_scores"][20])
        self.assertEqual(features["observation_gap_seconds"], 1)

    def test_warmup_zero_variance_stale_and_reconnect_are_unavailable(self):
        store, now = self.setup_store(10)
        history = store.history(self.SYMBOL)
        test_now_monotonic = history[-1].received_monotonic
        feature_pipeline = MarketFeaturePipeline(store)
        features = feature_pipeline.features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=test_now_monotonic,
        )
        self.assertIsNone(features["returns"][20])
        self.assertIsNone(features["volatility"][20])
        self.assertIsNone(features["z_scores"][20])
        store.invalidate({self.SYMBOL})
        features = feature_pipeline.features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=65.0,
        )
        self.assertFalse(features["available"])

    def test_gap_reset_does_not_bridge_history_and_bad_quotes_are_rejected(self):
        store, now = self.setup_store(65, gap=True)
        self.assertEqual(len(store.history(self.SYMBOL)), 1)
        history = store.history(self.SYMBOL)
        test_now_monotonic = history[-1].received_monotonic
        feature_pipeline = MarketFeaturePipeline(store)
        features = feature_pipeline.features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=test_now_monotonic,
        )
        self.assertIsNone(features["returns"][5])
        q = OptionQuote("BAD", 12, 1, 11, 1, now, now, now, 1)
        self.assertEqual(store.accept(q, now_utc=now, now_monotonic=1)[1], "crossed_market")

    def test_disconnect_invalidates_history_and_fresh_reconnect_restores_features(self):
        store, now = self.setup_store(1)
        feature_pipeline = MarketFeaturePipeline(store)
        self.assertTrue(feature_pipeline.features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=1.0)["available"])
        store.invalidate({self.SYMBOL})
        self.assertFalse(feature_pipeline.features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=2.0)["available"])
        stamp = now
        fresh = OptionQuote(self.SYMBOL, 11, 3, 12, 3, stamp, stamp, stamp, 3.0,
                            update_identity=("reconnected",))
        self.assertTrue(store.accept(fresh, now_utc=now, now_monotonic=3.0)[0])
        restored = feature_pipeline.features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=3.0)
        self.assertTrue(restored["available"])
        self.assertEqual(restored["midpoint"], 11.5)

    def test_future_quote_within_clock_skew_is_unavailable_to_feature_pipeline(self):
        now = datetime.now(timezone.utc)
        store = OptionQuoteStore(history_capacity=120, max_age_seconds=8,
                                 max_observation_gap_seconds=15,
                                 clock_skew_tolerance_seconds=2)
        future = OptionQuote(self.SYMBOL, 10, 2, 11, 2, now + timedelta(seconds=1),
                             now + timedelta(seconds=1), now, 10.0,
                             update_identity=("future",))
        self.assertTrue(store.accept(future, now_utc=now, now_monotonic=10.0)[0])
        features = MarketFeaturePipeline(store).features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=10.0)
        self.assertFalse(features["available"])
        self.assertEqual(features["reason"], "future_exchange_timestamp")

    def test_disconnect_invalidates_history_and_fresh_reconnect_restores_features(self):
        store, now = self.setup_store(1)
        feature_pipeline = MarketFeaturePipeline(store)
        self.assertTrue(feature_pipeline.features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=1.0)["available"])
        store.invalidate({self.SYMBOL})
        self.assertFalse(feature_pipeline.features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=2.0)["available"])
        stamp = now
        fresh = OptionQuote(self.SYMBOL, 11, 3, 12, 3, stamp, stamp, stamp, 3.0,
                            update_identity=("reconnected",))
        self.assertTrue(store.accept(fresh, now_utc=now, now_monotonic=3.0)[0])
        restored = feature_pipeline.features_for_symbol(
            self.SYMBOL, now=now, now_monotonic=3.0)
        self.assertTrue(restored["available"])
        self.assertEqual(restored["midpoint"], 11.5)


if __name__ == "__main__":
    unittest.main()
