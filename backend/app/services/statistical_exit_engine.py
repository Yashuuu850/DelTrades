"""Small, paper-only statistical exit signal and decision helpers.

Threshold defaults are development values only. They are not validated trading
parameters and must not be interpreted as evidence of profitability.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.config import settings


@dataclass(frozen=True)
class ExitSignalThresholds:
    z_score_abs: float = settings.exit_z_score_threshold
    volatility_ratio: float = settings.exit_volatility_ratio_threshold
    momentum_reversal_min_return: float = settings.exit_momentum_reversal_min_return


def evaluate_exit_signal(
    features: dict[str, Any],
    *,
    thresholds: ExitSignalThresholds | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate simple conditions from one valid feature snapshot."""
    evaluated_at = now or datetime.now(timezone.utc)
    rules = thresholds or ExitSignalThresholds()
    values = {"z_score": None, "volatility_ratio": None,
              "return_5": None, "return_20": None}
    if not features.get("available"):
        return {"generated": False, "reason": "quote_unavailable",
                "reasons": [], "values": values, "evaluated_at": evaluated_at.isoformat()}

    z_scores = features.get("z_scores", {})
    returns = features.get("returns", {})
    volatility = features.get("volatility", {})
    z_score = z_scores.get(20)
    return_5, return_20 = returns.get(5), returns.get(20)
    vol_5, vol_60 = volatility.get(5), volatility.get(60)
    values.update(z_score=z_score, return_5=return_5, return_20=return_20)
    reasons: list[str] = []
    if z_score is not None and abs(z_score) >= rules.z_score_abs:
        reasons.append("z_score_threshold")
    if vol_5 is not None and vol_60 is not None and vol_60 > 0:
        ratio = vol_5 / vol_60
        values["volatility_ratio"] = ratio
        if ratio >= rules.volatility_ratio:
            reasons.append("volatility_increase")
    if (return_5 is not None and return_20 is not None
            and return_5 * return_20 < 0
            and abs(return_5) >= rules.momentum_reversal_min_return):
        reasons.append("momentum_reversal")
    return {"generated": bool(reasons), "reason": reasons[0] if reasons else "no_exit_condition",
            "reasons": reasons, "values": values, "evaluated_at": evaluated_at.isoformat()}


@dataclass
class SignalConfirmation:
    required_observations: int = 2
    _states: dict[Any, tuple[Any, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.required_observations, bool) or self.required_observations < 1:
            raise ValueError("required_observations must be a positive integer")

    def observe(self, key: Any, signal: dict[str, Any], observation_id: Any) -> dict[str, Any]:
        if not signal.get("valid_observation", True):
            self._states.pop(key, None)
            count = 0
        elif not signal.get("generated"):
            self._states.pop(key, None)
            count = 0
        else:
            previous = self._states.get(key)
            if previous is None:
                count = 1
            elif previous[0] == observation_id:
                count = previous[1]
            else:
                count = previous[1] + 1
            self._states[key] = (observation_id, count)
        return {"confirmed": count >= self.required_observations,
                "count": count, "required": self.required_observations}


def decide_exit(
    *,
    signal: dict[str, Any],
    confirmation: dict[str, Any],
    trade_state: str,
    quote_valid: bool,
    position_verified: bool,
) -> dict[str, Any]:
    """Return a reasoned decision; never authorizes a live order."""
    if not quote_valid:
        decision, reason = "BLOCKED", "quote_invalid_or_stale"
    elif not position_verified:
        decision, reason = "BLOCKED", "position_unverified"
    elif trade_state == "closed":
        decision, reason = "BLOCKED", "trade_already_closed"
    elif trade_state != "open":
        decision, reason = "BLOCKED", "trade_not_open"
    elif not signal.get("generated"):
        decision, reason = "HOLD", signal.get("reason", "no_exit_condition")
    elif confirmation.get("confirmed"):
        decision, reason = "EXIT_CONFIRMED", signal.get("reason", "confirmed_exit_signal")
    else:
        decision, reason = "EXIT_CANDIDATE", signal.get("reason", "awaiting_confirmation")
    return {"decision": decision, "reason": reason,
            "evaluated_at": signal.get("evaluated_at")}
