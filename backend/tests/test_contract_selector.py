import unittest

from app.services.contract_selector import choose_straddle


class ContractSelectorTests(unittest.TestCase):
    def row(self, kind, symbol, strike, ask, bid):
        return {"contract_type": kind, "symbol": symbol, "strike_price": str(strike),
                "quotes": {"best_ask": str(ask), "best_bid": str(bid)}, "volume": 20,
                "contract_value": "0.001", "trading_status": "operational", "state": "live"}

    def test_requires_matching_strike_and_expiry(self):
        rows = [self.row("call_options", "C-BTC-100000-311226", 100000, 2, 1.9),
                self.row("put_options", "P-BTC-100000-311226", 100000, 1, .9),
                self.row("put_options", "P-BTC-101000-311226", 101000, .5, .4)]
        pair = choose_straddle(rows, 100100, 4)
        self.assertEqual(pair["call"]["symbol"], "C-BTC-100000-311226")
        self.assertEqual(pair["put"]["symbol"], "P-BTC-100000-311226")

    def test_rejects_pair_over_premium_or_wide_spread(self):
        rows = [self.row("call_options", "C-BTC-100000-311226", 100000, 3, 1),
                self.row("put_options", "P-BTC-100000-311226", 100000, 2, 1.9)]
        self.assertIsNone(choose_straddle(rows, 100100, 4, max_spread_percent=25))
        rows[0]["quotes"] = {"best_ask": "3", "best_bid": "2.9"}
        self.assertIsNone(choose_straddle(rows, 100100, 0.004, max_spread_percent=100))


if __name__ == "__main__":
    unittest.main()
