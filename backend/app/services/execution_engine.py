import asyncio
import json
import logging
import math
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN

from sqlalchemy.orm import Session

from app.models import StrategyConfig, TradeRecord
from app.services.delta_rest import DeltaAPIError, delta

log = logging.getLogger(__name__)
execution_lock = asyncio.Lock()


def dec(value, name: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"Delta did not return a valid {name}") from exc
    if not result.is_finite():
        raise ValueError(f"Delta did not return a valid {name}")
    return result


def estimate_cost(price, product: dict, spot, quantity: int) -> dict:
    """Estimate USD option premium and fee using live product multipliers and rates."""
    multiplier = dec(product.get("contract_value"), "contract multiplier")
    if multiplier <= 0:
        raise ValueError("Live contract multiplier must be positive")
    premium = dec(price, "option ask") * multiplier * quantity
    notional = dec(spot, "BTC index price") * multiplier * quantity
    specs = product.get("product_specs") or {}
    taker_rate = dec(product.get("taker_commission_rate"), "taker fee rate")
    premium_fee_rate = dec(specs.get("premium_commission_rate"), "premium fee cap")
    raw_fee = notional * taker_rate
    fee = min(raw_fee, premium * premium_fee_rate)
    gst_rate = Decimal("0.18")
    fee_with_tax = fee * (Decimal("1") + gst_rate)
    return {"premium_usd": premium, "notional_usd": notional,
            "fee_usd": fee_with_tax, "total_usd": premium + fee_with_tax}


def max_affordable_quantity(budget_usd, per_unit_usd, quantity_cap: int) -> int:
    budget = dec(budget_usd, "USD budget")
    unit = dec(per_unit_usd, "per-straddle cost")
    if budget <= 0 or unit <= 0:
        return 0
    return max(0, min(quantity_cap, int((budget / unit).to_integral_value(rounding=ROUND_DOWN))))


def _result(data: dict) -> dict:
    return data.get("result") if isinstance(data, dict) and isinstance(data.get("result"), dict) else {}


def filled_size(order: dict) -> int:
    size = int(order.get("size") or 0)
    unfilled = int(order.get("unfilled_size") or 0)
    return max(0, size - unfilled)


def _record_leg_entry(trade: TradeRecord, side: str, order: dict) -> None:
    try:
        average_price = float(order["average_fill_price"]) if order.get("average_fill_price") is not None else None
    except (TypeError, ValueError):
        average_price = None
    if average_price is not None and (not math.isfinite(average_price) or average_price <= 0):
        average_price = None
    setattr(trade, f"{side}_entry_average_fill_price", average_price)
    setattr(trade, f"{side}_filled_quantity", filled_size(order))
    # The order response exposes created_at/updated_at, not an individual fill
    # timestamp. Keep this NULL until actual fill records are reconciled.
    setattr(trade, f"{side}_entry_filled_at", None)
    commission = order.get("paid_commission")
    try:
        commission_value = float(commission) if commission is not None else None
    except (TypeError, ValueError):
        commission_value = None
    if commission_value is not None and not math.isfinite(commission_value):
        commission_value = None
    setattr(trade, f"{side}_entry_commission", commission_value)
    # Delta's order response does not identify the complete tax/fee total.
    setattr(trade, f"{side}_entry_fee_total", None)


def _client_id(label: str) -> str:
    # Delta currently limits client_order_id to 32 characters.
    return f"{label}-{uuid.uuid4().hex[:23]}"[:32]


async def _submit(payload: dict, client_id: str) -> dict:
    try:
        response = await delta.place_order(payload)
        return _result(response)
    except DeltaAPIError as exc:
        if not exc.outcome_unknown:
            raise
        # A lost HTTP response can happen after the exchange accepted the order. Reconcile
        # by the unique client id instead of blindly retrying and risking a duplicate.
        try:
            return _result(await delta.order_by_client_id(client_id))
        except DeltaAPIError as lookup_exc:
            raise DeltaAPIError("Order submission outcome is unknown; client-order lookup did not reconcile it",
                                outcome_unknown=True) from lookup_exc


