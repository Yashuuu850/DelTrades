"""Pure timestamp-aware statistics and long-option valuation helpers.

Inputs are ``PriceObservation`` values ordered oldest to newest. A missing price
breaks the usable segment; it is never removed and bridged over. Every rolling
calculation requires caller-provided gap and quote-age limits plus evaluation time.
After a larger timestamp gap, history starts a new segment. No observation
cadence or volatility threshold is selected by this module.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable


WINDOWS = (5, 20, 60)


@dataclass(frozen=True)
class PriceObservation:
    timestamp: datetime
    price: float | int | None


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("Observation timestamps must be datetime values")
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _amount(value: float | int, name: str, *, positive: bool = True) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(result) or (positive and result <= 0):
        expectation = "positive" if positive else "finite"
        raise ValueError(f"{name} must be finite and {expectation}")
    return result


def _mean(values: list[float]) -> float:
    # Divide before summing so a valid mean of very large finite prices does
    # not overflow merely because the unscaled total would.
    return math.fsum(value / len(values) for value in values)


def _population_stddev(values: list[float]) -> float:
    mean = _mean(values)
    deviations = [value - mean for value in values]
    scale = max((abs(value) for value in deviations), default=0.0)
    if scale == 0:
        return 0.0
    normalized_variance = math.fsum((value / scale) ** 2 for value in deviations) / len(values)
    return scale * math.sqrt(normalized_variance)


def _segment(observations: Iterable[PriceObservation], max_gap_seconds: float | None,
             max_age_seconds: float | None, now: datetime) -> list[float] | None:
    """Return the valid contiguous suffix, or None when continuity is unknown."""
    if max_gap_seconds is None or max_age_seconds is None:
        return None
    max_gap = _amount(max_gap_seconds, "max_gap_seconds")
    max_age = _amount(max_age_seconds, "max_age_seconds", positive=False)
    if max_age < 0:
        raise ValueError("max_age_seconds must be non-negative")
    evaluation_time = _utc(now)
    points = list(observations)
    previous: datetime | None = None
    current_segment: list[float] = []
    for point in points:
        if not isinstance(point, PriceObservation):
            raise ValueError("Use timestamped PriceObservation values")
        stamp = _utc(point.timestamp)
        if stamp > evaluation_time:
            raise ValueError("Future observations are not valid input")
        if previous is not None and stamp <= previous:
            raise ValueError("Observation timestamps must be strictly increasing")
        gap = (stamp - previous).total_seconds() if previous is not None else None
        if gap is not None and gap > max_gap:
            current_segment = []
        previous = stamp
        if point.price is None:
            current_segment = []
            continue
        current_segment.append(_amount(point.price, "price"))
    if not points or previous is None:
        return None
    quote_age = (evaluation_time - previous).total_seconds()
    if quote_age < 0 or quote_age > max_age:
        return None
    return current_segment


def rolling_mean(observations: Iterable[PriceObservation], window: int, *,
                 max_gap_seconds: float | None = None,
                 max_age_seconds: float | None = None, now: datetime) -> float | None:
    """Mean of the last N continuous observations; needs N valid points."""
    _validate_window(window)
    series = _segment(observations, max_gap_seconds, max_age_seconds, now)
    return _mean(series[-window:]) if series is not None and len(series) >= window else None


def rolling_stddev(observations: Iterable[PriceObservation], window: int, *,
                   max_gap_seconds: float | None = None,
                   max_age_seconds: float | None = None, now: datetime) -> float | None:
    """Population standard deviation (ddof=0) of the last N points."""
    _validate_window(window)
    series = _segment(observations, max_gap_seconds, max_age_seconds, now)
    return _population_stddev(series[-window:]) if series is not None and len(series) >= window else None


def rolling_statistics(observations: Iterable[PriceObservation], *,
                       max_gap_seconds: float | None = None,
                       max_age_seconds: float | None = None,
                       now: datetime) -> dict[int, dict[str, float | None]]:
    """Return mean and population standard deviation for 5, 20, and 60 points."""
    points = list(observations)
    return {window: {"mean": rolling_mean(points, window, max_gap_seconds=max_gap_seconds,
                                           max_age_seconds=max_age_seconds, now=now),
                     "stddev": rolling_stddev(points, window, max_gap_seconds=max_gap_seconds,
                                               max_age_seconds=max_age_seconds, now=now)}
            for window in WINDOWS}


def preceding_z_score(observations: Iterable[PriceObservation], window: int, *,
                      max_gap_seconds: float | None = None,
                      max_age_seconds: float | None = None,
                      now: datetime) -> float | None:
    """Score latest point against exactly N prior continuous observations.

    Needs N + 1 valid observations. A zero preceding population deviation
    returns None rather than infinity or an arbitrary score.
    """
    _validate_window(window)
    series = _segment(observations, max_gap_seconds, max_age_seconds, now)
    if series is None or len(series) < window + 1:
        return None
    prior, current = series[-window - 1:-1], series[-1]
    deviation = _population_stddev(prior)
    if deviation == 0:
        return None
    score = (current - _mean(prior)) / deviation
    return score if math.isfinite(score) else None


def momentum(observations: Iterable[PriceObservation], lookback: int = 1, *,
             max_gap_seconds: float | None = None,
             max_age_seconds: float | None = None,
             now: datetime) -> float | None:
    """Absolute price change from N continuous observations earlier."""
    _validate_window(lookback)
    series = _segment(observations, max_gap_seconds, max_age_seconds, now)
    if series is None or len(series) <= lookback:
        return None
    return series[-1] - series[-1 - lookback]


def fractional_rate_of_change(observations: Iterable[PriceObservation], lookback: int = 1, *,
                              max_gap_seconds: float | None = None,
                              max_age_seconds: float | None = None,
                              now: datetime) -> float | None:
    """Fractional change ``current / prior - 1`` over N continuous points."""
    _validate_window(lookback)
    series = _segment(observations, max_gap_seconds, max_age_seconds, now)
    if series is None or len(series) <= lookback:
        return None
    result = series[-1] / series[-1 - lookback] - 1.0
    return result if math.isfinite(result) else None


def volatility_ratio(observations: Iterable[PriceObservation], short_window: int = 5,
                     long_window: int = 60, *, max_gap_seconds: float | None = None,
                     max_age_seconds: float | None = None,
                     now: datetime) -> float | None:
    """Short/long population standard-deviation ratio over one segment."""
    _validate_window(short_window)
    _validate_window(long_window)
    if short_window > long_window:
        raise ValueError("short_window must not exceed long_window")
    series = _segment(observations, max_gap_seconds, max_age_seconds, now)
    if series is None or len(series) < long_window:
        return None
    long_std = _population_stddev(series[-long_window:])
    if long_std == 0:
        return None
    ratio = _population_stddev(series[-short_window:]) / long_std
    return ratio if math.isfinite(ratio) else None


def classify_volatility_regime(ratio: float | None, low_threshold: float,
                               high_threshold: float) -> str | None:
    """Classify only with caller-supplied thresholds; no implicit defaults."""
    low = _amount(low_threshold, "low_threshold", positive=False)
    high = _amount(high_threshold, "high_threshold", positive=False)
    if low < 0 or high < 0 or low >= high:
        raise ValueError("thresholds must be non-negative and low_threshold < high_threshold")
    if ratio is None:
        return None
    value = _amount(ratio, "ratio", positive=False)
    if value < low:
        return "low"
    if value > high:
        return "high"
    return "normal"


def quote_is_fresh(timestamp: datetime | None, now: datetime,
                   max_age_seconds: float) -> bool:
    """Reject missing, stale, future, or invalid timestamps; naive means UTC."""
    if timestamp is None:
        return False
    try:
        age = (_utc(now) - _utc(timestamp)).total_seconds()
        max_age = _amount(max_age_seconds, "max_age_seconds", positive=False)
    except (TypeError, ValueError):
        return False
    return 0 <= age <= max_age


def bid_ask_spread(bid: float | None, ask: float | None, *,
                   quote_timestamp: datetime | None, now: datetime,
                   max_quote_age_seconds: float) -> dict[str, float] | None:
    """Return spread for a fresh, positive, non-crossed quote; else None."""
    if bid is None or ask is None or not quote_is_fresh(quote_timestamp, now, max_quote_age_seconds):
        return None
    bid_value, ask_value = _amount(bid, "bid"), _amount(ask, "ask")
    if ask_value < bid_value:
        raise ValueError("Ask must be greater than or equal to bid")
    spread = ask_value - bid_value
    midpoint = ask_value / 2.0 + bid_value / 2.0
    return {"spread": spread, "midpoint": midpoint,
            "spread_percent": spread / midpoint * 100.0}


def _quote_value(bid: float | None, entry: float | None, quantity: int,
                 multiplier: float, quote_timestamp: datetime | None,
                 now: datetime, max_quote_age_seconds: float) -> tuple[float, float] | None:
    if bid is None or entry is None or not quote_is_fresh(quote_timestamp, now, max_quote_age_seconds):
        return None
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
        raise ValueError("current_quantity must be a non-negative integer")
    bid_value, entry_value, contract_multiplier = (
        _amount(bid, "executable bid"), _amount(entry, "entry fill price"),
        _amount(multiplier, "contract_value"),
    )
    return (bid_value * quantity * contract_multiplier,
            entry_value * quantity * contract_multiplier)


def calculate_leg_position(executable_bid: float | None,
                           entry_average_fill_price: float | None,
                           current_quantity: int, contract_value: float = 1.0, *,
                           entry_fees: float | None = None,
                           estimated_liquidation_costs: float | None = None,
                           quote_timestamp: datetime | None,
                           now: datetime,
                           max_quote_age_seconds: float) -> dict[str, float | None] | None:
    """Value a long leg at executable bid; unknown fees leave net P&L unknown."""
    value = _quote_value(executable_bid, entry_average_fill_price, current_quantity,
                         contract_value, quote_timestamp, now, max_quote_age_seconds)
    if value is None:
        return None
    liquidation, entry_cost = value
    entry_fee = None if entry_fees is None else _amount(entry_fees, "entry_fees", positive=False)
    exit_cost = (None if estimated_liquidation_costs is None else
                 _amount(estimated_liquidation_costs, "estimated_liquidation_costs", positive=False))
    net_pnl = (None if entry_fee is None or exit_cost is None else
               liquidation - entry_cost - entry_fee - exit_cost)
    return {"liquidation_value": liquidation, "entry_cost": entry_cost,
            "entry_fees": entry_fee, "estimated_liquidation_costs": exit_cost,
            "unrealised_pnl_before_fees": liquidation - entry_cost,
            "unrealised_pnl": net_pnl}


def calculate_combined_position(call_bid: float | None, put_bid: float | None,
                                 call_entry_average_fill_price: float | None,
                                 put_entry_average_fill_price: float | None,
                                 call_current_quantity: int, put_current_quantity: int,
                                 call_contract_value: float = 1.0,
                                 put_contract_value: float = 1.0, *,
                                 call_entry_fees: float | None = None,
                                 put_entry_fees: float | None = None,
                                 call_estimated_liquidation_costs: float | None = None,
                                 put_estimated_liquidation_costs: float | None = None,
                                 call_quote_timestamp: datetime | None,
                                 put_quote_timestamp: datetime | None,
                                 now: datetime,
                                 max_quote_age_seconds: float) -> dict[str, float | None] | None:
    """Combine leg valuations using independent fills, multipliers, and sizes."""
    call = _quote_value(call_bid, call_entry_average_fill_price, call_current_quantity,
                        call_contract_value, call_quote_timestamp, now, max_quote_age_seconds)
    put = _quote_value(put_bid, put_entry_average_fill_price, put_current_quantity,
                       put_contract_value, put_quote_timestamp, now, max_quote_age_seconds)
    if call is None or put is None:
        return None
    call_liquidation, call_entry_cost = call
    put_liquidation, put_entry_cost = put
    liquidation = call_liquidation + put_liquidation
    entry_cost = call_entry_cost + put_entry_cost
    fee_inputs = (call_entry_fees, put_entry_fees, call_estimated_liquidation_costs,
                  put_estimated_liquidation_costs)
    fees = [None if item is None else _amount(item, "fee", positive=False) for item in fee_inputs]
    known = all(item is not None for item in fees)
    net_pnl = liquidation - entry_cost - sum(item for item in fees if item is not None) if known else None
    return {"call_liquidation_value": call_liquidation,
            "put_liquidation_value": put_liquidation,
            "combined_liquidation_value": liquidation,
            "call_entry_cost": call_entry_cost,
            "put_entry_cost": put_entry_cost,
            "combined_entry_cost": entry_cost,
            "call_entry_fees": fees[0], "put_entry_fees": fees[1],
            "call_estimated_liquidation_costs": fees[2],
            "put_estimated_liquidation_costs": fees[3],
            "combined_unrealised_pnl_before_fees": liquidation - entry_cost,
            "combined_unrealised_pnl": net_pnl}


def _validate_window(window: int) -> None:
    if isinstance(window, bool) or not isinstance(window, int) or window < 1:
        raise ValueError("window/lookback must be a positive integer")
