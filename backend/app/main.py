import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Literal
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, get_db, initialize_database
from app.models import StrategyConfig, TradeRecord
from app.services.contract_selector import choose_straddle
from app.services.delta_rest import DeltaAPIError, delta
from app.services.execution_engine import buy_straddle, close_straddle, estimate_cost, max_affordable_quantity
from app.services.exit_valuation_adapter import ACTIVE_STATES, value_trade
from app.services.market_stream import market_stream
from app.services.market_feature_pipeline import features_for_symbol, subscribed_features
from app.services.statistical_exit_engine import (
    ExitSignalThresholds, SignalConfirmation, decide_exit, evaluate_exit_signal,
)
from app.services.paper_exit_service import (
    PaperExitLeg, PaperExitService, record_paper_exit, record_paper_signal,
)
from app.services.paper_performance import build_paper_performance
from app.services.trade_quote_lifecycle import install_trade_quote_lifecycle_hooks

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize_database()
    install_trade_quote_lifecycle_hooks()
    market_stream.bind_lifecycle_loop(asyncio.get_running_loop())
    market_stream.candidate_subscription_error = None
    db = SessionLocal()
    try:
        # These are platform-managed candidate symbols only. A local open state
        # does not establish current exchange exposure.
        candidates = [(trade.id, trade.state, trade.call_symbol, trade.put_symbol)
                      for trade in db.query(TradeRecord).filter(TradeRecord.state == "open").all()]
    finally:
        db.close()
    for candidate in candidates:
        try:
            await market_stream.apply_trade_candidate(*candidate)
        except ValueError as exc:
            log.error("Could not subscribe stored option candidate (%s)", exc)
    await market_stream.start()
    start_paper_exit_monitor()
    try:
        yield
    finally:
        await stop_paper_exit_monitor()
        await market_stream.stop()


