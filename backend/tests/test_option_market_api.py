import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app.main import app, lifespan
from app.models import TradeRecord
from app.services.market_stream import market_stream
from app.services.option_quote_store import OptionQuote


class OptionMarketApiTests(unittest.TestCase):
    def setUp(self):
        self.symbol = "C-BTC-100000-261231"
        market_stream.quote_store.remove(self.symbol)
        self.old_status = market_stream.status
        self.old_candidates = set(market_stream._desired_option_symbols)
        market_stream._desired_option_symbols.clear()
        market_stream.status = "disconnected"

    def tearDown(self):
        market_stream.quote_store.remove(self.symbol)
        market_stream._desired_option_symbols.clear()
        market_stream._desired_option_symbols.update(self.old_candidates)
        market_stream.status = self.old_status

    def test_status_and_empty_quotes(self):
        client = TestClient(app)
        status = client.get("/api/market/options/status").json()
        quotes = client.get("/api/market/options/quotes").json()
        self.assertEqual(status["connection_status"], "disconnected")
        self.assertEqual(status["active_candidate_subscriptions"], [])
        self.assertFalse(status["rest_fallback_enabled"])
        self.assertEqual(quotes, {"quotes": []})

    def test_fresh_quote_exposed_read_only(self):
        now = datetime.now(timezone.utc)
        quote = OptionQuote(self.symbol, 10, 2, 11, 3, now, now, now, 100,
                            update_identity=(1, 10, 2, 11, 3))
        market_stream.quote_store.accept(quote, now_utc=now, now_monotonic=100)
        market_stream._desired_option_symbols.add(self.symbol)
        with patch("app.services.option_quote_store.time.monotonic", return_value=101):
            response = TestClient(app).get("/api/market/options/quotes").json()["quotes"][0]
        self.assertTrue(response["valid"])
        self.assertEqual(response["symbol"], self.symbol)

    def test_invalid_and_stale_quote_status(self):
        market_stream.quote_store.ingest({"type": "ob_l1", "sy": self.symbol, "bp": 0,
                                          "bs": 1, "ap": 1, "as": 1,
                                          "lts": int(datetime.now(timezone.utc).timestamp() * 1_000_000),
                                          "ts": int(datetime.now(timezone.utc).timestamp() * 1_000_000)})
        market_stream._desired_option_symbols.add(self.symbol)
        data = TestClient(app).get("/api/market/options/quotes").json()["quotes"][0]
        self.assertFalse(data["valid"])
        self.assertEqual(data["rejection_reason"], "non_positive_bid")

        now = datetime.now(timezone.utc)
        quote = OptionQuote(self.symbol, 10, 2, 11, 3, now, now, now, 1,
                            update_identity=(2, 10, 2, 11, 3))
        market_stream.quote_store.accept(quote, now_utc=now, now_monotonic=1)
        data = TestClient(app).get("/api/market/options/quotes").json()["quotes"][0]
        self.assertFalse(data["valid"])
        self.assertEqual(data["rejection_reason"], "stale_quote")

    def test_get_endpoints_have_no_subscription_or_network_side_effects(self):
        before = market_stream.status_snapshot()
        with patch("app.services.market_stream.websockets.connect") as connect:
            client = TestClient(app)
            client.get("/api/market/options/status")
            client.get("/api/market/options/quotes")
            connect.assert_not_called()
        after = market_stream.status_snapshot()
        self.assertEqual(after, before)


class OptionMarketLifespanTests(unittest.IsolatedAsyncioTestCase):
    async def test_lifespan_loads_open_rows_as_candidates_and_stops_stream(self):
        row = MagicMock(spec=TradeRecord)
        row.id = 7
        row.state = "open"
        row.call_symbol = "C-BTC-100000-261231"
        row.put_symbol = "P-BTC-100000-261231"
        db = MagicMock()
        db.query.return_value.filter.return_value.all.return_value = [row]
        with (patch("app.main.initialize_database"),
              patch("app.main.SessionLocal", return_value=db),
              patch("app.main.market_stream.apply_trade_candidate", new_callable=AsyncMock) as apply_candidate,
              patch("app.main.market_stream.start", new_callable=AsyncMock) as start,
              patch("app.main.market_stream.stop", new_callable=AsyncMock) as stop,
              patch("app.main.start_paper_exit_monitor") as start_monitor,
              patch("app.main.stop_paper_exit_monitor", new_callable=AsyncMock) as stop_monitor):
            async with lifespan(app):
                apply_candidate.assert_awaited_once_with(row.id, row.state, row.call_symbol, row.put_symbol)
                start.assert_awaited_once()
                start_monitor.assert_called_once()
            stop.assert_awaited_once()
            stop_monitor.assert_awaited_once()
            db.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
