"""Validated, bounded storage for public Delta ob_l1 option quotes.

Delta ob_l1 ``lts`` (last book update) and ``ts`` (publish time) are documented
in microseconds since epoch. Both exchange timestamps are kept separate from
local UTC and monotonic receive times. Rejected updates are reported but never
become statistical observations.
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from app.config import settings


class QuoteParseError(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class OptionQuote:
    symbol: str
    best_bid: float
    best_bid_size: float
    best_ask: float
    best_ask_size: float
    exchange_timestamp: datetime
    publish_timestamp: datetime
    received_at_utc: datetime
    received_monotonic: float
    source_channel: str = "ob_l1"
    update_identity: tuple[Any, ...] = ()


def _positive_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise QuoteParseError(f"invalid_{field}_type")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise QuoteParseError(f"invalid_{field}") from None
    if not math.isfinite(number):
        raise QuoteParseError(f"non_finite_{field}")
    if number <= 0:
        raise QuoteParseError(f"non_positive_{field}")
    return number


def parse_ob_l1_message(message: Any) -> OptionQuote:
    """Parse one documented Delta ``ob_l1`` JSON object (timestamps are µs)."""
    if isinstance(message, str):
        import json
        try:
            message = json.loads(message)
        except (json.JSONDecodeError, TypeError):
            raise QuoteParseError("malformed_json") from None
    if not isinstance(message, dict):
        raise QuoteParseError("message_not_object")
    if message.get("type") != "ob_l1":
        raise QuoteParseError("unexpected_channel")
    symbol = message.get("sy")
    if not isinstance(symbol, str) or not symbol.strip() or len(symbol) > 64:
        raise QuoteParseError("invalid_symbol")
    # Delta's documented ob_l1 fields: bp, bs, ap, as, lts, sy, ts.
    bid = _positive_number(message.get("bp"), "bid")
    ask = _positive_number(message.get("ap"), "ask")
    bid_size = _positive_number(message.get("bs"), "bid_size")
    ask_size = _positive_number(message.get("as"), "ask_size")
    # lts is the last order-book update; ts is the later publish timestamp.
    # Use lts for quote freshness and ordering, while retaining ts separately.
    stamp = message.get("lts")
    publish_stamp = message.get("ts")
    if (isinstance(stamp, bool) or not isinstance(stamp, int) or stamp <= 0
            or isinstance(publish_stamp, bool) or not isinstance(publish_stamp, int) or publish_stamp <= 0):
        raise QuoteParseError("invalid_exchange_timestamp")
    try:
        exchange_time = datetime.fromtimestamp(stamp / 1_000_000, tz=timezone.utc)
        publish_time = datetime.fromtimestamp(publish_stamp / 1_000_000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise QuoteParseError("invalid_exchange_timestamp") from None
    now = datetime.now(timezone.utc)
    tolerance = timedelta(seconds=settings.option_quote_clock_skew_tolerance_seconds)
    if exchange_time > now + tolerance or publish_time > now + tolerance:
        raise QuoteParseError("future_exchange_timestamp")
    if bid > ask:
        raise QuoteParseError("crossed_market")
    received_mono = time.monotonic()
    return OptionQuote(
        symbol=symbol.strip(), best_bid=bid, best_bid_size=bid_size,
        best_ask=ask, best_ask_size=ask_size,
        exchange_timestamp=exchange_time, publish_timestamp=publish_time,
        received_at_utc=now, received_monotonic=received_mono,
        update_identity=(stamp, bid, bid_size, ask, ask_size),
    )


class OptionQuoteStore:
    def __init__(self, *, history_capacity: int | None = None,
                 max_age_seconds: float | None = None,
                 max_observation_gap_seconds: float | None = None,
                 clock_skew_tolerance_seconds: float | None = None):
        self.capacity = history_capacity if history_capacity is not None else settings.option_quote_history_capacity
        self.max_age_seconds = max_age_seconds if max_age_seconds is not None else settings.option_quote_max_age_seconds
        self.max_gap_seconds = (max_observation_gap_seconds if max_observation_gap_seconds is not None
                                else settings.option_quote_max_observation_gap_seconds)
        self.clock_skew_seconds = (clock_skew_tolerance_seconds if clock_skew_tolerance_seconds is not None
                                   else settings.option_quote_clock_skew_tolerance_seconds)
        if (self.capacity < 61 or not all(math.isfinite(x) for x in
                                          (self.max_age_seconds, self.max_gap_seconds, self.clock_skew_seconds))
                or self.max_age_seconds <= 0 or self.max_gap_seconds <= 0 or self.clock_skew_seconds < 0):
            raise ValueError("Invalid option quote store configuration")
        self._history: dict[str, deque[OptionQuote]] = {}
        self._latest: dict[str, OptionQuote] = {}
        self._usable: dict[str, bool] = {}
        self._last_rejection: dict[str, str | None] = {}
        self._last_identity: dict[str, tuple[Any, ...]] = {}

    def accept(self, quote: OptionQuote, *, now_utc: datetime | None = None,
               now_monotonic: float | None = None) -> tuple[bool, str | None]:
        now_utc = now_utc or datetime.now(timezone.utc)
        now_monotonic = time.monotonic() if now_monotonic is None else now_monotonic
        reason = None
        if quote.exchange_timestamp.tzinfo is None or quote.exchange_timestamp.utcoffset() is None:
            reason = "naive_exchange_timestamp"
        elif quote.received_at_utc.tzinfo is None or quote.received_at_utc.utcoffset() is None:
            reason = "naive_receive_timestamp"
        elif not math.isfinite(quote.received_monotonic) or not math.isfinite(now_monotonic):
            reason = "invalid_receive_monotonic_time"
        elif quote.exchange_timestamp > now_utc + timedelta(seconds=self.clock_skew_seconds):
            reason = "future_exchange_timestamp"
        elif (now_utc - quote.exchange_timestamp).total_seconds() > self.max_age_seconds:
            reason = "stale_quote"
        elif quote.update_identity and self._last_identity.get(quote.symbol) == quote.update_identity:
            reason = "duplicate_update"
        else:
            previous = self._latest.get(quote.symbol)
            if previous and quote.exchange_timestamp <= previous.exchange_timestamp:
                reason = "out_of_order_update"
            elif (not all(math.isfinite(x) and x > 0 for x in
                          (quote.best_bid, quote.best_ask, quote.best_bid_size, quote.best_ask_size))):
                reason = "invalid_quote_values"
            elif quote.best_bid > quote.best_ask:
                reason = "crossed_market"
        if reason:
            self._last_rejection[quote.symbol] = reason
            return False, reason

        history = self._history.setdefault(quote.symbol, deque(maxlen=self.capacity))
        gap_reset = False
        if history:
            gap = now_monotonic - history[-1].received_monotonic
            if gap < 0:
                self._last_rejection[quote.symbol] = "out_of_order_local_receive_time"
                return False, "out_of_order_local_receive_time"
            if gap > self.max_gap_seconds:
                history.clear()
                gap_reset = True
        history.append(quote)
        self._latest[quote.symbol] = quote
        self._last_identity[quote.symbol] = quote.update_identity
        self._usable[quote.symbol] = True
        self._last_rejection[quote.symbol] = "observation_gap_reset" if gap_reset else None
        return True, self._last_rejection[quote.symbol]

    def ingest(self, message: Any, *, now_utc: datetime | None = None,
               now_monotonic: float | None = None) -> tuple[bool, str | None]:
        try:
            quote = parse_ob_l1_message(message)
        except QuoteParseError as exc:
            symbol = message.get("sy") if isinstance(message, dict) and isinstance(message.get("sy"), str) else "unknown"
            self._last_rejection[symbol] = exc.reason
            return False, exc.reason
        return self.accept(quote, now_utc=now_utc, now_monotonic=now_monotonic)

    def invalidate(self, symbols: set[str] | None = None) -> None:
        targets = set(self._history) | set(self._latest) if symbols is None else symbols
        for symbol in targets:
            self._usable[symbol] = False
            history = self._history.get(symbol)
            if history is not None:
                history.clear()
            self._last_rejection[symbol] = "reconnect_requires_fresh_quote"

    def remove(self, symbol: str) -> None:
        self._history.pop(symbol, None)
        self._latest.pop(symbol, None)
        self._usable.pop(symbol, None)
        self._last_rejection.pop(symbol, None)
        self._last_identity.pop(symbol, None)

    def history(self, symbol: str) -> tuple[OptionQuote, ...]:
        return tuple(self._history.get(symbol, ()))

    def status(self, symbol: str, *, now_utc: datetime | None = None,
               now_monotonic: float | None = None) -> dict[str, Any]:
        now_utc = now_utc or datetime.now(timezone.utc)
        now_monotonic = time.monotonic() if now_monotonic is None else now_monotonic
        quote = self._latest.get(symbol)
        if quote is None:
            return {"symbol": symbol, "quote": None, "valid": False, "fresh": False,
                    "rejection_reason": self._last_rejection.get(symbol) or "no_quote",
                    "history_size": len(self._history.get(symbol, ()))}
        receive_age = now_monotonic - quote.received_monotonic
        age = max(0.0, receive_age)
        exchange_age = (now_utc - quote.exchange_timestamp).total_seconds()
        exchange_fresh = 0 <= exchange_age <= self.max_age_seconds
        fresh = 0 <= receive_age <= self.max_age_seconds and exchange_fresh
        valid = bool(self._usable.get(symbol, False) and fresh)
        reason = self._last_rejection.get(symbol)
        if exchange_age < 0:
            reason = "future_exchange_timestamp"
        elif receive_age < 0:
            reason = "future_receive_timestamp"
        elif not fresh:
            reason = "stale_quote"
        result = asdict(quote)
        result["exchange_timestamp"] = quote.exchange_timestamp.isoformat()
        result["publish_timestamp"] = quote.publish_timestamp.isoformat()
        result["received_at_utc"] = quote.received_at_utc.isoformat()
        result["update_identity"] = list(quote.update_identity)
        return {"symbol": symbol, "quote": result, "valid": valid,
                "fresh": fresh and bool(self._usable.get(symbol, False)),
                "age_seconds": age, "exchange_age_seconds": exchange_age,
                "rejection_reason": reason,
                "history_size": len(self._history.get(symbol, ()))}

    def snapshot(self, symbols: set[str] | None = None) -> list[dict[str, Any]]:
        selected = sorted(symbols if symbols is not None else set(self._latest) | set(self._last_rejection))
        return [self.status(symbol) for symbol in selected]
