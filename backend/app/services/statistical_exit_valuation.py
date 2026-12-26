"""Read-only exit valuation using fresh bid-side quotes and actual leg sizes.

This service estimates displayed liquidation value. It neither submits nor
simulates orders and does not make HOLD/EXIT decisions.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Sequence

from app.services.option_quote_store import OptionQuote
from app.services.statistical_engine import bid_ask_spread, calculate_leg_position, quote_is_fresh


@dataclass(frozen=True)
class LegValuationInput:
    symbol: str
    entry_average_fill_price: float | None
    entry_filled_quantity: int | None
    current_quantity: int | None
    contract_multiplier: float | None
    entry_fees_for_remaining_quantity: float | None
    quote: OptionQuote | None
    # Optional bid levels ordered best to worst as (price, contracts).
    bid_depth: Sequence[tuple[float, float]] = field(default_factory=tuple)
    estimated_liquidation_costs: float | None = None


@dataclass(frozen=True)
class PositionValuationInput:
    trade_id: int
    call: LegValuationInput
    put: LegValuationInput
    exchange_position_verified: bool
    position_snapshot_timestamp: datetime | None


def _finite_positive(value: float | None) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(number) and number > 0


def _finite(value) -> bool:
    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _value_leg(leg: LegValuationInput, now: datetime, max_quote_age_seconds: float) -> dict:
    base = {"symbol": leg.symbol, "current_quantity": leg.current_quantity,
            "available_executable_quantity": 0.0, "residual_quantity": leg.current_quantity,
            "gross_liquidation_value": None, "entry_cost": None,
            "estimated_liquidation_costs": leg.estimated_liquidation_costs,
            "net_unrealised_pnl": None, "spread_percent": None,
            "quote_age_seconds": None, "available": False, "reason": None}
    qty = leg.current_quantity
    if not isinstance(leg.symbol, str) or not leg.symbol:
        base["reason"] = "invalid_symbol"; return base
    if (isinstance(qty, bool) or not isinstance(qty, int) or qty < 0 or
            isinstance(leg.entry_filled_quantity, bool) or not isinstance(leg.entry_filled_quantity, int) or
            leg.entry_filled_quantity < 0 or qty > leg.entry_filled_quantity):
        base["reason"] = "invalid_or_inconsistent_quantity"; return base
    if qty == 0:
        base.update({"residual_quantity": 0, "gross_liquidation_value": 0.0,
                     "entry_cost": 0.0, "net_unrealised_pnl": 0.0,
                     "available": True, "reason": "leg_fully_closed"})
        return base
    if not _finite_positive(leg.entry_average_fill_price) or not _finite_positive(leg.contract_multiplier):
        base["reason"] = "missing_or_invalid_entry_or_multiplier"; return base
    if leg.quote is None:
        base["reason"] = "missing_quote"; return base
    quote = leg.quote
    try:
        age = (now.astimezone(timezone.utc) - quote.exchange_timestamp.astimezone(timezone.utc)).total_seconds()
    except (AttributeError, TypeError, ValueError):
        base["reason"] = "invalid_quote_timestamp"; return base
    base["quote_age_seconds"] = age
    if not quote_is_fresh(quote.exchange_timestamp, now, max_quote_age_seconds):
        base["reason"] = "stale_or_future_quote"; return base
    try:
        spread = bid_ask_spread(quote.best_bid, quote.best_ask,
                                quote_timestamp=quote.exchange_timestamp, now=now,
                                max_quote_age_seconds=max_quote_age_seconds)
    except (TypeError, ValueError, OverflowError):
        base["reason"] = "invalid_quote"; return base
    if spread is None:
        base["reason"] = "invalid_quote"; return base
    base["spread_percent"] = spread["spread_percent"]
    if quote.symbol != leg.symbol:
        base["reason"] = "quote_symbol_mismatch"; return base

    levels = list(leg.bid_depth) if leg.bid_depth else [(quote.best_bid, quote.best_bid_size)]
    if not levels:
        base["reason"] = "missing_bid_depth"; return base
    previous_price = math.inf
    for level in levels:
        if not isinstance(level, (tuple, list)) or len(level) != 2:
            base["reason"] = "invalid_bid_depth"; return base
        price, size = level
        if not _finite_positive(price) or not _finite_positive(size) or float(price) > previous_price:
            base["reason"] = "invalid_bid_depth"; return base
        previous_price = float(price)
    if abs(float(levels[0][0]) - quote.best_bid) > 1e-9:
        base["reason"] = "depth_best_bid_mismatch"; return base

    remaining = qty
    proceeds = 0.0
    executable = 0.0
    for price, size in levels:
        take = min(remaining, float(size))
        proceeds += take * float(price) * float(leg.contract_multiplier)
        executable += take
        remaining -= int(take) if float(take).is_integer() else take
        if remaining <= 0:
            break
    foundation_value = calculate_leg_position(
        quote.best_bid, leg.entry_average_fill_price, qty, leg.contract_multiplier,
        entry_fees=leg.entry_fees_for_remaining_quantity,
        estimated_liquidation_costs=leg.estimated_liquidation_costs,
        quote_timestamp=quote.exchange_timestamp, now=now,
        max_quote_age_seconds=max_quote_age_seconds,
    )
    if foundation_value is None:
        base["reason"] = "invalid_quote_or_position"; return base
    entry_cost = foundation_value["entry_cost"]
    base.update({"available_executable_quantity": executable, "residual_quantity": max(0, remaining),
                 "gross_liquidation_value": proceeds, "entry_cost": entry_cost})
    if remaining > 0:
        base["reason"] = "insufficient_bid_depth"; return base
    base["available"] = True
    base["reason"] = None
    if leg.entry_fees_for_remaining_quantity is not None and leg.estimated_liquidation_costs is not None:
        fees = (leg.entry_fees_for_remaining_quantity, leg.estimated_liquidation_costs)
        if (_finite(fees[0]) and _finite(fees[1]) and float(fees[1]) >= 0):
            base["net_unrealised_pnl"] = proceeds - entry_cost - sum(float(x) for x in fees)
        else:
            base["reason"] = "invalid_fee_input"
    return base


def value_position(position: PositionValuationInput, *, now: datetime,
                   max_quote_age_seconds: float) -> dict:
    """Return a data-quality-aware valuation; never substitutes mark/ask for bid."""
    if position.exchange_position_verified is not True:
        reason = "exchange_position_unverified"
        return {"trade_id": position.trade_id, "available": False, "reason": reason,
                "call": None, "put": None, "combined_gross_liquidation_value": None,
                "combined_net_unrealised_pnl": None}
    if position.position_snapshot_timestamp is None or not quote_is_fresh(
            position.position_snapshot_timestamp, now, max_quote_age_seconds):
        reason = "position_snapshot_stale_or_unknown"
        return {"trade_id": position.trade_id, "available": False, "reason": reason,
                "call": None, "put": None, "combined_gross_liquidation_value": None,
                "combined_net_unrealised_pnl": None}
    call = _value_leg(position.call, now, max_quote_age_seconds)
    put = _value_leg(position.put, now, max_quote_age_seconds)
    complete = call["available"] and put["available"]
    gross = (call["gross_liquidation_value"] or 0.0) + (put["gross_liquidation_value"] or 0.0)
    net_known = complete and call["net_unrealised_pnl"] is not None and put["net_unrealised_pnl"] is not None
    reason = None if complete else ";".join(x["reason"] for x in (call, put) if x["reason"])
    return {"trade_id": position.trade_id, "available": complete, "reason": reason,
            "call": call, "put": put, "combined_gross_liquidation_value": gross if complete else None,
            "combined_net_unrealised_pnl": (call["net_unrealised_pnl"] + put["net_unrealised_pnl"]
                                             if net_known else None),
            "net_pnl_available": bool(net_known),
            "valuation_timestamp": now.astimezone(timezone.utc).isoformat()}


# Public name for per-leg valuation, used by the adapter for labelled estimates.
value_leg = _value_leg
