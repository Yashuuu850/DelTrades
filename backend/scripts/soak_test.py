"""30-minute public ob_l1 soak test using the existing MarketStream.

Place in backend/scripts/ and run from backend:  py scripts/soak_test.py
Public data only: no credentials are used and no orders are possible.
"""
import argparse, asyncio, json, math, sys, time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import market_stream as ms
from app.services.option_quote_store import QuoteParseError, parse_ob_l1_message

TICKERS = "https://api.india.delta.exchange/v2/tickers"


def expiry_of(symbol):
    # C-BTC-58000-251226 -> 25 Dec 2026, 12:00 UTC (17:30 IST)
    return datetime.strptime(symbol.split("-")[-1], "%d%m%y").replace(hour=12, tzinfo=timezone.utc)


async def candidates():
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(TICKERS, params={"contract_types": "call_options,put_options",
                                              "underlying_asset_symbols": "BTC"})
        r.raise_for_status()
    rows = [x for x in r.json()["result"]
            if x.get("symbol", "").startswith(("C-BTC-", "P-BTC-")) and x.get("spot_price")]
    cutoff = datetime.now(timezone.utc) + timedelta(hours=2)
    rows = [x for x in rows if expiry_of(x["symbol"]) > cutoff]
    if not rows:
        return []
    nearest = min(expiry_of(x["symbol"]) for x in rows)
    rows = [x for x in rows if expiry_of(x["symbol"]) == nearest]
    rows.sort(key=lambda x: abs(float(x["symbol"].split("-")[2]) - float(x["spot_price"])))
    return [x["symbol"] for x in rows[:10]]


class Recorder(ms.MarketStream):
    def __init__(self):
        super().__init__()
        self.reset([])

    def reset(self, symbols):
        self.symbols = symbols
        self.count, self.distinct = Counter(), Counter()
        self.duplicate, self.older = Counter(), Counter()
        self.invalid = Counter()
        self.heartbeats = self.acks = self.disconnects = 0
        self.ages, self.sampled = [], []
        self.gap = {s: 0.0 for s in symbols}
        self.seen = {s: time.monotonic() for s in symbols}
        self.lts, self.identity = {}, {}
        self.forced_at = self.recovery = None

    async def publish(self, m):
        kind = m.get("type")
        if kind == "heartbeat":
            self.heartbeats += 1
        elif kind == "connection" and m.get("status") == "disconnected":
            self.disconnects += 1
        elif kind == "subscriptions":
            if any(c.get("name") == "ob_l1" for c in m.get("channels", [])):
                self.acks += 1
        elif kind == "ob_l1" and m.get("sy") in self.symbols:
            s, now = m["sy"], time.monotonic()
            self.count[s] += 1
            self.gap[s] = max(self.gap[s], now - self.seen[s])
            self.seen[s] = now
            try:
                q = parse_ob_l1_message(m)
            except QuoteParseError as e:
                self.invalid[e.reason] += 1
                return
            age = (q.received_at_utc - q.exchange_timestamp).total_seconds()  # from lts
            self.ages.append(age)
            if self.identity.get(s) == q.update_identity:
                self.duplicate[s] += 1
            elif s in self.lts and q.exchange_timestamp < self.lts[s]:
                self.older[s] += 1
            else:
                self.distinct[s] += 1
                self.identity[s], self.lts[s] = q.update_identity, q.exchange_timestamp
            if self.forced_at and self.recovery is None and age <= 8:
                self.recovery = now - self.forced_at


def stats(values):
    if not values:
        return None
    v = sorted(values)
    return {"min": round(v[0], 3), "avg": round(sum(v) / len(v), 3),
            "p95": round(v[math.ceil(.95 * len(v)) - 1], 3), "max": round(v[-1], 3)}