async def _recover_long(product: dict, quantity: int, trade: TradeRecord | None = None,
                        order_log: list | None = None, db: Session | None = None) -> dict:
    if quantity <= 0:
        return {"filled_size": 0}
    client_id = _client_id("recover")
    detail = {"client_order_id": client_id, "order_id": None, "symbol": product["symbol"],
              "recovery": True, "requested": quantity, "filled_size": 0, "state": "submitting"}
    if order_log is not None:
        order_log.append(detail)
    if trade is not None and db is not None and order_log is not None:
        trade.order_ids = json.dumps(order_log)
        db.add(trade); db.commit()
    payload = {
        "product_id": product["id"], "size": quantity, "side": "sell",
        "order_type": "market_order", "reduce_only": True,
        "client_order_id": client_id,
    }
    try:
        result = await _submit(payload, client_id)
    except Exception:
        detail["state"] = "outcome_unknown"
        if trade is not None and db is not None and order_log is not None:
            trade.order_ids = json.dumps(order_log)
            db.add(trade); db.commit()
        raise
    detail.update({"order_id": result.get("id"), "state": result.get("state"),
                   "filled_size": filled_size(result),
                   "average_fill_price": result.get("average_fill_price"),
                   "commission": result.get("paid_commission") or result.get("commission") or 0})
    if trade is not None and db is not None and order_log is not None:
        trade.order_ids = json.dumps(order_log)
        db.add(trade); db.commit()
    return {"order": result, "filled_size": filled_size(result), "client_order_id": client_id}


