"""Paper-only exit fill simulation. This module has no exchange client."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import math
from typing import Any

from app.services.option_quote_store import OptionQuote
from app.services.statistical_engine import quote_is_fresh


def record_paper_signal(db, trade, *, observation_id: str, signal: dict[str, Any],
                        confirmation: dict[str, Any], decision: dict[str, Any]) -> bool:
    """Persist one distinct signal observation on its existing trade record."""
    try:
        entries = json.loads(trade.paper_signal_log or "[]")
    except (TypeError, ValueError):
        return False
    if not isinstance(entries, list):
        return False
    if any(item.get("observation_id") == observation_id for item in entries if isinstance(item, dict)):
        return False
    if not signal.get("generated"):
        return False
    entries.append({
        "observation_id": observation_id,
        "timestamp": signal.get("evaluated_at"),
        "reason": signal.get("reason"),
        "reasons": signal.get("reasons", []),
        "values": signal.get("values", {}),
        "confirmation": confirmation,
        "decision": decision,
    })
    trade.paper_signal_log = json.dumps(entries, separators=(",", ":"))
    db.add(trade)
    db.commit()
    return True


def record_paper_exit(db, trade, *, observation_id: Any, result: dict[str, Any], reason: str) -> dict[str, Any]:
    """Persist one paper result without changing the real trade lifecycle."""
    if trade.state != "open":
        return {"status": "blocked", "reason": "trade_not_open"}
    if result.get("mode") != "paper":
        return {"status": "blocked", "reason": "paper_result_required"}
    try:
        entries = json.loads(trade.paper_exit_log or "[]")
    except (TypeError, ValueError):
        return {"status": "blocked", "reason": "paper_exit_log_invalid"}
    if not isinstance(entries, list):
        return {"status": "blocked", "reason": "paper_exit_log_invalid"}
    if any(item.get("observation_id") == observation_id for item in entries if isinstance(item, dict)):
        return {"status": "blocked", "reason": "duplicate_exit_trigger"}
    entry = {"observation_id": observation_id, "reason": reason, **result}
    entries.append(entry)
    trade.paper_exit_log = json.dumps(entries, separators=(",", ":"))
    trade.paper_exit_status = result.get("status")
    trade.paper_exit_reason = reason
    filled = [fill for item in entries for fill in item.get("fills", [])
              if isinstance(fill, dict) and isinstance(fill.get("quantity"), int)
              and fill["quantity"] > 0]
    gross_values = [fill.get("gross_realised_pnl") for fill in filled]
    trade.paper_realised_gross_pnl = (
        sum(gross_values) if filled and all(_finite_number(value) for value in gross_values) else None
    )
    net_values = [fill.get("net_realised_pnl") for fill in filled]
    trade.paper_realised_net_pnl = (
        sum(net_values) if filled and all(_finite_number(value) for value in net_values) else None
    )
    db.add(trade)
    db.commit()
    return entry


@dataclass(frozen=True)
class PaperExitLeg:
    symbol: str
    available_quantity: int | None
    quote: OptionQuote | None
    entry_price: float | None = None
    contract_multiplier: float | None = None


@dataclass
class PaperExitService:
    _used_observations: set[tuple[int, Any]] = field(default_factory=set)
    _filled_by_trade: dict[int, dict[str, int]] = field(default_factory=dict)

    def restore_trade(self, trade_id: int, paper_exit_log: str) -> None:
        """Restore idempotency and filled quantities from the trade record."""
        entries = json.loads(paper_exit_log or "[]")
        if not isinstance(entries, list):
            raise ValueError("paper_exit_log must contain a list")
        totals: dict[str, int] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            self._used_observations.add((trade_id, entry.get("observation_id")))
            for fill in entry.get("fills", []):
                if isinstance(fill, dict) and isinstance(fill.get("symbol"), str):
                    quantity = fill.get("quantity", 0)
                    if isinstance(quantity, int) and quantity >= 0:
                        totals[fill["symbol"]] = totals.get(fill["symbol"], 0) + quantity
        self._filled_by_trade[trade_id] = totals

    def execute(
        self,
        *,
        trade_id: int,
        decision: dict[str, Any],
        observation_id: Any,
        legs: tuple[PaperExitLeg, ...],
        now: datetime,
        max_quote_age_seconds: float,
    ) -> dict[str, Any]:
        if decision.get("decision") != "EXIT_CONFIRMED":
            return {"status": "blocked", "reason": "exit_not_confirmed", "fills": []}
        key = (trade_id, observation_id)
        if key in self._used_observations:
            return {"status": "blocked", "reason": "duplicate_exit_trigger", "fills": []}
        if not legs or len({leg.symbol for leg in legs}) != len(legs):
            return {"status": "blocked", "reason": "invalid_exit_legs", "fills": []}
        fills: list[dict[str, Any]] = []
        remaining_quantities: list[int] = []
        already = self._filled_by_trade.setdefault(trade_id, {})
        for leg in legs:
            quote = leg.quote
            if leg.available_quantity is None or leg.available_quantity < 0:
                return {"status": "blocked", "reason": "position_unverified", "fills": []}
            if quote is None or quote.symbol != leg.symbol or not quote_is_fresh(
                quote.exchange_timestamp, now, max_quote_age_seconds
            ):
                return {"status": "blocked", "reason": "quote_invalid_or_stale", "fills": []}
            if (quote.best_bid <= 0 or quote.best_ask < quote.best_bid
                    or quote.best_bid_size < 0):
                return {"status": "blocked", "reason": "invalid_or_crossed_quote", "fills": []}
            remaining = max(0, leg.available_quantity - already.get(leg.symbol, 0))
            fill_quantity = min(remaining, int(quote.best_bid_size))
            gross_pnl = None
            if (fill_quantity and _finite_number(leg.entry_price)
                    and _finite_number(leg.contract_multiplier)
                    and leg.contract_multiplier > 0):
                gross_pnl = ((quote.best_bid - leg.entry_price) * fill_quantity
                             * leg.contract_multiplier)
            remaining_quantities.append(remaining)
            fills.append({
                "symbol": leg.symbol,
                "requested_quantity": remaining,
                "quantity": fill_quantity,
                "price": quote.best_bid if fill_quantity else None,
                "entry_price": leg.entry_price,
                "contract_multiplier": leg.contract_multiplier,
                "gross_realised_pnl": gross_pnl,
                "net_realised_pnl": None,
                "timestamp": now.isoformat(),
                "fees": None,
                "reason": "top_bid_depth_limited" if fill_quantity < remaining else None,
            })
        self._used_observations.add(key)
        for fill in fills:
            already[fill["symbol"]] = already.get(fill["symbol"], 0) + fill["quantity"]
        complete = all(fill["quantity"] >= remaining
                       for fill, remaining in zip(fills, remaining_quantities))
        status = "filled" if complete else "partial" if any(
            fill["quantity"] for fill in fills
        ) else "unfilled"
        return {"status": status, "reason": None if status == "filled" else "bid_depth_or_position_quantity",
                "fills": fills, "mode": "paper", "fees": None}


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
