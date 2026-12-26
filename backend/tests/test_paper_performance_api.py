import json
import unittest

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.main import paper_performance
from app.models import TradeRecord


class PaperPerformanceApiTests(unittest.TestCase):
    def test_persisted_paper_signals_fills_and_unknown_fees_are_reported(self):
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        try:
            with Session(engine) as db:
                trade = TradeRecord(
                    state="open", call_symbol="C", put_symbol="P", strike=100,
                    expiry="2030-01-01", quantity=2, paper_exit_status="filled",
                    exit_strategy="statistical",
                    paper_exit_log=json.dumps([{"mode": "paper", "status": "filled", "fills": [
                        {"symbol": "C", "quantity": 1, "price": 10, "entry_price": 8,
                         "gross_realised_pnl": 0.2, "fees": None,
                         "timestamp": "2026-01-01T00:00:00+00:00"},
                    ]}]),
                    paper_signal_log=json.dumps([{"reason": "z_score_threshold",
                                                  "decision": {"decision": "EXIT_CONFIRMED"}}]),
                    paper_realised_gross_pnl=0.2, paper_realised_net_pnl=None,
                )
                db.add(trade)
                db.add(TradeRecord(
                    state="closed", call_symbol="C2", put_symbol="P2", strike=100,
                    expiry="2030-01-01", quantity=1, paper_exit_log="[]",
                    paper_signal_log=json.dumps([{"reason": "stale_quote",
                                                  "decision": {"decision": "BLOCKED"}}]),
                ))
                db.commit()
                result = paper_performance(db)
            self.assertTrue(result["paper_only"])
            self.assertEqual(result["total_exit_signals"], 2)
            self.assertEqual(result["blocked_exit_signals"], 1)
            self.assertEqual(result["total_paper_exits"], 1)
            self.assertEqual(result["paper_fill_count"], 1)
            self.assertEqual(result["paper_filled_quantity"], 1)
            self.assertAlmostEqual(result["gross_realised_pnl"], 0.2)
            self.assertIsNone(result["net_realised_pnl"])
            self.assertEqual(result["net_pnl_unknown_completed_exits"], 1)
            self.assertTrue(result["reliability_summary"]["records_recoverable"])
            self.assertFalse(result["reliability_summary"]["long_duration_reliability_claimed"])
            self.assertIn("connection_status", result["market_data_reliability"])
            self.assertEqual(result["paper_monitor"]["interval_seconds"], 15)
            self.assertIn("running", result["paper_monitor"])
            self.assertIn("last_completed_at", result["paper_monitor"])
            fill = result["recent_paper_exits"][0]["fills"][0]
            self.assertEqual((fill["entry_price"], fill["price"], fill["quantity"]), (8, 10, 1))
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
