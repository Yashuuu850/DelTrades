import unittest
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import TradeRecord
from app.services.option_quote_store import OptionQuote
from app.services.paper_exit_service import (
    PaperExitLeg, PaperExitService, record_paper_exit, record_paper_signal,
)


NOW = datetime.now(timezone.utc)


def quote(symbol, *, bid=10, ask=11, depth=2, age=1):
    stamp = NOW - timedelta(seconds=age)
    return OptionQuote(symbol, bid, depth, ask, depth, stamp, stamp, NOW, 20,
                       update_identity=(symbol, stamp.isoformat()))


class PaperExitServiceTests(unittest.TestCase):
    def setUp(self):
        self.service = PaperExitService()
        self.decision = {"decision": "EXIT_CONFIRMED"}

    def execute(self, observation="one", legs=None):
        return self.service.execute(
            trade_id=7, decision=self.decision, observation_id=observation,
            legs=tuple(legs or (
                PaperExitLeg("C", 2, quote("C", bid=10, depth=2)),
                PaperExitLeg("P", 3, quote("P", bid=9, depth=1)),
            )), now=NOW, max_quote_age_seconds=8,
        )

    def test_uses_bid_depth_records_partial_and_unknown_fees(self):
        result = self.execute()
        self.assertEqual(result["mode"], "paper")
        self.assertEqual(result["status"], "partial")
        self.assertEqual([fill["price"] for fill in result["fills"]], [10, 9])
        self.assertEqual([fill["quantity"] for fill in result["fills"]], [2, 1])
        self.assertIsNone(result["fees"])

    def test_unconfirmed_duplicate_stale_and_unverified_requests_block(self):
        blocked = self.service.execute(trade_id=1, decision={"decision": "HOLD"},
                                       observation_id=1, legs=(), now=NOW,
                                       max_quote_age_seconds=8)
        self.assertEqual(blocked["reason"], "exit_not_confirmed")
        self.assertEqual(self.execute()["status"], "partial")
        self.assertEqual(self.execute()["reason"], "duplicate_exit_trigger")
        stale = self.execute("two", (PaperExitLeg("C", 1, quote("C", age=20)),))
        self.assertEqual(stale["reason"], "quote_invalid_or_stale")
        unknown = self.execute("three", (PaperExitLeg("C", None, quote("C")),))
        self.assertEqual(unknown["reason"], "position_unverified")

    def test_next_distinct_observation_can_fill_remaining_depth(self):
        first = self.execute()
        self.assertEqual(first["status"], "partial")
        second = self.execute("two", (
            PaperExitLeg("C", 2, quote("C", depth=2)),
            PaperExitLeg("P", 3, quote("P", depth=2)),
        ))
        self.assertEqual(second["status"], "filled")
        self.assertEqual([fill["quantity"] for fill in second["fills"]], [0, 2])

    def test_paper_lifecycle_is_persisted_and_duplicate_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = create_engine(f"sqlite:///{Path(directory) / 'paper.db'}")
            Base.metadata.create_all(engine)
            try:
                with Session(engine) as db:
                    trade = TradeRecord(id=7, state="open", call_symbol="C", put_symbol="P",
                                        strike=1, expiry="2030-01-01", quantity=2)
                    db.add(trade)
                    db.commit()
                    signal = {"generated": True, "reason": "z_score_threshold", "reasons": [],
                              "values": {}, "evaluated_at": NOW.isoformat()}
                    record_paper_signal(db, trade, observation_id="signal-one", signal=signal,
                                        confirmation={"count": 1}, decision={"decision": "EXIT_CANDIDATE"})
                    result = self.execute()
                    saved = record_paper_exit(db, trade, observation_id="one", result=result,
                                              reason="confirmed_signal")
                    self.assertEqual(saved["status"], "partial")
                # A new session/service models process restart and reloads only database state.
                with Session(engine) as db:
                    loaded = db.get(TradeRecord, 7)
                    self.assertEqual(loaded.paper_exit_status, "partial")
                    self.assertEqual(json.loads(loaded.paper_exit_log)[0]["fills"][0]["price"], 10)
                    self.assertEqual(json.loads(loaded.paper_signal_log)[0]["reason"], "z_score_threshold")
                    duplicate = record_paper_exit(db, loaded, observation_id="one", result=result,
                                                  reason="confirmed_signal")
                    self.assertEqual(duplicate["reason"], "duplicate_exit_trigger")
                    restarted = PaperExitService()
                    restarted.restore_trade(7, loaded.paper_exit_log)
                    resumed = restarted.execute(
                        trade_id=7, decision=self.decision, observation_id="two",
                        legs=(PaperExitLeg("C", 2, quote("C", depth=2)),
                              PaperExitLeg("P", 3, quote("P", depth=2))),
                        now=NOW, max_quote_age_seconds=8,
                    )
                    self.assertEqual(resumed["fills"][0]["quantity"], 0)
                    self.assertEqual(resumed["fills"][1]["quantity"], 2)
                    loaded.state = "closed"
                    blocked = record_paper_exit(db, loaded, observation_id="two", result=result,
                                                reason="confirmed_signal")
                    self.assertEqual(blocked["reason"], "trade_not_open")
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
