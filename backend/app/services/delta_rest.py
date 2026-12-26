import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from app.config import settings


class DeltaAPIError(RuntimeError):
    def __init__(self, message: str, outcome_unknown: bool = False):
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


class DeltaREST:
    def __init__(self, config=settings):
        self.settings = config
        self.base_url = config.rest_base_url

    def signature(self, method: str, timestamp: str, path: str, query: str = "", body: str = "") -> str:
        message = f"{method.upper()}{timestamp}{path}{query}{body}".encode()
        return hmac.new(self.settings.active_api_secret.encode(), message, hashlib.sha256).hexdigest()

    async def request(self, method: str, path: str, params: dict | None = None,
                      payload: dict | None = None, private: bool = False) -> Any:
        params = params or {}
        body = json.dumps(payload, separators=(",", ":")) if payload is not None else ""
        # Delta documents comma-separated filters literally (e.g. call_options,put_options).
        query = f"?{urlencode(params, safe=',')}" if params else ""
        headers = {"Accept": "application/json", "User-Agent": "btc-straddle-terminal/0.1"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if private:
            if not self.settings.active_credentials_configured:
                raise DeltaAPIError(
                    f"Delta {self.settings.delta_environment} API credentials are not configured"
                )
        if self.settings.delta_environment == "demo" and method.upper() != "GET":
            raise DeltaAPIError("Order submission is disabled in Demo read-only mode")
        if private:
            timestamp = str(int(time.time()))
            headers.update({
                "api-key": self.settings.active_api_key,
                "timestamp": timestamp,
                "signature": self.signature(method, timestamp, path, query, body),
            })
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                response = await client.request(
                    method, f"{self.settings.rest_base_url}{path}{query}", headers=headers,
                    content=body if payload is not None else None,
                )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            message = "Delta rate limit reached" if status == 429 else f"Delta API returned HTTP {status}"
            raise DeltaAPIError(message) from exc
        except (httpx.HTTPError, ValueError) as exc:
            unknown = method.upper() in {"POST", "PUT", "DELETE"}
            root_cause = exc
            while root_cause.__cause__ is not None:
                root_cause = root_cause.__cause__
            detail = str(root_cause).strip() or repr(root_cause)
            reason = f": {detail}" if detail else ""
            raise DeltaAPIError(
                f"Delta API connection failed: {exc.__class__.__name__}{reason}",
                outcome_unknown=unknown,
            ) from exc
        if isinstance(data, dict) and data.get("success") is False:
            error = data.get("error", {})
            raise DeltaAPIError(f"Delta API error: {error.get('code', 'request_failed')}")
        return data

    async def products(self, params: dict | None = None):
        return await self.request("GET", "/v2/products", params)

    async def product(self, symbol: str):
        return await self.request("GET", f"/v2/products/{symbol}")

    async def option_chain(self, expiry: str | None = None):
        params = {"contract_types": "call_options,put_options", "underlying_asset_symbols": "BTC"}
        if expiry:
            params["expiry_date"] = expiry
        return await self.request("GET", "/v2/tickers", params)

    async def tickers(self, params: dict | None = None):
        return await self.request("GET", "/v2/tickers", params)

    async def ticker(self, symbol: str):
        return await self.request("GET", f"/v2/tickers/{symbol}")

    async def candles(self, symbol: str, resolution: str, start: int, end: int):
        return await self.request("GET", "/v2/history/candles", {
            "symbol": symbol, "resolution": resolution, "start": start, "end": end,
        })

    async def orderbook(self, symbol: str):
        return await self.request("GET", f"/v2/l2orderbook/{symbol}")

    async def balances(self):
        return await self.request("GET", "/v2/wallet/balances", private=True)

    async def positions(self):
        return await self.request("GET", "/v2/positions", {"underlying_asset_symbol": "BTC"}, private=True)

    async def orders(self):
        return await self.request("GET", "/v2/orders", {"contract_types": "call_options,put_options"}, private=True)

    async def fills(self):
        return await self.request("GET", "/v2/fills", {"contract_types": "call_options,put_options"}, private=True)

    async def place_order(self, payload: dict):
        return await self.request("POST", "/v2/orders", payload=payload, private=True)

    async def order(self, order_id: int):
        return await self.request("GET", f"/v2/orders/{order_id}", private=True)

    async def order_by_client_id(self, client_order_id: str):
        return await self.request("GET", f"/v2/orders/client_order_id/{client_order_id}", private=True)

    async def cancel_order(self, order_id: int):
        return await self.request("DELETE", f"/v2/orders/{order_id}", private=True)


delta = DeltaREST()
