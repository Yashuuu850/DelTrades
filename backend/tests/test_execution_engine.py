import unittest

from app.models import TradeRecord
from app.services.execution_engine import _record_leg_entry, estimate_cost, max_affordable_quantity


class ExecutionSizingTests(unittest.TestCase):
    def test_estimates_premium_with_live_multiplier_and_fee_cap(self):
        product = {
            "contract_value": "0.001",
            "taker_commission_rate": "0.0001",
            "product_specs": {"premium_commission_rate": "0.035"},
        }
        cost = estimate_cost("300", product, "50000", 1)
        self.assertAlmostEqual(float(cost["premium_usd"]), 0.3)
        self.assertAlmostEqual(float(cost["fee_usd"]), 0.0059)
        self.assertAlmostEqual(float(cost["total_usd"]), 0.3059)

    def test_quantity_stays_under_usd_budget_and_contract_cap(self):
        self.assertEqual(max_affordable_quantity(3, 0.75, 10), 4)
        self.assertEqual(max_affordable_quantity(3, 0.75, 2), 2)
        self.assertEqual(max_affordable_quantity(0.5, 0.75, 10), 0)

    def test_per_leg_metadata_uses_exchange_fill_fields_without_fallbacks(self):
        trade = TradeRecord(call_symbol="C", put_symbol="P", strike=1,
                            expiry="2030-01-01", quantity=3)
        _record_leg_entry(trade, "call", {
            "size": 5, "unfilled_size": 2,
            "average_fill_price": "12.5",
            "paid_commission": "0.15",
            # This blocked commission must not replace actual paid commission.
            "commission": "9.9",
            # Order timestamps do not prove the individual fill timestamp.
            "created_at": "1725865012000000", "updated_at": "1725865012000000",
        })
        self.assertEqual(trade.call_filled_quantity, 3)
        self.assertEqual(trade.call_entry_average_fill_price, 12.5)
        self.assertEqual(trade.call_entry_commission, 0.15)
        self.assertIsNone(trade.call_entry_fee_total)
        self.assertIsNone(trade.call_entry_filled_at)

    def test_missing_malformed_fill_details_remain_unknown(self):
        trade = TradeRecord(call_symbol="C", put_symbol="P", strike=1,
                            expiry="2030-01-01", quantity=3)
        _record_leg_entry(trade, "put", {
            "size": 4, "unfilled_size": 1,
            "average_fill_price": "not-a-price",
            "commission": "0.2",
        })
        self.assertEqual(trade.put_filled_quantity, 3)
        self.assertIsNone(trade.put_entry_average_fill_price)
        self.assertIsNone(trade.put_entry_commission)
        self.assertIsNone(trade.put_entry_filled_at)
        self.assertIsNone(trade.put_entry_fee_total)


if __name__ == "__main__":
    unittest.main()