app = FastAPI(title="Delta BTC Straddle Terminal API", version="0.1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=settings.origins, allow_methods=["*"], allow_headers=["*"])
live_trading_armed = False
exit_confirmation = SignalConfirmation(settings.exit_confirmation_observations)
exit_confirmations: dict[int, SignalConfirmation] = {}
paper_exit_service = PaperExitService()
paper_monitor_task: asyncio.Task | None = None
latest_paper_exit_status: dict[int, dict] = {}
PAPER_MONITOR_INTERVAL_SECONDS = 15
paper_monitor_status = {
    "running": False,
    "interval_seconds": PAPER_MONITOR_INTERVAL_SECONDS,
    "last_started_at": None,
    "last_completed_at": None,
    "last_error": None,
    "iteration_count": 0,
}


async def exchange_call(awaitable):
    try:
        return await awaitable
    except DeltaAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/health")
def health():
    return {"ok": True, "delta_environment": settings.delta_environment,
            "rest_endpoint": settings.rest_base_url,
            "public_websocket_endpoint": settings.public_websocket_url,
            "private_websocket_endpoint": settings.private_websocket_url,
            "read_only_mode": settings.delta_environment == "demo",
            "live_trading_configured": settings.order_submission_enabled,
            "credentials_configured": settings.active_credentials_configured,
            "live_trading_armed": live_trading_armed,
            "websocket": market_stream.status}


@app.get("/api/market/btc")
async def btc_ticker():
    data = await exchange_call(delta.tickers({"contract_types": "perpetual_futures", "underlying_asset_symbols": "BTC"}))
    rows = data.get("result", [])
    if not rows:
        raise HTTPException(502, "Delta returned no BTC perpetual ticker data")
    return rows[0]


@app.get("/api/market/options/status")
async def option_market_status():
    """Read-only option feed and candidate subscription health."""
    return market_stream.status_snapshot()


@app.get("/api/market/options/quotes")
async def option_market_quotes():
    """Read-only validated public quotes; this endpoint has no side effects."""
    return {"quotes": market_stream.quote_snapshot()}


@app.get("/api/market/options/features")
async def option_market_features():
    """Read-only analytics from accepted public option quotes."""
    return subscribed_features()


async def run_paper_exit_monitor_once(db: Session) -> dict:
    """Evaluate one observation cycle; called by the backend monitor task."""
    config = db.get(StrategyConfig, 1) or StrategyConfig(id=1)
    if not config.exit_strategy_enabled:
        latest_paper_exit_status.clear()
        return {"paper_only": True, "enabled": False, "items": []}
    global exit_confirmation
    if exit_confirmation.required_observations != config.exit_confirmation_observations:
        exit_confirmation = SignalConfirmation(config.exit_confirmation_observations)
    trades = db.query(TradeRecord).filter(
        TradeRecord.state == "open", TradeRecord.exit_strategy == "statistical",
    ).order_by(TradeRecord.id).all()
    rows = []
    for trade in trades:
        try:
            strategy = json.loads(trade.exit_strategy_settings or "{}")
            thresholds = ExitSignalThresholds(
                strategy["exit_z_score_threshold"],
                strategy["exit_volatility_ratio_threshold"],
                strategy["exit_momentum_reversal_min_return"],
            )
            required = strategy["exit_confirmation_observations"]
        except (KeyError, TypeError, ValueError):
            rows.append({"trade_id": trade.id, "trade_state": trade.state,
                         "decision": {"decision": "BLOCKED", "reason": "exit_strategy_settings_invalid"},
                         "paper_exit_status": trade.paper_exit_status})
            continue
        call_features = features_for_symbol(trade.call_symbol)
        put_features = features_for_symbol(trade.put_symbol)
        call_signal = evaluate_exit_signal(call_features, thresholds=thresholds)
        put_signal = evaluate_exit_signal(put_features, thresholds=thresholds)
        signal_reasons = [f"call:{reason}" for reason in call_signal["reasons"]]
        signal_reasons.extend(f"put:{reason}" for reason in put_signal["reasons"])
        signal = {"generated": bool(signal_reasons),
                  "reason": signal_reasons[0] if signal_reasons else "no_exit_condition",
                  "reasons": signal_reasons,
                  "values": {"call": call_signal["values"], "put": put_signal["values"]},
                  "evaluated_at": datetime.now(timezone.utc).isoformat()}
        observation_id = (f"{call_features.get('latest_observation_id')}|"
                          f"{put_features.get('latest_observation_id')}")
        confirmation_engine = exit_confirmations.get(trade.id)
        if confirmation_engine is None or confirmation_engine.required_observations != required:
            confirmation_engine = SignalConfirmation(required)
            exit_confirmations[trade.id] = confirmation_engine
        confirmation = confirmation_engine.observe(
            trade.id, {**signal, "valid_observation": bool(
                call_features.get("available") and put_features.get("available"))}, observation_id)
        valuation = await value_trade(db, trade)
        quote_valid = bool(call_features.get("available") and put_features.get("available"))
        position_verified = valuation.get("position_verification") == "verified"
        decision = decide_exit(
            signal=signal, confirmation=confirmation, trade_state=trade.state,
            quote_valid=quote_valid, position_verified=position_verified,
        )
        record_paper_signal(db, trade, observation_id=observation_id,
                            signal=signal, confirmation=confirmation, decision=decision)
        paper_result = None
        if trade.paper_exit_status == "filled":
            decision = {**decision, "decision": "BLOCKED", "reason": "paper_exit_already_filled"}
        elif decision["decision"] == "EXIT_CONFIRMED":
            try:
                paper_exit_service.restore_trade(trade.id, trade.paper_exit_log)
            except (TypeError, ValueError):
                decision = {**decision, "decision": "BLOCKED", "reason": "paper_exit_log_invalid"}
                paper_result = {"status": "blocked", "reason": "paper_exit_log_invalid", "fills": []}
            else:
                call_history = market_stream.quote_store.history(trade.call_symbol)
                put_history = market_stream.quote_store.history(trade.put_symbol)
                call_qty = valuation.get("call", {}).get("current_quantity")
                put_qty = valuation.get("put", {}).get("current_quantity")
                paper_result = paper_exit_service.execute(
                    trade_id=trade.id, decision=decision, observation_id=observation_id,
                    legs=(PaperExitLeg(
                        trade.call_symbol, call_qty, call_history[-1] if call_history else None,
                        trade.call_entry_average_fill_price,
                        valuation.get("call", {}).get("contract_multiplier")),
                          PaperExitLeg(
                        trade.put_symbol, put_qty, put_history[-1] if put_history else None,
                        trade.put_entry_average_fill_price,
                        valuation.get("put", {}).get("contract_multiplier"))),
                    now=datetime.now(timezone.utc), max_quote_age_seconds=settings.option_quote_max_age_seconds,
                )
                if paper_result.get("mode") == "paper":
                    paper_result = record_paper_exit(
                        db, trade, observation_id=observation_id,
                        result=paper_result, reason=decision["reason"],
                    )
                elif paper_result.get("status") == "blocked":
                    decision = {**decision, "decision": "BLOCKED",
                                "reason": paper_result.get("reason", "paper_exit_blocked")}
        rows.append({"trade_id": trade.id, "trade_state": trade.state,
                     "exit_strategy": trade.exit_strategy,
                     "call_features": call_features, "put_features": put_features,
                     "signal": signal, "confirmation": confirmation, "decision": decision,
                     "position_verification": valuation.get("position_verification"),
                     "valuation": valuation, "paper_exit_result": paper_result,
                     "paper_exit_status": trade.paper_exit_status,
                     "paper_exit_reason": trade.paper_exit_reason,
                     "paper_realised_gross_pnl": trade.paper_realised_gross_pnl,
                     "paper_realised_net_pnl": trade.paper_realised_net_pnl})
    latest_paper_exit_status.clear()
    latest_paper_exit_status.update({row["trade_id"]: row for row in rows})
    return {"paper_only": True, "enabled": True, "items": rows}


async def paper_exit_monitor_loop() -> None:
    """Run the existing paper monitor independently of dashboard requests."""
    paper_monitor_status["running"] = True
    try:
        while True:
            db = None
            paper_monitor_status["last_started_at"] = datetime.now(timezone.utc).isoformat()
            try:
                db = SessionLocal()
                await run_paper_exit_monitor_once(db)
                paper_monitor_status["last_completed_at"] = datetime.now(timezone.utc).isoformat()
                paper_monitor_status["last_error"] = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                paper_monitor_status["last_error"] = exc.__class__.__name__
                log.exception("Paper exit monitor iteration failed (%s)", exc.__class__.__name__)
            finally:
                paper_monitor_status["iteration_count"] += 1
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        paper_monitor_status["last_error"] = "DatabaseSessionCloseError"
                        log.exception("Paper exit monitor database session close failed")
            await asyncio.sleep(PAPER_MONITOR_INTERVAL_SECONDS)
    finally:
        paper_monitor_status["running"] = False


def start_paper_exit_monitor() -> asyncio.Task:
    """Start at most one monitor task in this application process."""
    global paper_monitor_task
    if paper_monitor_task is not None and not paper_monitor_task.done():
        return paper_monitor_task
    paper_monitor_task = asyncio.create_task(
        paper_exit_monitor_loop(), name="paper-exit-monitor",
    )
    return paper_monitor_task


async def stop_paper_exit_monitor() -> None:
    """Cancel and await the monitor before shutting down market data."""
    global paper_monitor_task
    task = paper_monitor_task
    if task is None:
        return
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    if paper_monitor_task is task:
        paper_monitor_task = None


@app.get("/api/market/options/exit-status")
def option_exit_status(db: Session = Depends(get_db)):
    """Display the latest monitor snapshot without evaluating or executing exits."""
    config = db.get(StrategyConfig, 1) or StrategyConfig(id=1)
    if not config.exit_strategy_enabled:
        return {"paper_only": True, "enabled": False, "items": []}
    trades = db.query(TradeRecord).filter(
        TradeRecord.state == "open", TradeRecord.exit_strategy == "statistical",
    ).order_by(TradeRecord.id).all()
    items = []
    for trade in trades:
        cached = latest_paper_exit_status.get(trade.id)
        if cached is not None:
            items.append({**cached, "paper_exit_status": trade.paper_exit_status,
                          "paper_exit_reason": trade.paper_exit_reason,
                          "paper_realised_gross_pnl": trade.paper_realised_gross_pnl,
                          "paper_realised_net_pnl": trade.paper_realised_net_pnl})
            continue
        try:
            signals = json.loads(trade.paper_signal_log or "[]")
            latest_signal = signals[-1] if isinstance(signals, list) and signals else None
        except (TypeError, ValueError):
            latest_signal = None
        items.append({
            "trade_id": trade.id, "trade_state": trade.state,
            "exit_strategy": trade.exit_strategy,
            "signal": latest_signal or {"generated": False, "reason": "awaiting_background_evaluation"},
            "confirmation": None,
            "decision": ((latest_signal or {}).get("decision") if isinstance(latest_signal, dict)
                         else None) or {"decision": "HOLD", "reason": "awaiting_background_evaluation"},
            "position_verification": None, "valuation": None,
            "paper_exit_result": None,
            "paper_exit_status": trade.paper_exit_status,
            "paper_exit_reason": trade.paper_exit_reason,
            "paper_realised_gross_pnl": trade.paper_realised_gross_pnl,
            "paper_realised_net_pnl": trade.paper_realised_net_pnl,
        })
    return {"paper_only": True, "enabled": True, "items": items}


@app.get("/api/paper-performance")
def paper_performance(db: Session = Depends(get_db)):
    """Return basic performance analysis from persisted paper observations."""
    trades = db.query(TradeRecord).order_by(TradeRecord.id.desc()).all()
    report = build_paper_performance(trades)
    quotes = market_stream.quote_snapshot()
    feed = market_stream.status_snapshot()
    report["market_data_reliability"] = {
        "connection_status": feed["connection_status"],
        "reconnection_count": feed["reconnection_count"],
        "subscribed_symbols": len(feed["active_candidate_subscriptions"]),
        "valid_quote_count": sum(1 for quote in quotes if quote.get("valid")),
    }
    report["paper_monitor"] = dict(paper_monitor_status)
    return report


_expiry_cache: tuple[float, str] | None = None


async def get_btc_option_chain(expiry: str | None = None):
    """Use product metadata to keep the ticker request to one live BTC expiry."""
    global _expiry_cache
    if not expiry:
        now = time.time()
        if _expiry_cache and now - _expiry_cache[0] < 60:
            expiry = _expiry_cache[1]
        else:
            catalogue = await delta.products({
                "contract_types": "call_options,put_options", "states": "live", "page_size": 100,
            })
            btc_options = [p for p in catalogue.get("result", [])
                           if p.get("contract_type") in {"call_options", "put_options"}
                           and (p.get("underlying_asset") or {}).get("symbol") == "BTC"
                           and p.get("state") == "live" and p.get("settlement_time")]
            expiries = sorted({p["settlement_time"] for p in btc_options})
            if not expiries:
                raise HTTPException(502, "Delta returned no live BTC option expiry")
            expiry = datetime.fromisoformat(expiries[0].replace("Z", "+00:00")).strftime("%d-%m-%Y")
            _expiry_cache = (now, expiry)
    return await delta.option_chain(expiry)


@app.get("/api/market/options")
async def option_chain(expiry: str | None = None):
    data = await exchange_call(get_btc_option_chain(expiry))
    return data.get("result", [])


@app.get("/api/market/products")
async def products():
    data = await exchange_call(delta.products({"contract_types": "call_options,put_options", "states": "live", "page_size": 100}))
    return data.get("result", [])


@app.get("/api/market/candles")
async def candles(symbol: str = "BTCUSD", resolution: str = "1m", limit: int = 300):
    if resolution not in {"1m", "3m", "5m", "15m"}:
        raise HTTPException(400, "Unsupported resolution")
    limit = max(20, min(limit, 2000))
    seconds = int(resolution[:-1]) * 60
    end = int(time.time())
    data = await exchange_call(delta.candles(symbol, resolution, end - seconds * limit, end))
    return data.get("result", [])


@app.get("/api/market/orderbook/{symbol}")
async def orderbook(symbol: str):
    return await exchange_call(delta.orderbook(symbol))


@app.get("/api/account")
async def account():
    balances, positions, orders, fills = await asyncio.gather(
        delta.balances(), delta.positions(), delta.orders(), delta.fills(), return_exceptions=True,
    )
    return {
        "environment": settings.delta_environment,
        "balances": balances.get("result", []) if isinstance(balances, dict) else [],
        "positions": positions.get("result", []) if isinstance(positions, dict) else [],
        "orders": orders.get("result", []) if isinstance(orders, dict) else [],
        "fills": fills.get("result", []) if isinstance(fills, dict) else [],
        "errors": {name: str(value) for name, value in (
            ("balances", balances), ("positions", positions), ("orders", orders), ("fills", fills),
        ) if isinstance(value, Exception)},
    }


class StrategyUpdate(BaseModel):
    timeframe: str = "5m"
    max_combined_premium: float = Field(3, gt=0, le=3)
    quantity: int = Field(100, ge=1, le=100)
    max_daily_loss: float = Field(25, gt=0)
    max_trades_per_day: int = Field(2, ge=1)
    max_holding_minutes: int = Field(240, ge=1)
    entry_condition: str = "manual_signal"
    exit_condition: Literal["target_or_stop", "statistical"] = "target_or_stop"
    exit_z_score_threshold: float = Field(2.0, gt=0, le=20)
    exit_volatility_ratio_threshold: float = Field(1.5, gt=0, le=20)
    exit_momentum_reversal_min_return: float = Field(0.001, ge=0, le=1)
    exit_confirmation_observations: int = Field(2, ge=1, le=100)
    exit_strategy_enabled: bool = False
    stop_loss_percent: float = Field(30, gt=0, le=100)
    profit_target_percent: float = Field(30, gt=0)
    enabled: bool = False


@app.get("/api/strategy")
def get_strategy(db: Session = Depends(get_db)):
    row = db.get(StrategyConfig, 1)
    if not row:
        row = StrategyConfig(id=1)
        db.add(row); db.commit(); db.refresh(row)
    elif row.max_combined_premium > 3:
        # The old setting was in raw quote points; the trading workflow now caps
        # the actual combined premium budget at USD 3 across both legs.
        row.max_combined_premium = 3
        if row.quantity == 1:
            row.quantity = 100
        db.add(row); db.commit(); db.refresh(row)
    return {key: getattr(row, key) for key in StrategyUpdate.model_fields}


@app.put("/api/strategy")
def update_strategy(update: StrategyUpdate, db: Session = Depends(get_db)):
    if update.timeframe not in {"1m", "3m", "5m", "15m"}:
        raise HTTPException(400, "Unsupported timeframe")
    row = db.get(StrategyConfig, 1) or StrategyConfig(id=1)
    for key, value in update.model_dump().items():
        setattr(row, key, value)
    db.add(row); db.commit(); db.refresh(row)
    snapshot = json.dumps({
        "exit_z_score_threshold": row.exit_z_score_threshold,
        "exit_volatility_ratio_threshold": row.exit_volatility_ratio_threshold,
        "exit_momentum_reversal_min_return": row.exit_momentum_reversal_min_return,
        "exit_confirmation_observations": row.exit_confirmation_observations,
    }, separators=(",", ":"))
    for trade in db.query(TradeRecord).filter(TradeRecord.state == "open").all():
        trade.exit_strategy = row.exit_condition
        trade.exit_strategy_settings = snapshot
        db.add(trade)
    db.commit()
    global exit_confirmation, exit_confirmations
    exit_confirmation = SignalConfirmation(row.exit_confirmation_observations)
    exit_confirmations = {}
    return {key: getattr(row, key) for key in StrategyUpdate.model_fields}


@app.get("/api/strategy/selection")
async def strategy_selection(db: Session = Depends(get_db)):
    row = db.get(StrategyConfig, 1) or StrategyConfig(id=1)
    try:
        ticker_data, btc_data = await asyncio.gather(
            get_btc_option_chain(),
            delta.tickers({"contract_types": "perpetual_futures", "underlying_asset_symbols": "BTC"}),
        )
    except DeltaAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    btc = (btc_data.get("result") or [{}])[0]
    spot = float(btc.get("spot_price") or btc.get("close") or 0)
    if spot <= 0:
        raise HTTPException(502, "Delta BTC price unavailable")
    return choose_straddle(ticker_data.get("result", []), spot, row.max_combined_premium)


OPTION_SYMBOL = re.compile(r"^([CP])-BTC-(\d+)-(\d{6})$")


async def live_pair_details(call_symbol: str, put_symbol: str):
    call_match, put_match = OPTION_SYMBOL.fullmatch(call_symbol), OPTION_SYMBOL.fullmatch(put_symbol)
    if not call_match or not put_match or call_match.group(1) != "C" or put_match.group(1) != "P":
        raise HTTPException(400, "Select one valid BTC call and one valid BTC put")
    if call_match.group(2, 3) != put_match.group(2, 3):
        raise HTTPException(400, "Call and put must have the same strike and expiry")
    try:
        call_data, put_data, call_quote, put_quote, btc_data = await asyncio.gather(
            delta.product(call_symbol), delta.product(put_symbol),
            delta.ticker(call_symbol), delta.ticker(put_symbol),
            delta.tickers({"contract_types": "perpetual_futures", "underlying_asset_symbols": "BTC"}),
        )
    except DeltaAPIError as exc:
        raise HTTPException(502, str(exc)) from exc
    call_product = call_data.get("result", {})
    put_product = put_data.get("result", {})
    call_ticker = call_quote.get("result", {})
    put_ticker = put_quote.get("result", {})
    if not call_product or not put_product or not call_ticker or not put_ticker:
        raise HTTPException(502, "Delta did not return current option product and ticker details")
    for product in (call_product, put_product):
        if product.get("state") != "live" or product.get("trading_status") != "operational":
            raise HTTPException(409, f"{product.get('symbol')} is not operational for trading")
        if (product.get("quoting_asset") or {}).get("symbol") != "USD" or (product.get("settling_asset") or {}).get("symbol") != "USD":
            raise HTTPException(409, "The selected pair is not quoted and settled in USD; USD budget sizing is unavailable")
    now_us = int(time.time() * 1_000_000)
    for ticker in (call_ticker, put_ticker):
        stamp = int(ticker.get("timestamp") or 0)
        if not stamp or now_us - stamp > 30_000_000:
            raise HTTPException(409, "Option quote is stale; wait for fresh Delta market data")
    btc_rows = btc_data.get("result", [])
    spot = (btc_rows[0].get("spot_price") or btc_rows[0].get("close")) if btc_rows else None
    if not spot:
        raise HTTPException(502, "Delta BTC index price is unavailable")
    asks = ((call_ticker.get("quotes") or {}).get("best_ask"),
            (put_ticker.get("quotes") or {}).get("best_ask"))
    if not all(asks):
        raise HTTPException(409, "Both option legs need a live ask quote before buying")
    return call_product, put_product, call_ticker, put_ticker, str(spot), str(asks[0]), str(asks[1])


class PairRequest(BaseModel):
    call_symbol: str
    put_symbol: str


class BuyStraddleRequest(PairRequest):
    budget_usd: float = Field(3.0, gt=0, le=3.0)
    confirmation: str


class CloseStraddleRequest(PairRequest):
    confirmation: str


@app.get("/api/trading/status")
def trading_status():
    return {"environment": settings.delta_environment,
            "read_only_mode": settings.delta_environment == "demo",
            "configured": settings.order_submission_enabled,
            "credentials_configured": settings.active_credentials_configured,
            "armed": live_trading_armed}


@app.post("/api/trading/arm")
def arm_live_trading(body: dict):
    global live_trading_armed
    if settings.delta_environment == "demo":
        raise HTTPException(403, "Demo environment is read-only; order submission is disabled")
    if not settings.live_trading_enabled:
        raise HTTPException(403, "Set LIVE_TRADING_ENABLED=true in backend/.env before arming live orders")
    if not settings.active_credentials_configured:
        raise HTTPException(403, "Configure Delta API credentials in backend/.env first")
    if body.get("confirmation") != "ENABLE LIVE TRADING":
        raise HTTPException(400, "Explicit live-trading confirmation is required")
    live_trading_armed = True
    return {"armed": True, "message": "Live order submission armed until this backend restarts or is disarmed"}


@app.post("/api/trading/disarm")
def disarm_live_trading():
    global live_trading_armed
    live_trading_armed = False
    return {"armed": False}


@app.post("/api/trading/preview")
async def trading_preview(body: PairRequest, db: Session = Depends(get_db)):
    call, put, call_ticker, put_ticker, spot, call_ask, put_ask = await live_pair_details(body.call_symbol, body.put_symbol)
    call_cost = estimate_cost(call_ask, call, spot, 1)
    put_cost = estimate_cost(put_ask, put, spot, 1)
    config = db.get(StrategyConfig, 1) or StrategyConfig(id=1)
    unit = call_cost["total_usd"] + put_cost["total_usd"]
    budget = min(3.0, config.max_combined_premium)
    quantity = max_affordable_quantity(budget, unit, config.quantity)
    available = None
    if settings.active_credentials_configured:
        try:
            wallet = await delta.balances()
            usd_wallet = next((x for x in wallet.get("result", []) if x.get("asset_symbol") == "USD"), None)
            available = float(usd_wallet.get("available_balance") or 0) if usd_wallet else 0
        except DeltaAPIError:
            available = None
    est_total = float(unit * quantity)
    return {"currency": "USD", "budget_usd": budget, "quantity_per_leg": quantity,
            "call_ask": call_ask, "put_ask": put_ask,
            "call_contract_value": call["contract_value"], "put_contract_value": put["contract_value"],
            "call_estimated_total_usd": float(call_cost["total_usd"]),
            "put_estimated_total_usd": float(put_cost["total_usd"]),
            "estimated_total_usd": est_total, "available_usd": available,
            "within_budget": quantity > 0 and est_total <= budget,
            "note": "Premium is price × live contract value × quantity. Fees use live product rates and Delta's current India GST rate; final fees come from exchange fills."}


@app.post("/api/trading/buy-straddle")
async def execute_buy_straddle(body: BuyStraddleRequest, db: Session = Depends(get_db)):
    if settings.delta_environment == "demo":
        raise HTTPException(403, "Demo environment is read-only; order submission is disabled")
    if not settings.order_submission_enabled or not live_trading_armed:
        raise HTTPException(403, "Live trading is not armed. Enable the environment setting and use the dashboard confirmation first.")
    expected = f"BUY {body.call_symbol} + {body.put_symbol}"
    if body.confirmation != expected:
        raise HTTPException(400, "Order confirmation did not match the selected contracts")
    config = db.get(StrategyConfig, 1) or StrategyConfig(id=1)
    if body.budget_usd > min(3.0, config.max_combined_premium):
        raise HTTPException(400, "Order budget exceeds the configured USD risk limit")
    call, put, _, _, spot, call_ask, put_ask = await live_pair_details(body.call_symbol, body.put_symbol)
    if ((call.get("settling_asset") or {}).get("symbol") != "USD" or
            (put.get("settling_asset") or {}).get("symbol") != "USD"):
        raise HTTPException(409, "Both contracts must settle in USD for this USD-budget order")
    positions_data = await exchange_call(delta.positions())
    positions = positions_data.get("result", [])
    active = {p.get("product_symbol"): int(p.get("size") or 0) for p in positions}
    if active.get(body.call_symbol, 0) or active.get(body.put_symbol, 0):
        raise HTTPException(409, "An existing position is already open for one of these contracts")
    if db.query(TradeRecord).filter(TradeRecord.state == "open").count():
        raise HTTPException(409, "Close the existing platform straddle before opening another")
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    todays = db.query(TradeRecord).filter(TradeRecord.created_at >= today).all()
    if len(todays) >= config.max_trades_per_day:
        raise HTTPException(409, "Maximum daily trade count reached")
    daily_pnl = sum(x.realised_pnl or 0 for x in todays)
    if daily_pnl <= -config.max_daily_loss:
        raise HTTPException(409, "Maximum daily loss limit reached")
    try:
        wallet = await delta.balances()
    except DeltaAPIError as exc:
        raise HTTPException(502, str(exc)) from exc
    usd_wallet = next((x for x in wallet.get("result", []) if x.get("asset_symbol") == "USD"), None)
    if not usd_wallet:
        raise HTTPException(409, "Delta returned no USD wallet balance for these USD-settled option contracts")
    unit_cost = estimate_cost(call_ask, call, spot, 1)["total_usd"] + estimate_cost(put_ask, put, spot, 1)["total_usd"]
    quantity = max_affordable_quantity(min(body.budget_usd, config.max_combined_premium), unit_cost, config.quantity)
    if quantity < 1:
        raise HTTPException(409, "The budget cannot buy one matched call-and-put pair including estimated fees")
    estimate = unit_cost * quantity
    available = Decimal(str(usd_wallet.get("available_balance") or "0"))
    if available < estimate:
        raise HTTPException(409, f"Insufficient USD available balance: need about {estimate:.4f} USD, available {available:.4f} USD")
    try:
        return await buy_straddle(db, call, put, call_ask, put_ask, spot,
                                  float(min(body.budget_usd, config.max_combined_premium)), quantity)
    except (DeltaAPIError, ValueError) as exc:
        raise HTTPException(502, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/trading/close-straddle")
async def execute_close_straddle(body: CloseStraddleRequest, db: Session = Depends(get_db)):
    if settings.delta_environment == "demo":
        raise HTTPException(403, "Demo environment is read-only; order submission is disabled")
    if not settings.order_submission_enabled or not live_trading_armed:
        raise HTTPException(403, "Live trading is not armed")
    expected = f"CLOSE {body.call_symbol} + {body.put_symbol}"
    if body.confirmation != expected:
        raise HTTPException(400, "Close confirmation did not match the selected contracts")
    call, put, _, _, _, _, _ = await live_pair_details(body.call_symbol, body.put_symbol)
    try:
        return await close_straddle(db, body.call_symbol, body.put_symbol,
                                    [], call, put)
    except DeltaAPIError as exc:
        raise HTTPException(502, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/history")
def trade_history(db: Session = Depends(get_db)):
    rows = db.query(TradeRecord).order_by(TradeRecord.created_at.desc()).limit(200).all()
    return [{"id": x.id, "state": x.state, "call_symbol": x.call_symbol, "put_symbol": x.put_symbol,
             "strike": x.strike, "expiry": x.expiry, "quantity": x.quantity, "entry_premium": x.entry_premium,
             "exit_premium": x.exit_premium, "realised_pnl": x.realised_pnl,
             "created_at": x.created_at.isoformat(), "closed_at": x.closed_at.isoformat() if x.closed_at else None}
            for x in rows]


@app.get("/api/valuations")
async def active_valuations(db: Session = Depends(get_db)):
    """Read-only exit valuations for records that may still carry exposure."""
    rows = db.query(TradeRecord).filter(TradeRecord.state.in_(ACTIVE_STATES)).order_by(TradeRecord.id).all()
    return {"valuations": [await value_trade(db, row) for row in rows]}


@app.get("/api/trades/{trade_id}/valuation")
async def trade_valuation(trade_id: int, db: Session = Depends(get_db)):
    row = db.get(TradeRecord, trade_id)
    if row is None:
        raise HTTPException(404, "Trade record not found")
    return await value_trade(db, row)


@app.websocket("/api/stream")
async def stream(websocket: WebSocket):
    await websocket.accept()
    queue = await market_stream.subscribe()
    try:
        await websocket.send_json({"type": "connection", "status": market_stream.status})
        while True:
            event = await queue.get()
            await websocket.send_json(event)
    except WebSocketDisconnect:
        pass
    finally:
        market_stream.unsubscribe(queue)
