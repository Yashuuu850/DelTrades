import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app import main
from app.config import Settings
from app.services.delta_rest import DeltaAPIError, DeltaREST


class FakeResponse:
    def raise_for_status(self):
        pass

    def json(self):
        return {"success": True, "result": []}


class FakeAsyncClient:
    def __init__(self, response):
        self.response = response
        self.request = AsyncMock(return_value=response)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class DeltaEnvironmentTests(unittest.IsolatedAsyncioTestCase):
    def demo_settings(self, **overrides):
        values = {
            "delta_environment": "demo",
            "delta_api_key": "production-key",
            "delta_api_secret": "production-secret",
            "delta_demo_api_key": "demo-key",
            "delta_demo_api_secret": "demo-secret",
        }
        values.update(overrides)
        return Settings(_env_file=None, **values)

    def test_environment_selects_separate_rest_and_websocket_hosts(self):
        production = Settings(_env_file=None)
        demo = self.demo_settings()
        self.assertEqual(production.rest_base_url, "https://api.india.delta.exchange")
        self.assertEqual(production.public_websocket_url, "wss://public-socket.india.delta.exchange")
        self.assertEqual(production.private_websocket_url, "wss://socket.india.delta.exchange")
        self.assertEqual(demo.rest_base_url, "https://cdn-ind.testnet.deltaex.org")
        self.assertEqual(demo.public_websocket_url, "wss://socket-ind-pub.testnet.deltaex.org")
        self.assertEqual(demo.private_websocket_url, "wss://socket-ind.testnet.deltaex.org")

    async def test_demo_private_read_uses_only_demo_credentials_and_host(self):
        client = FakeAsyncClient(FakeResponse())
        api = DeltaREST(self.demo_settings())
        with patch("app.services.delta_rest.httpx.AsyncClient", return_value=client):
            await api.balances()
        args, kwargs = client.request.await_args
        self.assertEqual(args[0], "GET")
        self.assertEqual(args[1], "https://cdn-ind.testnet.deltaex.org/v2/wallet/balances")
        self.assertEqual(kwargs["headers"]["api-key"], "demo-key")
        self.assertNotIn("production-key", str(kwargs["headers"]))

    async def test_demo_missing_credentials_never_falls_back_to_production(self):
        api = DeltaREST(self.demo_settings(delta_demo_api_key="", delta_demo_api_secret=""))
        with patch("app.services.delta_rest.httpx.AsyncClient") as client:
            with self.assertRaisesRegex(DeltaAPIError, "demo API credentials are not configured"):
                await api.balances()
        client.assert_not_called()

    async def test_demo_write_requests_are_blocked_before_network(self):
        api = DeltaREST(self.demo_settings())
        with patch("app.services.delta_rest.httpx.AsyncClient") as client:
            with self.assertRaisesRegex(DeltaAPIError, "Demo read-only mode"):
                await api.place_order({"size": 1})
        client.assert_not_called()

    async def test_demo_fills_use_read_only_fills_endpoint(self):
        client = FakeAsyncClient(FakeResponse())
        api = DeltaREST(self.demo_settings())
        with patch("app.services.delta_rest.httpx.AsyncClient", return_value=client):
            await api.fills()
        args, kwargs = client.request.await_args
        self.assertEqual(args[1], "https://cdn-ind.testnet.deltaex.org/v2/fills?contract_types=call_options,put_options")
        self.assertEqual(kwargs["headers"]["api-key"], "demo-key")

    def test_production_legacy_rest_override_is_preserved(self):
        config = Settings(_env_file=None, delta_base_url="https://private-production.example",
                          live_trading_enabled=True, delta_api_key="production-key",
                          delta_api_secret="production-secret")
        self.assertEqual(DeltaREST(config).base_url, "https://private-production.example")
        self.assertEqual(config.active_api_key, "production-key")
        self.assertTrue(config.order_submission_enabled)

    async def test_account_api_returns_read_only_fills_with_other_account_data(self):
        response = {"result": [{"id": "fill-1"}]}
        with (patch.object(main.delta, "balances", new=AsyncMock(return_value=response)),
              patch.object(main.delta, "positions", new=AsyncMock(return_value=response)),
              patch.object(main.delta, "orders", new=AsyncMock(return_value=response)),
              patch.object(main.delta, "fills", new=AsyncMock(return_value=response))):
            result = await main.account()
        self.assertEqual(result["fills"], [{"id": "fill-1"}])
        self.assertEqual(result["orders"], [{"id": "fill-1"}])

    def test_health_reports_demo_environment_without_credentials(self):
        config = self.demo_settings()
        with patch("app.main.settings", config):
            result = main.health()
        self.assertEqual(result["delta_environment"], "demo")
        self.assertEqual(result["rest_endpoint"], "https://cdn-ind.testnet.deltaex.org")
        self.assertEqual(result["public_websocket_endpoint"], "wss://socket-ind-pub.testnet.deltaex.org")
        self.assertEqual(result["private_websocket_endpoint"], "wss://socket-ind.testnet.deltaex.org")
        self.assertTrue(result["credentials_configured"])
        self.assertTrue(result["read_only_mode"])
        self.assertNotIn("demo-key", str(result))
        self.assertNotIn("demo-secret", str(result))

    async def test_demo_manual_order_routes_reject_without_exchange_calls(self):
        buy = main.BuyStraddleRequest(call_symbol="C", put_symbol="P", confirmation="BUY C + P")
        close = main.CloseStraddleRequest(call_symbol="C", put_symbol="P", confirmation="CLOSE C + P")
        with (patch("app.main.settings", self.demo_settings(live_trading_enabled=True)),
              patch.object(main.delta, "place_order", new=AsyncMock()) as place_order,
              patch("app.main.live_trading_armed", True)):
            with self.assertRaises(HTTPException) as armed:
                main.arm_live_trading({"confirmation": "ENABLE LIVE TRADING"})
            with self.assertRaises(HTTPException) as buying:
                await main.execute_buy_straddle(buy, None)
            with self.assertRaises(HTTPException) as closing:
                await main.execute_close_straddle(close, None)
        self.assertIn("read-only", armed.exception.detail)
        self.assertIn("read-only", buying.exception.detail)
        self.assertIn("read-only", closing.exception.detail)
        place_order.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
