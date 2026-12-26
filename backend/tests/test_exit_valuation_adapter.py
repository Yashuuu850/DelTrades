import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import get_db, initialize_database
from app.main import app
from app.models import TradeRecord
from app.services import exit_valuation_adapter as adapter
from app.services.option_quote_store import OptionQuoteStore
from app.services.delta_rest import DeltaAPIError

CALL, PUT = "C-BTC-100000-311231", "P-BTC-100000-311231"


class Provider:
    def __init__(self, quantities, age=0):
        self.quantities, self.age = quantities, age

    async def snapshot(self, symbols):
        return adapter.PositionSnapshot(self.quantities,
                                        datetime.now(timezone.utc) - timedelta(seconds=self.age))


def message(symbol, bid=10, ask=11, size=100, age=1):
    stamp = int((time.time() - age) * 1_000_000)
    return {"type": "ob_l1", "sy": symbol, "bp": bid, "bs": size, "ap": ask, "as": size,
            "lts": stamp, "ts": stamp}


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine(f"sqlite:///{Path(self.tmp.name) / 't.db'}",
                                    connect_args={"check_same_thread": False})
        initialize_database(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        self.db = self.Session()
        self.store = OptionQuoteStore()
        self.product = {"contract_value": "0.001", "state": "live", "trading_status": "operational",
                        "taker_commission_rate": "0.0003",
                        "product_specs": {"premium_commission_rate": "0.1"}}
        self.spot_timestamp = time.time()
        for p in (
            patch.object(adapter.settings, "delta_api_key", ""),
            patch.object(adapter.settings, "delta_api_secret", ""),
            patch.object(adapter.market_stream, "quote_store", self.store),
            patch.object(adapter.delta, "product",
                         AsyncMock(side_effect=lambda s: {"result": {**self.product, "symbol": s}})),
            patch.object(adapter.delta, "ticker",
                         AsyncMock(side_effect=lambda s: {"result": {"symbol": s, "spot_price": "100000",
                                                                       "timestamp": self.spot_timestamp}})),
        ):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.tmp.cleanup()

    def trade(self, **changes):
        values = dict(state="open", call_symbol=CALL, put_symbol=PUT, strike=100000,
                      expiry="2031-12-31", quantity=2, call_filled_quantity=2, put_filled_quantity=2,
                      call_entry_average_fill_price=8, put_entry_average_fill_price=9,
                      call_entry_fee_total=0.001, put_entry_fee_total=0.001)
        row = TradeRecord(**{**values, **changes})
        self.db.add(row)
        self.db.commit()
        return row

    def quotes(self, **kw):
        self.store.ingest(message(CALL, **kw))
        self.store.ingest(message(PUT))

    def value(self, row, quantities=None, age=0):
        provider = None if quantities is None else Provider(quantities, age)
        return asyncio.run(adapter.value_trade(self.db, row, provider=provider))

    def test_matched_position_is_usable(self):
        self.quotes()
        r = self.value(self.trade(), {CALL: 2, PUT: 2})
        self.assertTrue(r["usable_for_exit_decisions"])
        self.assertEqual(r["position_reconciliation_status"], "verified")
        self.assertEqual(r["position_timestamp_basis"], "local_response_received")
        self.assertFalse(r["position_upstream_freshness_verified"])
        self.assertTrue(r["fees_complete"])
        self.assertAlmostEqual(r["combined"]["gross_liquidation_value"], 0.04)
        self.assertAlmostEqual(r["combined"]["gross_unrealised_pnl"], 0.006)
        self.assertLess(r["combined"]["net_unrealised_pnl"], 0.006)

    def test_no_provider_gives_only_labelled_estimate(self):
        self.quotes()
        r = self.value(self.trade())
        self.assertEqual(r["reason"], "position_credentials_unavailable")
        self.assertIsNone(r["combined"])
        self.assertFalse(r["platform_record_estimate"]["usable_for_exit_decisions"])

    def test_missing_quantity_is_not_zero_and_old_snapshot_rejected(self):
        self.quotes()
        row = self.trade()
        self.assertEqual(self.value(row, {CALL: 2})["reason"], "position_quantity_unknown")
        self.assertEqual(self.value(row, {CALL: 2, PUT: 2}, age=60)["position_verification"], "stale")

    def test_reconciliation_statuses_are_explicit(self):
        class DuplicateProvider:
            async def snapshot(self, symbols):
                raise adapter.PositionProviderUnavailable("position_response_ambiguous")

        row = self.trade()
        duplicate = asyncio.run(adapter.value_trade(self.db, row, provider=DuplicateProvider()))
        self.assertEqual(duplicate["position_reconciliation_status"], "incomplete")
        unavailable = self.value(row)
        self.assertEqual(unavailable["position_reconciliation_status"], "unavailable")
        missing = self.value(row, {CALL: 2})
        self.assertEqual(missing["position_reconciliation_status"], "incomplete")
        mismatch = self.value(row, {CALL: 1, PUT: 2})
        self.assertEqual(mismatch["position_reconciliation_status"], "mismatch")

    def test_unequal_quantities_are_flagged_and_fees_not_apportioned(self):
        self.quotes()
        r = self.value(self.trade(), {CALL: 1, PUT: 2})
        self.assertEqual((r["status"], r["position_verification"]), ("review_required", "mismatch"))
        self.assertFalse(r["usable_for_exit_decisions"])
        self.assertIsNone(r["combined"]["net_unrealised_pnl"])
        self.assertAlmostEqual(r["call"]["gross_liquidation_value"], 0.01)

    def test_more_than_filled_or_short_is_rejected(self):
        self.quotes()
        row = self.trade()
        for quantity in (3, -1):
            r = self.value(row, {CALL: quantity, PUT: 2})
            self.assertFalse(r["combined"]["available"])

    def test_missing_fees_leave_net_unknown(self):
        self.quotes()
        r = self.value(self.trade(call_entry_fee_total=None), {CALL: 2, PUT: 2})
        self.assertFalse(r["fees_complete"])
        self.assertIsNone(r["combined"]["net_unrealised_pnl"])
        self.assertIsNotNone(r["combined"]["gross_unrealised_pnl"])

    def test_explicit_zero_quantity_is_not_missing_and_stays_non_actionable(self):
        self.quotes()
        r = self.value(self.trade(), {CALL: 0, PUT: 2})
        self.assertEqual(r["call"]["current_quantity"], 0)
        self.assertEqual(r["call"]["reason"], "leg_fully_closed")
        self.assertFalse(r["usable_for_exit_decisions"])
        self.assertEqual(r["position_verification"], "mismatch")

    def test_missing_invalid_future_and_stale_spot_timestamps_withhold_net(self):
        self.quotes()
        row = self.trade()
        for stamp in (None, "bad", time.time() + 30, time.time() - 30):
            with self.subTest(timestamp=stamp):
                self.spot_timestamp = stamp
                result = self.value(row, {CALL: 2, PUT: 2})
                self.assertFalse(result["fees_complete"])
                self.assertIsNone(result["combined"]["net_unrealised_pnl"])

    def test_spot_timestamp_epoch_unit_conversion(self):
        now = datetime.now(timezone.utc)
        for value in (now.timestamp(), now.timestamp() * 1000, now.timestamp() * 1_000_000,
                      str(now.timestamp()), now.isoformat(), now.isoformat().replace("+00:00", "Z")):
            with self.subTest(value=value):
                parsed = adapter._spot_timestamp(value)
                self.assertIsNotNone(parsed)
                self.assertLessEqual(abs((now - parsed).total_seconds()), 0.01)

    def test_partial_liquidation_reports_residual(self):
        self.quotes(size=1)
        r = self.value(self.trade(), {CALL: 2, PUT: 2})
        self.assertEqual(r["call"]["residual_quantity"], 1)
        self.assertAlmostEqual(r["call"]["executable_proceeds"], 0.01)
        self.assertIsNone(r["call"]["gross_liquidation_value"])
        self.assertIsNone(r["combined"]["gross_liquidation_value"])

    def test_missing_multiplier_and_halted_market(self):
        self.quotes()
        row = self.trade()
        del self.product["contract_value"]
        self.assertFalse(self.value(row, {CALL: 2, PUT: 2})["combined"]["available"])
        self.product.update(contract_value="0.001", trading_status="disrupted_cancel_only")
        r = self.value(row, {CALL: 2, PUT: 2})
        self.assertEqual(r["call"]["reason"], "market_not_operational_or_unknown")

    def test_stale_crossed_and_after_restart_quotes_rejected(self):
        row = self.trade()
        self.assertIn("missing_quote", self.value(row, {CALL: 2, PUT: 2})["reason"])
        self.quotes(age=20)
        self.assertFalse(self.value(row, {CALL: 2, PUT: 2})["combined"]["available"])
        self.quotes()
        self.store.ingest(message(CALL, bid=12, ask=11, age=0))
        r = self.value(row, {CALL: 2, PUT: 2})
        self.assertEqual(r["call"]["reason"], "missing_quote:crossed_market")

    def test_duplicate_quote_does_not_refresh_age(self):
        row = self.trade()
        original = message(CALL, age=7)
        self.store.ingest(original)
        self.store.ingest(message(PUT))
        self.assertEqual(self.store.ingest(original)[1], "duplicate_update")
        later = time.monotonic() + 9
        with patch("app.services.option_quote_store.time.monotonic", return_value=later):
            self.assertFalse(self.value(row, {CALL: 2, PUT: 2})["combined"]["available"])

    def test_closed_and_shared_symbol_trades(self):
        self.quotes()
        closed = self.trade(state="closed")
        self.assertEqual(self.value(closed, {CALL: 2, PUT: 2})["reason"], "trade_not_active")
        first, _ = self.trade(), self.trade()
        self.assertEqual(self.value(first, {CALL: 4, PUT: 4})["position_verification"], "incomplete")

    def test_endpoints_are_read_only_and_survive_new_session(self):
        row_id = self.trade().id

        def fresh_db():
            with self.Session() as db:
                yield db

        app.dependency_overrides[get_db] = fresh_db
        self.addCleanup(app.dependency_overrides.clear)
        client = TestClient(app)
        with patch.object(adapter.delta, "positions", AsyncMock()) as positions:
            body = client.get(f"/api/trades/{row_id}/valuation").json()
            self.assertEqual(len(client.get("/api/valuations").json()["valuations"]), 1)
            positions.assert_not_awaited()
        self.assertEqual(body["position_verification"], "unavailable")
        self.assertEqual(body["reason"], "position_credentials_unavailable")
        self.assertEqual(client.get("/api/trades/999/valuation").status_code, 404)


class DeltaPositionProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_documented_positions_fixture_preserves_symbol_and_signed_size(self):
        fixture = {"success": True, "result": [
            {"product_id": 101, "product_symbol": CALL, "symbol": CALL, "size": 2,
             "entry_price": "125.5", "updated_at": "2026-12-25T08:00:00Z"},
            {"product_id": 102, "product_symbol": PUT, "symbol": PUT, "size": -1,
             "entry_price": "119.0", "updated_at": "2026-12-25T08:00:01Z"},
        ]}
        provider = adapter.DeltaPositionProvider()
        with (patch.object(adapter.settings, "delta_api_key", "fixture-key"),
              patch.object(adapter.settings, "delta_api_secret", "fixture-secret"),
              patch.object(adapter.delta, "positions", AsyncMock(return_value=fixture))):
            snapshot = await provider.snapshot((CALL, PUT))
        self.assertEqual(snapshot.quantities, {CALL: 2, PUT: -1})
        self.assertEqual(snapshot.timestamp_basis, "local_response_received")

    async def test_maps_requested_symbols_and_explicit_zero_without_inventing_missing(self):
        provider = adapter.DeltaPositionProvider()
        rows = [{"product_symbol": CALL, "size": 2}, {"symbol": PUT, "size": 0},
                {"product_symbol": "BTCUSD", "size": 10}]
        with (patch.object(adapter.settings, "delta_api_key", "test-key"),
              patch.object(adapter.settings, "delta_api_secret", "test-secret"),
              patch.object(adapter.delta, "positions", AsyncMock(return_value={"result": rows})) as positions):
            snapshot = await provider.snapshot((CALL, PUT, "P-BTC-MISSING"))
        self.assertEqual(snapshot.quantities, {CALL: 2, PUT: 0})
        self.assertNotIn("P-BTC-MISSING", snapshot.quantities)
        positions.assert_awaited_once()

    async def test_partial_position_response_keeps_missing_leg_unknown(self):
        provider = adapter.DeltaPositionProvider()
        with (patch.object(adapter.settings, "delta_api_key", "test-key"),
              patch.object(adapter.settings, "delta_api_secret", "test-secret"),
              patch.object(adapter.delta, "positions", AsyncMock(return_value={
                  "result": [{"product_symbol": CALL, "size": 1}]}))):
            snapshot = await provider.snapshot((CALL, PUT))
        self.assertEqual(snapshot.quantities, {CALL: 1})

    async def test_credentials_and_api_failures_are_explicit_without_leaking_details(self):
        provider = adapter.DeltaPositionProvider()
        with (patch.object(adapter.settings, "delta_api_key", ""),
              patch.object(adapter.settings, "delta_api_secret", ""),
              patch.object(adapter.delta, "positions", AsyncMock()) as positions):
            with self.assertRaisesRegex(adapter.PositionProviderUnavailable,
                                        "position_credentials_unavailable"):
                await provider.snapshot((CALL, PUT))
            positions.assert_not_awaited()
        with (patch.object(adapter.settings, "delta_api_key", "test-key"),
              patch.object(adapter.settings, "delta_api_secret", "test-secret"),
              patch.object(adapter.delta, "positions", AsyncMock(
                  side_effect=DeltaAPIError("sensitive account detail")))):
            with self.assertRaisesRegex(adapter.PositionProviderUnavailable, "position_api_error") as error:
                await provider.snapshot((CALL, PUT))
            self.assertNotIn("sensitive", str(error.exception))

    async def test_malformed_and_duplicate_symbol_rows_are_rejected(self):
        provider = adapter.DeltaPositionProvider()
        cases = (([{"product_symbol": CALL}], "position_response_invalid"),
                 ([{"product_symbol": CALL, "size": 1}, {"product_symbol": CALL, "size": 2}],
                  "position_response_ambiguous"),
                 ([{"product_symbol": CALL, "size": "1.5"}], "position_response_invalid"))
        for rows, reason in cases:
            with self.subTest(reason=reason):
                with (patch.object(adapter.settings, "delta_api_key", "test-key"),
                      patch.object(adapter.settings, "delta_api_secret", "test-secret"),
                      patch.object(adapter.delta, "positions", AsyncMock(return_value={"result": rows}))):
                    with self.assertRaisesRegex(adapter.PositionProviderUnavailable, reason):
                        await provider.snapshot((CALL, PUT))

    async def test_slow_position_response_is_rejected_as_stale(self):
        provider = adapter.DeltaPositionProvider()
        async def delayed_response():
            await asyncio.sleep(0.02)
            return {"result": [{"product_symbol": CALL, "size": 1}]}
        with (patch.object(adapter.settings, "delta_api_key", "test-key"),
              patch.object(adapter.settings, "delta_api_secret", "test-secret"),
              patch.object(adapter.settings, "option_quote_max_age_seconds", 0.01),
              patch.object(adapter.delta, "positions", AsyncMock(side_effect=delayed_response))):
            with self.assertRaisesRegex(adapter.PositionProviderUnavailable, "position_response_stale"):
                await provider.snapshot((CALL, PUT))


if __name__ == "__main__":
    unittest.main()