async def buy_straddle(db: Session, call_product: dict, put_product: dict,
                       call_ask: str, put_ask: str, spot: str, budget_usd: float,
                       quantity_cap: int) -> dict:
    """Submit two capped IOC buys, reconcile both fills, and reduce any unmatched long leg."""
    async with execution_lock:
        if db.query(TradeRecord).filter(TradeRecord.state.in_(
            ["submitting", "open", "closing", "urgent_recovery_required", "urgent_close_required"]
        )).count():
            raise ValueError("A straddle is already active or awaiting exchange reconciliation")
        call_cost = estimate_cost(call_ask, call_product, spot, 1)
        put_cost = estimate_cost(put_ask, put_product, spot, 1)
        per_pair = call_cost["total_usd"] + put_cost["total_usd"]
        quantity = max_affordable_quantity(budget_usd, per_pair, quantity_cap)
        if quantity < 1:
            raise ValueError("The USD budget is below the cost of one call-and-put pair including estimated fees")

        strategy = db.get(StrategyConfig, 1) or StrategyConfig(id=1)
        exit_settings = json.dumps({
            "exit_z_score_threshold": strategy.exit_z_score_threshold or 2.0,
            "exit_volatility_ratio_threshold": strategy.exit_volatility_ratio_threshold or 1.5,
            "exit_momentum_reversal_min_return": (0.001 if strategy.exit_momentum_reversal_min_return is None
                                                   else strategy.exit_momentum_reversal_min_return),
            "exit_confirmation_observations": strategy.exit_confirmation_observations or 2,
        }, separators=(",", ":"))
        trade = TradeRecord(state="submitting", call_symbol=call_product["symbol"],
                            put_symbol=put_product["symbol"], strike=float(call_product["strike_price"]),
                            expiry=str(call_product["settlement_time"]), quantity=quantity,
                            entry_premium=None, order_ids="[]",
                            exit_strategy=strategy.exit_condition,
                            exit_strategy_settings=exit_settings)
        db.add(trade); db.commit(); db.refresh(trade)
        order_log = []

        async def buy_leg(product: dict, ask: str, side_label: str) -> dict:
            client_id = _client_id(side_label)
            item = {"client_order_id": client_id, "order_id": None,
                    "symbol": product["symbol"], "requested_quantity": quantity,
                    "state": "submitting", "filled_size": 0}
            order_log.append(item)
            trade.order_ids = json.dumps(order_log)
            db.add(trade); db.commit()
            payload = {
                "product_id": product["id"], "size": quantity, "side": "buy",
                "order_type": "limit_order", "limit_price": str(ask),
                "time_in_force": "ioc", "post_only": False,
                "client_order_id": client_id,
            }
            try:
                order = await _submit(payload, client_id)
            except Exception:
                item["state"] = "outcome_unknown"
                trade.order_ids = json.dumps(order_log)
                db.add(trade); db.commit()
                raise
            item.update({"order_id": order.get("id"), "state": order.get("state"),
                         "size": order.get("size"), "unfilled_size": order.get("unfilled_size"),
                         "average_fill_price": order.get("average_fill_price"),
                         "requested_quantity": quantity,
                         "paid_commission": order.get("paid_commission"),
                         "commission": order.get("paid_commission") or order.get("commission") or 0,
                         "filled_size": filled_size(order)})
            trade.order_ids = json.dumps(order_log)
            db.add(trade); db.commit()
            return item

        try:
            call_order = await buy_leg(call_product, call_ask, "call")
            _record_leg_entry(trade, "call", call_order)
        except Exception as exc:
            trade.state = "urgent_recovery_required" if isinstance(exc, DeltaAPIError) and exc.outcome_unknown else "rejected"
            db.add(trade); db.commit()
            if trade.state == "urgent_recovery_required":
                raise RuntimeError("URGENT: call order outcome is unknown; reconcile Delta orders and positions before retrying") from exc
            raise

        try:
            put_order = await buy_leg(put_product, put_ask, "put")
            _record_leg_entry(trade, "put", put_order)
        except Exception as exc:
            if isinstance(exc, DeltaAPIError) and exc.outcome_unknown:
                trade.state = "urgent_recovery_required"
                db.add(trade); db.commit()
                raise RuntimeError("URGENT: put order outcome is unknown; inspect both Delta option positions before retrying") from exc
            try:
                recovered = await _recover_long(call_product, call_order["filled_size"], trade, order_log, db)
            except Exception as recovery_exc:
                trade.state = "urgent_recovery_required"
                db.add(trade); db.commit()
                raise RuntimeError("URGENT: put leg failed and call-leg recovery could not be confirmed") from recovery_exc
            trade.order_ids = json.dumps(order_log)
            trade.state = "recovered" if recovered["filled_size"] == call_order["filled_size"] else "urgent_recovery_required"
            db.add(trade); db.commit()
            if trade.state == "urgent_recovery_required":
                raise RuntimeError("URGENT: second leg failed and the filled call could not be fully closed") from exc
            raise RuntimeError("Put leg failed; the filled call was closed with a reduce-only order") from exc

        call_filled, put_filled = call_order["filled_size"], put_order["filled_size"]
        matched = min(call_filled, put_filled)
        call_remainder, put_remainder = call_filled - matched, put_filled - matched
        try:
            recovered_call = await _recover_long(call_product, call_remainder, trade, order_log, db) if call_remainder else {"filled_size": 0}
            recovered_put = await _recover_long(put_product, put_remainder, trade, order_log, db) if put_remainder else {"filled_size": 0}
        except Exception as exc:
            trade.state = "urgent_recovery_required"
            db.add(trade); db.commit()
            raise RuntimeError("URGENT: an unmatched option leg could not be confirmed closed") from exc
        trade.order_ids = json.dumps(order_log)
        trade.quantity = matched
        trade.entry_premium = float(
            dec(call_order.get("average_fill_price") or call_ask, "call fill price") * dec(call_product["contract_value"], "call multiplier") * matched
            + dec(put_order.get("average_fill_price") or put_ask, "put fill price") * dec(put_product["contract_value"], "put multiplier") * matched
        ) if matched else None
        all_recovered = (recovered_call["filled_size"] == call_remainder and
                         recovered_put["filled_size"] == put_remainder)
        try:
            reconciled = await delta.positions()
            actual = {p.get("product_symbol"): int(p.get("size") or 0)
                      for p in reconciled.get("result", [])}
            call_position = actual.get(call_product["symbol"], 0)
            put_position = actual.get(put_product["symbol"], 0)
        except DeltaAPIError as exc:
            trade.state = "urgent_recovery_required"
            order_log.append({"reconciliation": "failed", "reason": str(exc)})
            trade.order_ids = json.dumps(order_log)
            db.add(trade); db.commit()
            raise RuntimeError("URGENT: order fills were received but Delta positions could not be reconciled") from exc
        positions_match = call_position == matched and put_position == matched
        trade.call_entry_reconciled_quantity = call_position
        trade.put_entry_reconciled_quantity = put_position
        if matched > 0 and call_filled == put_filled:
            trade.state = "open"
        elif all_recovered:
            trade.state = "open" if matched else "recovered"
        else:
            trade.state = "urgent_recovery_required"
        if not positions_match:
            trade.state = "urgent_recovery_required"
            order_log.append({"reconciliation": "position_mismatch", "call_size": call_position,
                              "put_size": put_position, "expected_matched_size": matched})
        db.add(trade); db.commit()
        if trade.state == "urgent_recovery_required":
            raise RuntimeError("URGENT: unmatched option quantity remains open; inspect Delta positions immediately")
        return {"trade_id": trade.id, "state": trade.state, "quantity": matched,
                "call": call_order, "put": put_order, "estimated_pair_cost_usd": float(per_pair),
                "estimated_total_cost_usd": float(per_pair * quantity),
                "orders": order_log}


