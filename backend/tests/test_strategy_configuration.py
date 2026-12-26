import unittest
import json
import asyncio
from unittest.mock import patch

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.main import StrategyUpdate, get_strategy, option_exit_status, update_strategy
from app.models import StrategyConfig, TradeRecord


class StrategyConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    def test_strategy_settings_round_trip(self):
        initial = get_strategy(self.db)
        self.assertEqual(initial["exit_condition"], "target_or_stop")
        self.assertEqual(initial["exit_z_score_threshold"], 2.0)
        update = StrategyUpdate(
            exit_condition="statistical",
            exit_z_score_threshold=2.7,
            exit_volatility_ratio_threshold=1.8,
            exit_momentum_reversal_min_return=0.002,
            exit_confirmation_observations=3,
            exit_strategy_enabled=True,
        )
        saved = update_strategy(update, self.db)
        self.assertEqual(saved["exit_condition"], "statistical")
        self.assertEqual(saved["exit_z_score_threshold"], 2.7)
        self.assertEqual(saved["exit_volatility_ratio_threshold"], 1.8)
        self.assertEqual(saved["exit_momentum_reversal_min_return"], 0.002)
        self.assertEqual(saved["exit_confirmation_observations"], 3)
        self.assertTrue(saved["exit_strategy_enabled"])
        self.assertFalse(saved["enabled"])
        self.db.expire_all()
        restored = get_strategy(self.db)
        self.assertTrue(restored["exit_strategy_enabled"])

    def test_strategy_update_associates_existing_open_trade(self):
        trade = TradeRecord(state="open", call_symbol="C", put_symbol="P",
                            strike=100, expiry="2030-01-01", quantity=1)
        self.db.add(trade)
        self.db.commit()
        config = StrategyUpdate(exit_condition="statistical", exit_strategy_enabled=True,
                                exit_z_score_threshold=3.0, exit_confirmation_observations=4)
        update_strategy(config, self.db)
        self.db.refresh(trade)
        self.assertEqual(trade.exit_strategy, "statistical")
        snapshot = json.loads(trade.exit_strategy_settings)
        self.assertEqual(snapshot["exit_z_score_threshold"], 3.0)
        self.assertEqual(snapshot["exit_confirmation_observations"], 4)

    def test_disabled_status_returns_without_evaluating_quotes(self):
        db = self.db
        db.add(StrategyConfig(id=1, exit_strategy_enabled=False))
        db.commit()
        with patch("app.main.features_for_symbol") as feature_call:
            result = option_exit_status(db)
        feature_call.assert_not_called()
        self.assertFalse(result["enabled"])
        self.assertEqual(result["items"], [])

    def test_invalid_exit_strategy_and_thresholds_are_rejected(self):
        with self.assertRaises(ValidationError):
            StrategyUpdate(exit_condition="unknown")
        with self.assertRaises(ValidationError):
            StrategyUpdate(exit_z_score_threshold=0)
        with self.assertRaises(ValidationError):
            StrategyUpdate(exit_confirmation_observations=0)


if __name__ == "__main__":
    unittest.main()
