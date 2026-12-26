from datetime import datetime


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def choose_straddle(tickers: list[dict], spot: float, max_combined_premium: float,
                    max_spread_percent: float = 25.0, min_volume: float = 0.0):
    """Match actual Delta option symbols at identical strike and expiry; price pair at executable asks."""
    calls, puts = {}, {}
    for row in tickers:
        kind = row.get("contract_type")
        strike = _number(row.get("strike_price"))
        symbol = row.get("symbol", "")
        expiry = row.get("expiry_date") or row.get("settlement_time")
        if not expiry and symbol:
            suffix = symbol.rsplit("-", 1)[-1]
            try:
                expiry = datetime.strptime(suffix, "%d%m%y").date().isoformat()
            except ValueError:
                expiry = None
        if not strike or not expiry or not symbol or row.get("state", "live") != "live":
            continue
        if row.get("product_trading_status", "operational") != "operational":
            continue
        quotes = row.get("quotes") or {}
        ask, bid = _number(quotes.get("best_ask")), _number(quotes.get("best_bid"))
        volume = _number(row.get("volume")) or 0
        if not ask or ask <= 0 or not bid or bid <= 0 or ask < bid or volume < min_volume:
            continue
        spread = (ask - bid) / ((ask + bid) / 2) * 100
        if spread > max_spread_percent:
            continue
        contract_value = _number(row.get("contract_value"))
        if not contract_value or contract_value <= 0:
            continue
        item = {"symbol": symbol, "product_id": row.get("product_id"), "strike": strike,
                "expiry": expiry, "ask": ask, "bid": bid, "mark": _number(row.get("mark_price")),
                "contract_value": contract_value, "quote_asset": row.get("quoting_asset_symbol") or "USD",
                "volume": volume, "oi": row.get("oi"), "contract_size": row.get("size"),
                "spread_percent": spread, "trading_status": row.get("trading_status")}
        target = calls if kind == "call_options" else puts if kind == "put_options" else None
        if target is not None:
            target.setdefault((strike, expiry), item)

    pairs = []
    for key in calls.keys() & puts.keys():
        call, put = calls[key], puts[key]
        if call.get("trading_status") not in (None, "operational") or put.get("trading_status") not in (None, "operational"):
            continue
        combined_raw = call["ask"] + put["ask"]
        combined_usd = call["ask"] * call["contract_value"] + put["ask"] * put["contract_value"]
        if call["quote_asset"] != "USD" or put["quote_asset"] != "USD":
            continue
        if combined_usd <= max_combined_premium:
            pairs.append({"call": call, "put": put, "strike": key[0], "expiry": key[1],
                          "combined_ask": combined_raw, "combined_premium_usd": combined_usd,
                          "distance_from_atm": abs(key[0] - spot)})
    return min(pairs, key=lambda pair: (pair["expiry"], pair["distance_from_atm"])) if pairs else None
