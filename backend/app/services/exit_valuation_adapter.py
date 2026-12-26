"""Read-only adapter: trade records, public quotes and current position snapshot."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Protocol

from sqlalchemy import or_

from app.config import settings
from app.models import TradeRecord
from app.services.delta_rest import DeltaAPIError, delta
from app.services.execution_engine import estimate_cost
from app.services.market_stream import market_stream
from app.services.statistical_engine import quote_is_fresh
from app.services.statistical_exit_valuation import (LegValuationInput, PositionValuationInput,
                                                     value_leg, value_position)

# Records in these states may still carry exposure.
ACTIVE_STATES = ("submitting", "open", "closing", "urgent_recovery_required", "urgent_close_required")
# Store notes that do not mean the latest accepted book is suspect.
BENIGN_QUOTE_NOTES = (None, "observation_gap_reset", "duplicate_update", "out_of_order_update")


@dataclass(frozen=True)
class PositionSnapshot:
    """Signed exchange quantities by symbol. An absent symbol means unknown, not zero."""
    quantities: Mapping[str, int]
    captured_at: datetime
    timestamp_basis: str = "local_response_received"


class PositionProvider(Protocol):
    async def snapshot(self, symbols: tuple[str, ...]) -> PositionSnapshot | None: ...


class PositionProviderUnavailable(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class UnavailablePositionProvider:
    async def snapshot(self, symbols):
        return None


def _parse_position_size(value) -> int:
    if isinstance(value, bool):
        raise PositionProviderUnavailable("position_response_invalid")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            text = value.strip()
            parsed_float = float(text)
            if text and math.isfinite(parsed_float) and parsed_float.is_integer():
                parsed = int(parsed_float)
                return parsed
        except ValueError:
            pass
    raise PositionProviderUnavailable("position_response_invalid")


class DeltaPositionProvider:
    """Read-only current BTC positions; absent requested symbols remain unknown."""
    async def snapshot(self, symbols: tuple[str, ...]) -> PositionSnapshot:
        if not settings.delta_api_key or not settings.delta_api_secret:
            raise PositionProviderUnavailable("position_credentials_unavailable")
        requested_at = time.monotonic()
        try:
            response = await delta.positions()
        except DeltaAPIError as exc:
            reason = ("position_credentials_unavailable" if "credentials are not configured" in str(exc)
                      else "position_api_error")
            raise PositionProviderUnavailable(reason) from None
        except Exception:
            raise PositionProviderUnavailable("position_api_error") from None
        if time.monotonic() - requested_at > settings.option_quote_max_age_seconds:
            raise PositionProviderUnavailable("position_response_stale")
        rows = response.get("result") if isinstance(response, dict) else None
        if not isinstance(rows, list):
            raise PositionProviderUnavailable("position_response_invalid")
        requested = set(symbols)
        quantities: dict[str, int] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise PositionProviderUnavailable("position_response_invalid")
            symbol = row.get("product_symbol") or row.get("symbol")
            if symbol not in requested:
                continue
            if symbol in quantities:
                raise PositionProviderUnavailable("position_response_ambiguous")
            if "size" not in row:
                raise PositionProviderUnavailable("position_response_invalid")
            quantities[symbol] = _parse_position_size(row["size"])
        # Timestamp is local response receipt; missing rows remain unknown.
        return PositionSnapshot(quantities=quantities, captured_at=datetime.now(timezone.utc))


position_provider: PositionProvider = DeltaPositionProvider()


def _positive(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _non_negative(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _spot_timestamp(value) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except ValueError:
            try:
                value = float(value.strip())
            except (TypeError, ValueError, OverflowError):
                return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        stamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(stamp):
        return None
    # REST timestamp examples vary in unit. Accept only epoch magnitudes that
    # unambiguously indicate seconds, milliseconds, or microseconds.
    if 1_000_000_000 <= stamp < 100_000_000_000:
        pass
    elif 1_000_000_000_000 <= stamp < 100_000_000_000_000:
        stamp /= 1_000
    elif 1_000_000_000_000_000 <= stamp < 100_000_000_000_000_000:
        stamp /= 1_000_000
    else:
        return None
    try:
        return datetime.fromtimestamp(stamp, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _fresh_spot(result: dict, now: datetime, max_age: float) -> float | None:
    timestamp = _spot_timestamp(result.get("timestamp"))
    spot = _positive(result.get("spot_price"))
    return spot if timestamp is not None and spot is not None and quote_is_fresh(timestamp, now, max_age) else None


async def _public_result(call, symbol: str) -> dict:
    try:
        result = (await call(symbol)).get("result")
    except (DeltaAPIError, AttributeError):
        return {}
    if not isinstance(result, dict) or result.get("symbol") != symbol:
        return {}
    return result


def _quote(symbol: str):
    status = market_stream.quote_store.status(symbol)
    history = market_stream.quote_store.history(symbol)
    note = status.get("rejection_reason")
    if not status["valid"] or not history or note not in BENIGN_QUOTE_NOTES:
        return None, note or "no_quote"
    return history[-1], None


def _exit_fee(quote, product: dict, spot, quantity) -> float | None:
    """Estimate from live product rates, using the same formula as entry sizing."""
    if quote is None or not isinstance(quantity, int) or quantity <= 0 or _positive(spot) is None:
        return None
    try:
        fee = float(estimate_cost(quote.best_bid, product, spot, quantity)["fee_usd"])
    except (ValueError, ArithmeticError):
        return None
    return _non_negative(fee)


def _leg_input(trade, side: str, quantity, product: dict, spot):
    symbol = getattr(trade, f"{side}_symbol")
    filled = getattr(trade, f"{side}_filled_quantity")
    quote, quote_reason = _quote(symbol)
    # A fee total belongs to the whole fill; it is not apportioned to a different size.
    entry_fee = (_non_negative(getattr(trade, f"{side}_entry_fee_total"))
                 if quantity == filled else None)
    leg = LegValuationInput(
        symbol, _positive(getattr(trade, f"{side}_entry_average_fill_price")), filled, quantity,
        _positive(product.get("contract_value")), entry_fee, quote,
        estimated_liquidation_costs=_exit_fee(quote, product, spot, quantity))
    return leg, quote_reason


def _describe(result: dict, leg: LegValuationInput, quote_reason, product: dict, trade, side) -> dict:
    """Add market status, fee detail and P&L; never present partial proceeds as full value."""
    out = dict(result)
    market_ok = product.get("state") == "live" and product.get("trading_status") == "operational"
    if quote_reason and out["reason"] == "missing_quote":
        out["reason"] = f"missing_quote:{quote_reason}"
    partial = out["reason"] == "insufficient_bid_depth"
    out["executable_proceeds"] = out["gross_liquidation_value"]
    if partial:
        out["gross_liquidation_value"] = None
    if not market_ok and out["reason"] != "leg_fully_closed":
        out.update(available=False, reason="market_not_operational_or_unknown",
                   gross_liquidation_value=None, executable_proceeds=None,
                   net_unrealised_pnl=None, available_executable_quantity=0.0,
                   residual_quantity=leg.current_quantity)
    out["gross_unrealised_pnl"] = (out["gross_liquidation_value"] - out["entry_cost"]
                                   if out["available"] else None)
    quote = leg.quote
    out["quote"] = None if quote is None else {
        "best_bid": quote.best_bid, "best_bid_size": quote.best_bid_size,
        "best_ask": quote.best_ask, "best_ask_size": quote.best_ask_size,
        "exchange_timestamp": quote.exchange_timestamp.isoformat()}
    out["contract_multiplier"] = leg.contract_multiplier
    out["entry_average_fill_price"] = leg.entry_average_fill_price
    out["fees"] = {
        "entry_fee_total": leg.entry_fees_for_remaining_quantity,
        "entry_commission_reported": getattr(trade, f"{side}_entry_commission"),
        "estimated_liquidation_fee": leg.estimated_liquidation_costs,
        "complete": (leg.entry_fees_for_remaining_quantity is not None
                     and leg.estimated_liquidation_costs is not None)}
    return out


def _combine(call: dict, put: dict) -> dict:
    available = call["available"] and put["available"]
    net = available and call["net_unrealised_pnl"] is not None and put["net_unrealised_pnl"] is not None

    def total(key):
        return call[key] + put[key]

    return {"available": available,
            "gross_liquidation_value": total("gross_liquidation_value") if available else None,
            "entry_cost": total("entry_cost") if available else None,
            "gross_unrealised_pnl": total("gross_unrealised_pnl") if available else None,
            "net_unrealised_pnl": total("net_unrealised_pnl") if net else None,
            "reason": None if available else ";".join(
                x["reason"] for x in (call, put) if x["reason"])}


def _platform_estimate(trade, products, spots, now, max_age) -> dict | None:
    """What the platform record implies. Never evidence of exchange exposure."""
    quantity = trade.quantity
    if trade.state != "open" or not isinstance(quantity, int) or quantity <= 0:
        return None
    legs = {}
    for side in ("call", "put"):
        leg, quote_reason = _leg_input(trade, side, quantity, products[side], spots[side])
        legs[side] = _describe(value_leg(leg, now, max_age), leg, quote_reason,
                               products[side], trade, side)
        legs[side]["record_quantity"] = legs[side].pop("current_quantity")
    return {"basis": "platform_record_unverified", "usable_for_exit_decisions": False,
            **legs, "combined": _combine(legs["call"], legs["put"])}


async def value_trade(db, trade: TradeRecord, *, provider: PositionProvider | None = None) -> dict:
    base = {"trade_id": trade.id, "trade_state": trade.state,
            "call_symbol": trade.call_symbol, "put_symbol": trade.put_symbol,
            "record_quantity": trade.quantity, "status": "unavailable", "reason": None,
            "position_verification": "unavailable", "position_reconciliation_status": "unavailable",
            "position_timestamp_basis": None, "position_upstream_freshness_verified": False,
            "usable_for_exit_decisions": False,
            "fees_complete": False, "call": None, "put": None, "combined": None,
            "platform_record_estimate": None}
    if trade.state not in ACTIVE_STATES:
        base["reason"] = "trade_not_active"
        return base

    symbols = (trade.call_symbol, trade.put_symbol)
    data = await asyncio.gather(*(_public_result(delta.product, s) for s in symbols),
                                *(_public_result(delta.ticker, s) for s in symbols))
    products = {"call": data[0], "put": data[1]}
    spot_tickers = {"call": data[2], "put": data[3]}
    try:
        snapshot = await (provider or position_provider).snapshot(symbols)
        provider_error = None
    except PositionProviderUnavailable as exc:
        snapshot, provider_error = None, exc.reason
    except Exception:  # never surface provider errors, which may contain secrets
        snapshot, provider_error = None, "position_provider_error"
    # Evaluate quotes only after all awaits, so ages are current.
    now = datetime.now(timezone.utc)
    max_age = settings.option_quote_max_age_seconds
    spots = {side: _fresh_spot(result, now, max_age) for side, result in spot_tickers.items()}
    base["valuation_timestamp"] = now.isoformat()
    base["platform_record_estimate"] = _platform_estimate(trade, products, spots, now, max_age)

    def stop(verification: str, reason: str) -> dict:
        base.update(position_verification=verification, position_reconciliation_status=verification,
                    reason=reason)
        return base

    if snapshot is None:
        if provider_error == "position_response_stale":
            status = "stale"
        elif provider_error == "position_response_ambiguous":
            status = "incomplete"
        else:
            status = "unavailable"
        return stop(status, provider_error or "exchange_position_unavailable")
    base["position_timestamp_basis"] = snapshot.timestamp_basis
    others = db.query(TradeRecord).filter(
        TradeRecord.id != trade.id, TradeRecord.state.in_(ACTIVE_STATES),
        or_(TradeRecord.call_symbol.in_(symbols), TradeRecord.put_symbol.in_(symbols))).count()
    if others:
        return stop("incomplete", "symbol_shared_with_another_active_trade")
    current = [snapshot.quantities.get(s) for s in symbols]
    if any(isinstance(q, bool) or not isinstance(q, int) for q in current):
        return stop("incomplete", "position_quantity_unknown")

    inputs = {side: _leg_input(trade, side, qty, products[side], spots[side])
              for side, qty in zip(("call", "put"), current)}
    result = value_position(
        PositionValuationInput(trade.id, inputs["call"][0], inputs["put"][0], True,
                               snapshot.captured_at), now=now, max_quote_age_seconds=max_age)
    if result["call"] is None:
        return stop("stale", result["reason"])

    legs = {side: _describe(result[side], inputs[side][0], inputs[side][1], products[side],
                            trade, side) for side in ("call", "put")}
    combined = _combine(legs["call"], legs["put"])
    matched = trade.state == "open" and current == [trade.quantity, trade.quantity]
    fees_complete = all(x["fees"]["complete"] for x in legs.values())
    base.update(
        position_verification="verified" if matched else "mismatch",
        position_reconciliation_status="verified" if matched else "mismatch",
        call=legs["call"], put=legs["put"], combined=combined, fees_complete=fees_complete,
        status=("available" if combined["available"] and matched else
                "review_required" if combined["available"] else "unavailable"),
        reason=combined["reason"] or (None if matched else "reconciliation_mismatch"),
        usable_for_exit_decisions=combined["available"] and matched)
    return base
