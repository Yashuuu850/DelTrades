from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import Any

from app.services.option_quote_store import OptionQuoteStore
from app.services.market_stream import market_stream
from app.services.statistical_engine import (
    PriceObservation,
    bid_ask_spread,
    fractional_rate_of_change,
    preceding_z_score,
    rolling_stddev,
)


class MarketFeaturePipeline:
    def __init__(self, store: OptionQuoteStore) -> None:
        self.store = store

    def features_for_symbol(
        self,
        symbol: str,
        *,
        now: datetime | None = None,
        now_monotonic: float | None = None,
    ) -> dict[str, Any]:
        if now is None:
            now = datetime.now(timezone.utc)

        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")

        if now_monotonic is None:
            now_monotonic = time.monotonic()

        if not math.isfinite(now_monotonic):
            raise ValueError("now_monotonic must be finite")

        status = self.store.status(
            symbol,
            now_utc=now,
            now_monotonic=now_monotonic,
        )

        if not status.get("valid", False):
            return {
                "symbol": symbol,
                "available": False,
                "reason": status.get("rejection_reason", "quote_unavailable"),
                "quote_age_seconds": status.get("age_seconds"),
                "observation_count": status.get("history_size", 0),
                "returns": {},
                "volatility": {},
                "z_scores": {},
                "spread": None,
                "imbalance": None,
                "observation_gap_seconds": None,
            }

        history = self.store.history(symbol)
        if not history:
            return {
                "symbol": symbol,
                "available": False,
                "reason": "no_quote_history",
                "quote_age_seconds": status.get("age_seconds"),
                "observation_count": 0,
                "returns": {},
                "volatility": {},
                "z_scores": {},
                "spread": None,
                "imbalance": None,
                "observation_gap_seconds": None,
            }

        observations = [
            PriceObservation(
                timestamp=quote.exchange_timestamp,
                price=(quote.best_bid + quote.best_ask) / 2.0,
            )
            for quote in history
        ]

        returns = {
            window: fractional_rate_of_change(
                observations, window,
                max_gap_seconds=self.store.max_gap_seconds,
                max_age_seconds=self.store.max_age_seconds,
                now=now,
            )
            for window in (5, 20, 60)
        }

        volatility = {
            window: rolling_stddev(
                observations, window,
                max_gap_seconds=self.store.max_gap_seconds,
                max_age_seconds=self.store.max_age_seconds,
                now=now,
            )
            for window in (5, 20, 60)
        }

        z_scores = {
            window: preceding_z_score(
                observations, window,
                max_gap_seconds=self.store.max_gap_seconds,
                max_age_seconds=self.store.max_age_seconds,
                now=now,
            )
            for window in (5, 20, 60)
        }

        latest = history[-1]
        midpoint = (latest.best_bid + latest.best_ask) / 2.0

        spread = bid_ask_spread(
            latest.best_bid,
            latest.best_ask,
            quote_timestamp=latest.exchange_timestamp,
            now=now,
            max_quote_age_seconds=self.store.max_age_seconds,
        )

        imbalance = None
        depth_total = latest.best_bid_size + latest.best_ask_size
        if depth_total > 0:
            imbalance = (
                latest.best_bid_size - latest.best_ask_size
            ) / depth_total

        observation_gap = None
        if len(history) >= 2:
            observation_gap = (
                history[-1].received_monotonic
                - history[-2].received_monotonic
            )

        return {
            "symbol": symbol,
            "available": True,
            "reason": None,
            "midpoint": midpoint,
            "quote_age_seconds": status.get("age_seconds"),
            "observation_count": len(history),
            "latest_observation_id": latest.received_monotonic,
            "returns": returns,
            "volatility": volatility,
            "z_scores": z_scores,
            "spread": spread,
            "imbalance": imbalance,
            "observation_gap_seconds": observation_gap,
        }

    def subscribed_features(
        self,
        *,
        now: datetime | None = None,
        now_monotonic: float | None = None,
    ) -> dict[str, dict[str, Any]]:
        symbols = self.store.candidate_symbols()

        return {
            symbol: self.features_for_symbol(
                symbol,
                now=now,
                now_monotonic=now_monotonic,
            )
            for symbol in symbols
        }


def features_for_symbol(
    symbol: str,
    *,
    now: datetime | None = None,
    now_monotonic: float | None = None,
) -> dict[str, Any]:
    """Return features from the application's validated option quote store."""
    return MarketFeaturePipeline(market_stream.quote_store).features_for_symbol(
        symbol, now=now, now_monotonic=now_monotonic,
    )


def subscribed_features(
    *,
    now: datetime | None = None,
    now_monotonic: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Return features for currently managed option quote symbols."""
    return MarketFeaturePipeline(market_stream.quote_store).subscribed_features(
        now=now, now_monotonic=now_monotonic,
    )