async def close_straddle(db: Session, call_symbol: str, put_symbol: str,
                         positions: list[dict], call_product: dict, put_product: dict) -> dict:
    """Close only the selected BTC option positions, using reduce-only orders and exchange fills."""
    async with execution_lock:
        products = {call_symbol: call_product, put_symbol: put_product}
        # Refresh while holding the execution lock so a close cannot use a stale
        # pre-lock position snapshot after a concurrent entry.
        latest_positions = await delta.positions()
        positions = latest_positions.get("result", [])
        order_log = []
        closed = {}
        trade = db.query(TradeRecord).filter(
            TradeRecord.call_symbol == call_symbol, TradeRecord.put_symbol == put_symbol,
            TradeRecord.state.in_(["open", "urgent_recovery_required", "urgent_close_required", "closing"]),
        ).order_by(TradeRecord.created_at.desc()).first()
        existing = json.loads(trade.order_ids or "[]") if trade else []
        if trade:
            trade.state = "closing"
            db.add(trade); db.commit()
        for symbol in (call_symbol, put_symbol):
            position = next((p for p in positions if (p.get("product_symbol") or p.get("symbol")) == symbol), None)
            size = int(position.get("size") or 0) if position else 0
            if not size:
                closed[symbol] = {"requested": 0, "filled_size": 0, "state": "already_flat"}
                continue
            client_id = _client_id("close")
            detail = {"client_order_id": client_id, "order_id": None, "symbol": symbol,
                      "requested": abs(size), "filled_size": 0, "state": "submitting"}
            order_log.append(detail)
            if trade:
                trade.order_ids = json.dumps(existing + order_log)
                db.add(trade); db.commit()
            payload = {
                "product_id": products[symbol]["id"], "size": abs(size),
                "side": "sell" if size > 0 else "buy", "order_type": "market_order",
                "reduce_only": True, "client_order_id": client_id,
            }
            try:
                order = await _submit(payload, client_id)
            except Exception:
                if trade:
                    trade.state = "urgent_close_required"
                    db.add(trade); db.commit()
                raise
            fill = filled_size(order)
            detail.update({"order_id": order.get("id"), "filled_size": fill,
                           "state": order.get("state"), "average_fill_price": order.get("average_fill_price"),
                           "commission": order.get("paid_commission") or order.get("commission") or 0})
            if trade:
                trade.order_ids = json.dumps(existing + order_log)
                db.add(trade); db.commit()
            closed[symbol] = detail

        all_orders_filled = all(x["filled_size"] == x["requested"] for x in closed.values())
        # Re-read the live positions endpoint after the close orders; an accepted order
        # alone does not mean the positions are flat.
        try:
            reconciled = await delta.positions()
            remaining = {symbol: int(next((p.get("size") or 0 for p in reconciled.get("result", [])
                                           if (p.get("product_symbol") or p.get("symbol")) == symbol), 0))
                         for symbol in (call_symbol, put_symbol)}
        except DeltaAPIError as exc:
            if trade:
                trade.state = "urgent_close_required"
                trade.order_ids = json.dumps(existing + order_log)
                db.add(trade); db.commit()
            raise RuntimeError("URGENT: close orders were sent but Delta positions could not be reconciled") from exc
        for symbol, value in remaining.items():
            closed[symbol]["remaining_size"] = value
        all_flat = all_orders_filled and all(value == 0 for value in remaining.values())
        if trade:
            trade.order_ids = json.dumps(existing + order_log)
            if all_flat:
                trade.state = "closed"
                trade.closed_at = datetime.now(timezone.utc)
                trade.exit_premium = float(sum(
                    dec(x.get("average_fill_price") or 0, "exit fill price") *
                    dec(products[x["symbol"]].get("contract_value"), "contract multiplier") *
                    x["filled_size"] for x in order_log
                ))
                gst = Decimal("1.18")
                entry_fees = sum(dec(x.get("commission") or 0, "entry commission") * gst
                                 for x in existing if x.get("symbol") in products)
                exit_fees = sum(dec(x.get("commission") or 0, "exit commission") * gst for x in order_log)
                trade.realised_pnl = float(dec(trade.exit_premium or 0, "exit premium")
                                           - dec(trade.entry_premium or 0, "entry premium")
                                           - entry_fees - exit_fees)
            else:
                trade.state = "urgent_close_required"
            db.add(trade); db.commit()
        if not all_flat:
            raise RuntimeError("URGENT: Delta reports a remaining option position; inspect the Positions table")
        return {"state": "closed", "positions": closed, "orders": order_log}
