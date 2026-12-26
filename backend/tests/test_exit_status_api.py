import asyncio
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from app import main
from app.models import StrategyConfig, TradeRecord
from app.services.paper_exit_service import PaperExitService, record_paper_signal
from app.services.option_quote_store import OptionQuote


NOW = datetime.now(timezone.utc)
SETTINGS = json.dumps({
    "exit_z_score_threshold": 2.0,
    "exit_volatility_ratio_threshold": 1.5,
    "exit_momentum_reversal_min_return": 0.001,
    "exit_confirmation_observations": 2,
})


def features(observation_id):
    return {"available": True, "latest_observation_id": observation_id,
            "z_scores": {20: 3.0}, "returns": {}, "volatility": {}}


def quote(symbol, depth=1):
    return OptionQuote(symbol, 10, depth, 11, depth, NOW, NOW, NOW, 10,
                       update_identity=(symbol, depth, NOW.isoformat()))


class ExitStatusApiTests(unittest.TestCase):
    def setUp(self):
        self.config = StrategyConfig(id=1, exit_strategy_enabled=True,
                                     exit_confirmation_observations=2)
        self.trade = TradeRecord(id=5, state="open", call_symbol="C", put_symbol="P",
                                 strike=100, expiry="2030-01-01", quantity=2,
                                 exit_strategy="statistical", exit_strategy_settings=SETTINGS,
                                 paper_exit_log="[]", paper_signal_log="[]",
                                 paper_exit_status=None, call_entry_average_fill_price=8,
                                 put_entry_average_fill_price=7, paper_realised_gross_pnl=None,
                                 paper_realised_net_pnl=None)
        self.db = MagicMock()
        self.db.get.return_value = self.config
        self.db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [self.trade]
        self.counter = 0
        main.exit_confirmations = {}
        main.paper_exit_service = PaperExitService()

    def fresh_features(self, _symbol):
        self.counter += 1
        return features(self.counter)

    def valuation(self, *_args):
        return {"position_verification": "verified",
                "call": {"current_quantity": 2, "contract_multiplier": 0.1},
                "put": {"current_quantity": 2, "contract_multiplier": 0.1},
                "combined": {"gross_liquidation_value": 40}}

    def test_monitor_confirms_and_persists_partial_paper_exit(self):
        def history(symbol):
            return (quote(symbol, depth=1),)

        with (patch("app.main.features_for_symbol", side_effect=self.fresh_features),
              patch("app.main.value_trade", new=AsyncMock(side_effect=self.valuation)),
              patch("app.main.market_stream.quote_store.history", side_effect=history)):
            first = asyncio.run(main.run_paper_exit_monitor_once(self.db))
            self.assertEqual(first["items"][0]["decision"]["decision"], "EXIT_CANDIDATE")
            second = asyncio.run(main.run_paper_exit_monitor_once(self.db))
        item = second["items"][0]
        self.assertEqual(item["decision"]["decision"], "EXIT_CONFIRMED")
        self.assertEqual(item["paper_exit_status"], "partial")
        self.assertEqual(item["paper_exit_result"]["fills"][0]["price"], 10)
        self.assertEqual(item["paper_exit_result"]["fills"][0]["quantity"], 1)
        self.assertEqual(item["paper_exit_result"]["fills"][0]["entry_price"], 8)
        self.assertAlmostEqual(item["paper_exit_result"]["fills"][0]["gross_realised_pnl"], 0.2)
        self.assertEqual(item["paper_exit_result"]["fees"], None)
        self.assertIsNone(item["paper_realised_net_pnl"])
        self.assertAlmostEqual(item["paper_realised_gross_pnl"], 0.5)
        self.assertEqual(len(json.loads(self.trade.paper_signal_log)), 2)
        self.assertEqual(self.db.commit.call_count, 3)

    def test_unverified_positions_block_simulation(self):
        with (patch("app.main.features_for_symbol", side_effect=self.fresh_features),
              patch("app.main.value_trade", new=AsyncMock(return_value={
                  "position_verification": "unavailable", "reason": "position_credentials_unavailable"})),
              patch("app.main.market_stream.quote_store.history") as history):
            asyncio.run(main.run_paper_exit_monitor_once(self.db))
            result = asyncio.run(main.run_paper_exit_monitor_once(self.db))
        self.assertEqual(result["items"][0]["decision"]["decision"], "BLOCKED")
        self.assertEqual(result["items"][0]["decision"]["reason"], "position_unverified")
        history.assert_not_called()
        self.assertEqual(self.trade.paper_exit_log, "[]")
        self.assertEqual(len(json.loads(self.trade.paper_signal_log)), 2)

    def test_signal_log_deduplicates_observation_and_keeps_reason(self):
        signal = {"generated": True, "reason": "z_score_threshold", "reasons": ["z_score_threshold"],
                  "values": {"call": {"z_score": 2.5}}, "evaluated_at": NOW.isoformat()}
        confirmation = {"confirmed": False, "count": 1, "required": 2}
        decision = {"decision": "EXIT_CANDIDATE", "reason": "z_score_threshold"}
        self.assertTrue(record_paper_signal(self.db, self.trade, observation_id="quote-1",
                                            signal=signal, confirmation=confirmation, decision=decision))
        self.assertFalse(record_paper_signal(self.db, self.trade, observation_id="quote-1",
                                             signal=signal, confirmation=confirmation, decision=decision))
        entry = json.loads(self.trade.paper_signal_log)[0]
        self.assertEqual(entry["reason"], "z_score_threshold")
        self.assertEqual(entry["decision"]["decision"], "EXIT_CANDIDATE")

    def test_corrupt_persisted_fill_log_blocks_exit_without_failing_monitor(self):
        self.trade.paper_exit_log = "broken-json"
        with (patch("app.main.features_for_symbol", side_effect=self.fresh_features),
              patch("app.main.value_trade", new=AsyncMock(side_effect=self.valuation)),
              patch("app.main.market_stream.quote_store.history") as history):
            asyncio.run(main.run_paper_exit_monitor_once(self.db))
            result = asyncio.run(main.run_paper_exit_monitor_once(self.db))
        item = result["items"][0]
        self.assertEqual(item["decision"]["decision"], "BLOCKED")
        self.assertEqual(item["decision"]["reason"], "paper_exit_log_invalid")
        self.assertEqual(item["paper_exit_result"]["status"], "blocked")
        history.assert_not_called()

    def test_disabled_strategy_stops_quote_and_position_evaluation(self):
        self.config.exit_strategy_enabled = False
        with (patch("app.main.features_for_symbol") as features_mock,
              patch("app.main.value_trade", new=AsyncMock()) as value_mock):
            result = asyncio.run(main.run_paper_exit_monitor_once(self.db))
        features_mock.assert_not_called()
        value_mock.assert_not_awaited()
        self.assertFalse(result["enabled"])
        self.assertEqual(result["items"], [])

    def test_dashboard_status_only_returns_latest_monitor_snapshot(self):
        snapshot = {"trade_id": self.trade.id, "decision": {"decision": "HOLD", "reason": "test"},
                    "paper_exit_status": None}
        main.latest_paper_exit_status = {self.trade.id: snapshot}
        with (patch("app.main.run_paper_exit_monitor_once", new=AsyncMock()) as monitor,
              patch("app.main.features_for_symbol") as features_mock,
              patch("app.main.value_trade", new=AsyncMock()) as value_mock):
            result = main.option_exit_status(self.db)
        monitor.assert_not_awaited()
        features_mock.assert_not_called()
        value_mock.assert_not_awaited()
        self.assertEqual(result["items"][0]["decision"]["reason"], "test")


class PaperMonitorLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.previous_task = main.paper_monitor_task
        main.paper_monitor_task = None

    async def asyncTearDown(self):
        if main.paper_monitor_task is not None:
            await main.stop_paper_exit_monitor()
        main.paper_monitor_task = self.previous_task

    async def test_start_is_idempotent_and_stop_awaits_task(self):
        release = asyncio.Event()

        async def wait_until_cancelled():
            await release.wait()

        with patch("app.main.paper_exit_monitor_loop", side_effect=wait_until_cancelled):
            first = main.start_paper_exit_monitor()
            second = main.start_paper_exit_monitor()
            self.assertIs(first, second)
            await asyncio.sleep(0)
            await main.stop_paper_exit_monitor()
        self.assertTrue(first.cancelled())
        self.assertIsNone(main.paper_monitor_task)

    async def test_iteration_error_is_logged_and_session_is_closed(self):
        db = MagicMock()
        sleep = AsyncMock(side_effect=asyncio.CancelledError)
        with (patch("app.main.SessionLocal", return_value=db),
              patch("app.main.run_paper_exit_monitor_once", new=AsyncMock(side_effect=RuntimeError("test"))) as run_once,
              patch("app.main.log.exception") as log_error,
              patch("app.main.asyncio.sleep", new=sleep)):
            task = asyncio.create_task(main.paper_exit_monitor_loop())
            await asyncio.gather(task, return_exceptions=True)
        run_once.assert_awaited_once_with(db)
        log_error.assert_called_once()
        db.close.assert_called_once()
        sleep.assert_awaited_once_with(15)
        self.assertFalse(main.paper_monitor_status["running"])
        self.assertEqual(main.paper_monitor_status["last_error"], "RuntimeError")
        self.assertIsNotNone(main.paper_monitor_status["last_started_at"])


if __name__ == "__main__":
    unittest.main()
