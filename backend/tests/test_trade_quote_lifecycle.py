import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import TradeRecord
from app.services.trade_quote_lifecycle import install_trade_quote_lifecycle_hooks
from app.services.market_stream import market_stream


class TradeQuoteLifecycleTests(unittest.TestCase):
    def test_committed_open_and_closed_trade_changes_are_scheduled(self):
        install_trade_quote_lifecycle_hooks()
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        calls = []
        try:
            with patch.object(market_stream, "schedule_trade_candidate",
                              side_effect=lambda *args: calls.append(args)):
                with Session(engine) as session:
                    trade = TradeRecord(state="created", call_symbol="C-BTC-100000-261231",
                                        put_symbol="P-BTC-100000-261231", strike=100000,
                                        expiry="261231", quantity=1)
                    session.add(trade)
                    session.commit()
                    trade.state = "open"
                    session.commit()
                    trade.state = "closed"
                    session.commit()
                self.assertEqual([call[1] for call in calls], ["created", "open", "closed"])
                self.assertTrue(all(call[0] == 1 for call in calls))
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
