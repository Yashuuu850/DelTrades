# Phase 3 implementation status

## Phase 3C integration update (25 Dec 2026)

**Overall: PARTIAL.** This section supersedes the earlier 3C integration notes and the 3B.2 PARTIAL status below.

Phase 3B.2 soak (run by the owner on 25 Dec 2026): PASS. 30 minutes on P-BTC-50200-261226 and P-BTC-50600-261226; quote age p95 1.16 s, max 7.28 s; max gap 1.95 s; no invalid updates; one forced reconnect recovered. Recovery time was not reliably measured.

1. **Valuation integration: PASS (mocked tests).** `exit_valuation_adapter.py` connects trade records, public product data and the quote store. Endpoints: `GET /api/valuations`, `GET /api/trades/{id}/valuation`.
2. **Position reconciliation: PARTIAL.** A `PositionProvider` interface exists, but no authenticated provider is installed. Live valuation reports `exchange_position_unverified`. Platform-record estimates are labelled and never usable for exit decisions.
3. **Fee completeness: PARTIAL.** The execution engine stores no complete entry fee total, so net P&L stays unknown for its records. Reported commissions are shown separately. Liquidation fees are estimates from live product rates using the existing `estimate_cost` formula (which assumes 18% GST).
4. **Quote integration: PASS (mocked tests).** Fresh L1 bid/ask with sizes and a live, operational market are required. L2 depth is not connected, so quantity above the best-bid size is reported as residual.
5. **Tests:** full backend suite, 73 passed (12 new). Not verified against the live API.
6. **Files changed:** `app/services/exit_valuation_adapter.py` (new), `tests/test_exit_valuation_adapter.py` (new), `app/services/statistical_exit_valuation.py` (public alias), `app/main.py` (two GET endpoints), this report.
7. **Remaining blockers:** authorized read-only position provider; complete entry fees from fill records; contract multiplier is read live, not persisted at entry; records in urgent/closing states have no quote subscription, so they cannot be valued; L2 depth.

## Phase 3B.2 — feed reliability and lifecycle

**Status: PARTIAL.** Commit-driven lifecycle hooks schedule candidate updates after committed `TradeRecord` changes, keep shared symbols subscribed until the last open record closes, and do not wait on WebSocket I/O in entry/close code. Local trade state is not verified exchange exposure.

Previous public sample (18 seconds): 169 messages, 0.101-second mean local receive interval, 2.506-second maximum positive `lts` interval, 140 unchanged-book republishes, zero parser-invalid messages, and 4.799–7.229-second exchange quote age. The 8-second limit was met with little headroom.

This task reused the publicly discovered `C-BTC-58000-251226` symbol for two minutes. It connected, acknowledged the subscription, received 25 heartbeats, and reconnected/resubscribed after a controlled client disconnect. It received zero `ob_l1` messages, so this run yielded no new quote-age, update-gap, duplicate, or stale-update measurements. The required 30-minute soak and full failure/delayed-ack stress matrix remain incomplete.

## Phase 3C — statistical exit valuation

**Correctness: PASS (standalone, unit-tested).** `statistical_exit_valuation.py` uses existing freshness, spread, and leg valuation helpers. It uses bid prices, rejects stale/crossed/malformed quotes, values displayed depth, reports partially executable quantity and residual, and withholds net P&L when fees are unknown.

**Integration readiness: PARTIAL.** The service interface is `value_position(PositionValuationInput, now, max_quote_age_seconds)`. An adapter must supply a current exchange-reconciled position snapshot, per-leg quantities and entry fills, product `contract_value` multipliers, fee amounts attributable to remaining quantity, and L1/L2 bid depth. `TradeRecord.call_entry_reconciled_quantity` and its put counterpart are entry-time snapshots, not current quantities. Per-leg filled quantities and average fill prices are persisted from order responses, but individual fill records/timestamps and complete fee totals are not. Contract multipliers are used from product data in execution but are not persisted in `TradeRecord`. Current quote storage supplies only L1 depth; L2 is not wired to this service. Until the adapter supplies verified current position state and required fee/depth inputs, valuation must not be treated as actionable.

## Phases 3D–3L

**Status: NOT STARTED.** No observation-feature pipeline, decision/confirmation system, dataset, model, paper-trading integration, backtest, or live-readiness audit is implemented in this increment. Historical option observations and labels are not established; ML and backtesting readiness cannot be claimed.

## Safety and regression

No order code, close workflow, contract selector, frontend, or database schema was changed. The public smoke test used no credentials or authenticated endpoint. Automated tests use mocked WebSockets.

Latest complete backend test command:

```text
py -m unittest discover -s tests
```

Latest run: **61 passed**. The targeted valuation module had **7 passed**.
