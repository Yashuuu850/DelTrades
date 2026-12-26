# Delta BTC Options Terminal

Real Delta Exchange India market data dashboard and staged backend foundation for BTC option straddle workflows. The workspace was empty when implementation began, so this repository now provides a new React/Vite frontend and FastAPI backend.

## Current implementation

- Live public BTC ticker, BTC options tickers, product metadata and historical candles from Delta's India production API.
- Delta public WebSocket connection for ticker, BTC index spot and 1-minute candles, with reconnect and a visible connection state.
- Same-strike, same-expiry call/put candidate matching using current bid/ask quotes, spread and maximum combined quoted premium.
- Optional private account reads for wallet balances, BTC positions and open option orders. API keys stay in backend environment variables.
- SQLite persistence for strategy settings and trade records.
- React dashboard with persistent light and dark themes, live market charts, connection health, option chain, and candidate straddle panel.

## Real order controls and wallet funds

The dashboard now supports manually confirmed BTC long-straddle BUY orders and reduce-only SELL-to-close orders. The order budget is capped at **$3 total premium for both legs**, with integer contract quantity calculated from each live product's contract value, current ask, product fee rates, and an 18% India fee tax estimate. It checks the Delta USD available balance before submission. Actual fill prices and commissions are stored for realised P&L after a confirmed close.

The app uses money already available in the Delta USD wallet. Deposits and withdrawals are not initiated by this app; fund the exchange wallet through Delta's account interface.

Real orders remain locked until both conditions are met: `LIVE_TRADING_ENABLED=true` in `backend/.env`, and the dashboard's **Enable live trading** action is confirmed. Each buy and close also requires a separate browser confirmation. The default is `false`; backend restart disarms live trading. The two legs are IOC limit orders and are not atomic. If fills differ, the backend submits reduce-only recovery for the excess; if that recovery cannot be confirmed, it raises an urgent recovery state. Do not arm trading until credentials and wallet funds are verified.

This is manually triggered execution; the configured strategy does not run an unattended signal loop. Private WebSocket account updates, automated exit targets/stops, full exchange-fill reconciliation, and automatic position monitoring remain future work. The USD cost preview uses live contract values and product fee fields, but Delta remains authoritative for final fees and fills.

## Requirements

- Python 3.10+
- Node.js 20+
- No paid data/API subscription. Exchange fees still apply to trades.

## Run locally

In PowerShell, from this project root:

```powershell
cd backend
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --reload
```

In a second terminal:

```powershell
cd frontend
npm install
npm run dev
```

Open the Vite URL, normally `http://localhost:5173`. The backend is at `http://localhost:8000`; `/docs` exposes the local API schema.

## Paper observation deployment

Run the backend as one process so only one paper-exit monitor loop is active:

```powershell
cd backend
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

Keep the deployment at one backend worker and one backend replica. The monitor and its live status are process-local; paper signals and fills remain in the database. The Analytics section shows monitor cycle timestamps in UTC, cycle count, last error, and market feed status. Dashboard polling only reads these values.

## Delta Production and Demo accounts

Choose the account environment in `backend/.env` with `DELTA_ENVIRONMENT=production` or `DELTA_ENVIRONMENT=demo`. Production is the default. Restart the backend after changing the environment or credentials.

For Demo, add the read-only API credentials created in your Delta Demo account:

```dotenv
DELTA_ENVIRONMENT=demo
DELTA_DEMO_API_KEY=your_demo_api_key
DELTA_DEMO_API_SECRET=your_demo_api_secret
LIVE_TRADING_ENABLED=false
```

Demo always uses `https://cdn-ind.testnet.deltaex.org` and `wss://socket-ind-pub.testnet.deltaex.org`. Demo credentials are selected only in Demo mode; missing Demo credentials produce an error and never fall back to Production credentials. Demo order submission is blocked by the backend, even if `LIVE_TRADING_ENABLED=true` is set accidentally. This integration reads balances, positions, open orders, and recent fills through REST. The Demo private WebSocket address is displayed as configuration information; private account updates currently use REST polling.

Production keeps using `DELTA_API_KEY`, `DELTA_API_SECRET`, and `DELTA_BASE_URL` as before. Do not put credentials in frontend files or commit `backend/.env`.

To verify Demo, check `http://localhost:8000/api/health` for `delta_environment: "demo"`, the Demo REST/public WebSocket endpoints, `read_only_mode: true`, and `credentials_configured: true`. Then open the dashboard and confirm the Connection status shows Demo and Private account access is READY. `http://localhost:8000/api/account` returns balances, positions, orders, fills, and per-request errors; successful empty arrays mean the request worked but the account has no records of that type. The health response never includes API keys or secrets. The Demo option-market catalog may differ from Production.

For Production manual orders, keep using the existing Production credentials and `LIVE_TRADING_ENABLED` setting. Automated statistical exits remain paper-only in both environments.

## Verify real data

- Backend health: `http://localhost:8000/api/health`
- BTC ticker: `http://localhost:8000/api/market/btc`
- Options: `http://localhost:8000/api/market/options`
- BTC candles: `http://localhost:8000/api/market/candles?symbol=BTCUSD&resolution=1m`
- Browser WebSocket: `ws://localhost:8000/api/stream`

These routes proxy Delta's production responses. If Delta is unreachable or returns an error, the dashboard shows an error; it does not generate replacement prices or fills.

## API references checked

Implementation references the official [Delta Exchange API documentation](https://docs.delta.exchange/): India production REST `https://api.india.delta.exchange`, filtered `/v2/tickers` for options, `/v2/history/candles`, `/v2/l2orderbook/{symbol}`, HMAC-SHA256 private request signing, and public socket `wss://public-socket.india.delta.exchange`. Delta documents option symbol form `C-BTC-{strike}-{ddmmyy}` / `P-BTC-{strike}-{ddmmyy}` and compact WebSocket ticker/candle messages.