async def main(args):
    found = args.symbols or await candidates()
    if not found:
        sys.exit("FAIL: no unexpired BTC options found")
    rec = Recorder()
    await rec.subscribe_options(found)
    rec.reset(found)
    await rec.start()
    print(f"Probing {len(found)} symbols for {args.probe}s...")
    await asyncio.sleep(args.probe)
    chosen = [s for s, n in rec.distinct.most_common(2) if n >= 2]
    if not chosen:
        await rec.stop()
        sys.exit("FAIL: no candidate symbol is actively publishing")
    probe_acks = rec.acks
    await rec.unsubscribe_options(set(found) - set(chosen))
    rec.reset(chosen)
    print("Soak started:", chosen)

    started_utc, start = datetime.now(timezone.utc), time.monotonic()
    duration = args.minutes * 60
    next_print = 60
    try:
        while (elapsed := time.monotonic() - start) < duration:
            await asyncio.sleep(1)
            now = datetime.now(timezone.utc)
            # Age of the latest book at each second, including silent periods.
            rec.sampled += [(now - t).total_seconds() for t in rec.lts.values()]
            if rec.forced_at is None and elapsed >= duration / 2 and rec._ws:
                print("Forcing one disconnect to test recovery...")
                rec.forced_at = time.monotonic()
                await rec._ws.close()
            if elapsed >= next_print:
                print(f"{int(elapsed // 60)} min: quotes={dict(rec.count)} disconnects={rec.disconnects}")
                next_print += 60
    except asyncio.CancelledError:
        print("Interrupted: writing partial report")

    ran = time.monotonic() - start
    for s in chosen:  # include silence at the end
        rec.gap[s] = max(rec.gap[s], time.monotonic() - rec.seen[s])
    reconnects = rec.reconnection_count
    await rec.stop()

    sampled = stats(rec.sampled)
    checks = {
        "ran_full_duration": ran >= duration,
        "both_symbols_quoted": len(chosen) == 2 and all(rec.count[s] for s in chosen),
        "subscription_acknowledged": probe_acks + rec.acks > 0,
        "heartbeats_received": rec.heartbeats > 0,
        "recovered_with_fresh_quote": rec.recovery is not None,
        "no_invalid_updates": not rec.invalid,
        "max_gap_within_15s": max(rec.gap.values()) <= 15,
        "sampled_p95_age_within_8s": bool(sampled) and sampled["p95"] <= 8,
    }
    verdict = "PASS" if all(checks.values()) else "PARTIAL" if rec.ages else "FAIL"
    report = {
        "verdict": verdict, "failed_checks": [k for k, ok in checks.items() if not ok],
        "started_utc": started_utc.isoformat(), "duration_seconds": round(ran, 1),
        "symbols": chosen, "received": dict(rec.count), "distinct_updates": dict(rec.distinct),
        "duplicates": dict(rec.duplicate), "older_lts": dict(rec.older), "invalid": dict(rec.invalid),
        "quote_age_at_receive_s": stats(rec.ages), "quote_age_sampled_each_second_s": sampled,
        "percent_of_samples_older_than_8s": round(
            100 * sum(a > 8 for a in rec.sampled) / len(rec.sampled), 2) if rec.sampled else None,
        "max_observation_gap_s": {s: round(g, 3) for s, g in rec.gap.items()},
        "heartbeats": rec.heartbeats, "acks_probe": probe_acks, "acks_soak": rec.acks,
        "disconnects_total": rec.disconnects, "forced_disconnects": int(rec.forced_at is not None),
        "reconnects": reconnects,
        "recovery_seconds": None if rec.recovery is None else round(rec.recovery, 3),
        "timestamp_basis": "lts, microseconds",
    }
    out = json.dumps(report, indent=2)
    Path("soak_report.json").write_text(out, encoding="utf-8")
    print(out)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--minutes", type=float, default=30)
    p.add_argument("--probe", type=float, default=30)
    p.add_argument("--symbols", nargs="+")
    asyncio.run(main(p.parse_args()))
