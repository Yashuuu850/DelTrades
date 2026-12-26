"""Basic, read-only analysis of persisted paper exit records."""

from __future__ import annotations

import json
import math
from typing import Any, Iterable


def _read_list(raw: Any) -> list:
    try:
        value = json.loads(raw or "[]") if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _read_list_checked(raw: Any) -> tuple[list, bool]:
    if raw is None:
        return [], True
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return [], False
    return (value, True) if isinstance(value, list) else ([], False)


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def build_paper_performance(trades: Iterable[Any], *, recent_limit: int = 20) -> dict[str, Any]:
    """Summarize complete exits while retaining partial history separately."""
    total_signals = blocked_signals = completed_exits = incomplete_exits = 0
    winning = losing = breakeven = unknown_gross = unknown_net = 0
    known_gross_subtotal = 0.0
    completed_gross_values: list[float] = []
    completed_net_values: list[float] = []
    groups: dict[str, dict[str, Any]] = {}
    recent: list[dict[str, Any]] = []
    fill_count = filled_quantity = 0
    checked_records = malformed_signal_logs = malformed_exit_logs = 0
    duplicate_signals = duplicate_exits = duplicate_fills = 0

    for trade in trades:
        raw_signals = getattr(trade, "paper_signal_log", "[]")
        raw_exits = getattr(trade, "paper_exit_log", "[]")
        signals, signals_valid = _read_list_checked(raw_signals)
        exits, exits_valid = _read_list_checked(raw_exits)
        has_raw_records = raw_signals not in (None, "", "[]") or raw_exits not in (None, "", "[]")
        if not signals and not exits and not getattr(trade, "paper_exit_status", None) and not has_raw_records:
            continue
        checked_records += 1
        malformed_signal_logs += not signals_valid
        malformed_exit_logs += not exits_valid
        signal_ids: set[str] = set()
        for signal in signals:
            observation_id = signal.get("observation_id") if isinstance(signal, dict) else None
            if observation_id is not None:
                signal_id = json.dumps(observation_id, sort_keys=True, default=str)
                if signal_id in signal_ids:
                    duplicate_signals += 1
                signal_ids.add(signal_id)
        strategy = getattr(trade, "exit_strategy", None) or "unknown"
        group = groups.setdefault(strategy, {
            "exit_condition": strategy, "signals": 0, "blocked_signals": 0,
            "completed_exits": 0, "incomplete_exits": 0,
            "winning_exits": 0, "losing_exits": 0, "unknown_gross_pnl_exits": 0,
            "known_gross_pnl_subtotal": 0.0,
        })
        total_signals += len(signals)
        group["signals"] += len(signals)
        for signal in signals:
            decision = signal.get("decision") if isinstance(signal, dict) else None
            if isinstance(decision, dict) and decision.get("decision") == "BLOCKED":
                blocked_signals += 1
                group["blocked_signals"] += 1

        valid_exits = [event for event in exits if isinstance(event, dict)]
        exit_ids: set[str] = set()
        fill_ids: set[tuple[str, str]] = set()
        for event in valid_exits:
            observation_id = event.get("observation_id")
            if observation_id is not None:
                exit_id = json.dumps(observation_id, sort_keys=True, default=str)
                if exit_id in exit_ids:
                    duplicate_exits += 1
                exit_ids.add(exit_id)
            for fill in _read_list(event.get("fills")):
                if not isinstance(fill, dict) or not isinstance(fill.get("symbol"), str):
                    continue
                fill_id = (json.dumps(observation_id, sort_keys=True, default=str), fill["symbol"])
                if fill_id in fill_ids:
                    duplicate_fills += 1
                fill_ids.add(fill_id)
        fills = [fill for event in valid_exits for fill in _read_list(event.get("fills"))
                 if isinstance(fill, dict) and isinstance(fill.get("quantity"), int)
                 and not isinstance(fill.get("quantity"), bool) and fill["quantity"] > 0]
        fill_count += len(fills)
        filled_quantity += sum(fill["quantity"] for fill in fills)
        is_complete = getattr(trade, "paper_exit_status", None) == "filled" and bool(fills)
        has_partial = bool(fills) and not is_complete
        if is_complete:
            completed_exits += 1
            group["completed_exits"] += 1
            gross = getattr(trade, "paper_realised_gross_pnl", None)
            if _finite(gross):
                gross_value = float(gross)
                known_gross_subtotal += gross_value
                completed_gross_values.append(gross_value)
                group["known_gross_pnl_subtotal"] += gross_value
                if gross_value > 0:
                    winning += 1
                    group["winning_exits"] += 1
                elif gross_value < 0:
                    losing += 1
                    group["losing_exits"] += 1
                else:
                    breakeven += 1
            else:
                unknown_gross += 1
                group["unknown_gross_pnl_exits"] += 1
            net = getattr(trade, "paper_realised_net_pnl", None)
            fees_known = bool(fills) and all(_finite(fill.get("fees")) for fill in fills)
            if not _finite(net) or not fees_known:
                unknown_net += 1
            else:
                completed_net_values.append(float(net))
        elif has_partial or getattr(trade, "paper_exit_status", None) in {"partial", "unfilled"}:
            incomplete_exits += 1
            group["incomplete_exits"] += 1

        for event in valid_exits:
            event_fills = [fill for fill in _read_list(event.get("fills")) if isinstance(fill, dict)]
            timestamp = max((str(fill.get("timestamp")) for fill in event_fills
                             if fill.get("timestamp")), default=None)
            if event.get("mode") != "paper":
                continue
            recent.append({
                "trade_id": getattr(trade, "id", None),
                "exit_condition": strategy,
                "timestamp": timestamp,
                "status": event.get("status", "unknown"),
                "complete": event.get("status") == "filled",
                "reason": event.get("reason"),
                "fills": event_fills,
                "fees_known": bool(event_fills) and all(_finite(fill.get("fees")) for fill in event_fills),
            })

    recent.sort(key=lambda item: item["timestamp"] or "", reverse=True)
    all_completed_have_gross = completed_exits > 0 and unknown_gross == 0
    all_completed_have_net = completed_exits > 0 and unknown_net == 0
    return {
        "paper_only": True,
        "total_exit_signals": total_signals,
        "blocked_exit_signals": blocked_signals,
        "total_paper_exits": completed_exits,
        "incomplete_paper_exits": incomplete_exits,
        "gross_realised_pnl": sum(completed_gross_values) if all_completed_have_gross else None,
        "known_gross_realised_pnl_subtotal": known_gross_subtotal,
        "gross_pnl_unknown_completed_exits": unknown_gross,
        "winning_paper_exits": winning,
        "losing_paper_exits": losing,
        "breakeven_paper_exits": breakeven,
        "net_realised_pnl": sum(completed_net_values) if all_completed_have_net else None,
        "net_pnl_unknown_completed_exits": unknown_net,
        "fees_unknown": unknown_net > 0,
        "paper_fill_count": fill_count,
        "paper_filled_quantity": filled_quantity,
        "reliability_summary": {
            "paper_records_checked": checked_records,
            "malformed_signal_logs": malformed_signal_logs,
            "malformed_exit_logs": malformed_exit_logs,
            "duplicate_signal_observations": duplicate_signals,
            "duplicate_paper_exit_observations": duplicate_exits,
            "duplicate_paper_fills": duplicate_fills,
            "records_recoverable": malformed_signal_logs == 0 and malformed_exit_logs == 0,
            "long_duration_reliability_claimed": False,
        },
        "grouped_by_exit_condition": sorted(groups.values(), key=lambda item: item["exit_condition"]),
        "recent_paper_exits": recent[:max(0, recent_limit)],
    }
