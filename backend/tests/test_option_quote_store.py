import json
import math
import unittest
from datetime import datetime, timedelta, timezone

from app.services.option_quote_store import OptionQuote, OptionQuoteStore, QuoteParseError, parse_ob_l1_message


NOW = datetime.now(timezone.utc).replace(microsecond=0)


def quote(symbol="C-BTC-100000-261231", stamp=NOW, bid=10, ask=11, bs=2, a_s=3, received=10.0):
    return OptionQuote(symbol, bid, bs, ask, a_s, stamp, stamp, NOW, received,
                       update_identity=(int(stamp.timestamp() * 1_000_000), bid, bs, ask, a_s))


def message(**changes):
    stamp = int(datetime.now(timezone.utc).timestamp() * 1_000_000)
    data = {"type": "ob_l1", "sy": "C-BTC-100000-261231", "bp": "10.5", "bs": "2",
            "ap": "11", "as": "3", "lts": stamp, "ts": stamp}
    data.update(changes)
    return data


class OptionQuoteStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = OptionQuoteStore(history_capacity=64, max_age_seconds=8,
                                      max_observation_gap_seconds=15, clock_skew_tolerance_seconds=2)

    def test_valid_quote_and_utc_fields(self):
        self.assertEqual(self.store.ingest(message()), (True, None))
        status = self.store.status("C-BTC-100000-261231")
        self.assertTrue(status["valid"])
        self.assertEqual(status["quote"]["source_channel"], "ob_l1")
        self.assertIn("+00:00", status["quote"]["exchange_timestamp"])

    def test_rejects_missing_zero_negative_crossed_nonfinite_prices(self):
        cases = [({"bp": None}, "invalid_bid_type"), ({"bp": 0}, "non_positive_bid"),
                 ({"bp": -1}, "non_positive_bid"), ({"ap": 0}, "non_positive_ask"),
                 ({"bp": 12, "ap": 11}, "crossed_market"), ({"bp": math.nan}, "non_finite_bid"),
                 ({"ap": math.inf}, "non_finite_ask")]
        for values, expected in cases:
            with self.subTest(values=values):
                store = OptionQuoteStore()
                accepted, reason = store.ingest(message(**values))
                self.assertFalse(accepted)
                self.assertEqual(reason, expected)
                self.assertEqual(store.history("C-BTC-100000-261231"), ())

    def test_missing_ask_and_sizes_rejected(self):
        for key in ("ap", "bs", "as"):
            with self.subTest(key=key):
                accepted, reason = self.store.ingest(message(**{key: None}))
                self.assertFalse(accepted)
                self.assertTrue(reason.startswith("invalid_"))

    def test_timestamp_validation_and_microsecond_conversion(self):
        payload = message()
        parsed = parse_ob_l1_message(payload)
        stamp = payload["ts"]
        self.assertEqual(parsed.exchange_timestamp, datetime.fromtimestamp(payload["lts"] / 1_000_000, timezone.utc))
        self.assertEqual(parsed.publish_timestamp, datetime.fromtimestamp(stamp / 1_000_000, timezone.utc))
        for stamp in (None, "123", 0, -1, True):
            with self.subTest(stamp=stamp), self.assertRaises(QuoteParseError):
                parse_ob_l1_message(message(lts=stamp))
            with self.subTest(publish_stamp=stamp), self.assertRaises(QuoteParseError):
                parse_ob_l1_message(message(ts=stamp))
        future = int((datetime.now(timezone.utc) + timedelta(seconds=10)).timestamp() * 1_000_000)
        with self.assertRaisesRegex(QuoteParseError, "future_exchange_timestamp"):
            parse_ob_l1_message(message(lts=future, ts=future))

    def test_stale_duplicate_and_out_of_order_rejected(self):
        old = quote(stamp=NOW - timedelta(seconds=10), received=1)
        self.assertEqual(self.store.accept(old, now_utc=NOW, now_monotonic=1), (False, "stale_quote"))
        first = quote(stamp=NOW, received=10)
        self.assertEqual(self.store.accept(first, now_utc=NOW, now_monotonic=10), (True, None))
        self.assertEqual(self.store.accept(first, now_utc=NOW, now_monotonic=11), (False, "duplicate_update"))
        older = quote(stamp=NOW - timedelta(seconds=1), bid=9, received=12)
        self.assertEqual(self.store.accept(older, now_utc=NOW, now_monotonic=12), (False, "out_of_order_update"))

    def test_republished_unchanged_book_is_duplicate_even_with_new_publish_time(self):
        first = message()
        self.assertTrue(self.store.ingest(first)[0])
        repeated = dict(first, ts=first["ts"] + 1_000_000)
        self.assertEqual(self.store.ingest(repeated), (False, "duplicate_update"))
        self.assertEqual(len(self.store.history(first["sy"])), 1)

    def test_long_observation_gap_resets_history(self):
        self.assertTrue(self.store.accept(quote(stamp=NOW, received=10), now_utc=NOW, now_monotonic=10)[0])
        later = quote(stamp=NOW + timedelta(seconds=1), bid=10.1, received=30)
        self.assertEqual(self.store.accept(later, now_utc=NOW, now_monotonic=30), (True, "observation_gap_reset"))
        self.assertEqual(len(self.store.history(later.symbol)), 1)

    def test_history_is_bounded_and_symbols_independent(self):
        symbol = "C-BTC-100000-261231"
        for i in range(70):
            stamp = NOW + timedelta(milliseconds=i + 1)
            item = quote(stamp=stamp, bid=10 + i / 100, received=10 + i / 10)
            self.assertTrue(self.store.accept(item, now_utc=NOW, now_monotonic=item.received_monotonic)[0])
        other = quote(symbol="P-BTC-100000-261231", stamp=NOW, received=20)
        self.assertTrue(self.store.accept(other, now_utc=NOW, now_monotonic=20)[0])
        self.assertEqual(len(self.store.history(symbol)), 64)
        self.assertEqual(len(self.store.history(other.symbol)), 1)

    def test_reconnect_invalidates_quote_and_history_until_fresh_quote(self):
        item = quote(stamp=NOW, received=10)
        self.store.accept(item, now_utc=NOW, now_monotonic=10)
        self.store.invalidate()
        self.assertFalse(self.store.status(item.symbol, now_monotonic=11)["valid"])
        self.assertEqual(self.store.history(item.symbol), ())
        new = quote(stamp=NOW + timedelta(seconds=1), bid=10.2, received=12)
        self.assertTrue(self.store.accept(new, now_utc=NOW, now_monotonic=12)[0])
        self.assertTrue(self.store.status(item.symbol, now_monotonic=12)["valid"])

    def test_local_staleness_uses_monotonic_receive_time(self):
        item = quote(stamp=NOW, received=10)
        self.store.accept(item, now_utc=NOW, now_monotonic=10)
        self.assertTrue(self.store.status(item.symbol, now_monotonic=17)["fresh"])
        stale = self.store.status(item.symbol, now_monotonic=19)
        self.assertFalse(stale["valid"])
        self.assertEqual(stale["rejection_reason"], "stale_quote")

    def test_future_quote_within_ingest_skew_is_not_fresh_for_use(self):
        store = OptionQuoteStore(history_capacity=120, max_age_seconds=8,
                                 max_observation_gap_seconds=15,
                                 clock_skew_tolerance_seconds=2)
        future = quote(stamp=NOW + timedelta(seconds=1), received=10)
        accepted, _ = store.accept(future, now_utc=NOW, now_monotonic=10)
        self.assertTrue(accepted)
        status = store.status(future.symbol, now_utc=NOW, now_monotonic=10)
        self.assertFalse(status["valid"])
        self.assertEqual(status["rejection_reason"], "future_exchange_timestamp")

    def test_malformed_json_invalid_types_and_channel(self):
        with self.assertRaisesRegex(QuoteParseError, "malformed_json"):
            parse_ob_l1_message("{")
        with self.assertRaisesRegex(QuoteParseError, "unexpected_channel"):
            parse_ob_l1_message({**message(), "type": "ticker"})
        for value in ([], {}, True):
            with self.subTest(value=value), self.assertRaises(QuoteParseError):
                parse_ob_l1_message(message(bp=value))
        self.assertEqual(self.store.ingest("not json"), (False, "malformed_json"))

    def test_unusable_rejection_is_exposed_without_counting_observation(self):
        self.store.ingest(message(bp=0))
        status = self.store.status("C-BTC-100000-261231")
        self.assertFalse(status["valid"])
        self.assertEqual(status["rejection_reason"], "non_positive_bid")
        self.assertEqual(status["history_size"], 0)


if __name__ == "__main__":
    unittest.main()
