import asyncio
import json
import unittest
from unittest.mock import patch

from app.services.market_stream import BASE_CHANNELS, MarketStream


class FakeWebSocket:
    def __init__(self):
        self.sent = []
        self.incoming = asyncio.Queue()

    async def send(self, value):
        self.sent.append(json.loads(value))

    async def recv(self):
        value = await self.incoming.get()
        if isinstance(value, Exception):
            raise value
        return value

    async def feed(self, message):
        await self.incoming.put(json.dumps(message))

    async def feed_raw(self, raw):
        await self.incoming.put(raw)

    async def disconnect(self):
        await self.incoming.put(ConnectionError("test disconnect"))


class FakeContext:
    def __init__(self, ws):
        self.ws = ws

    async def __aenter__(self):
        return self.ws

    async def __aexit__(self, *_):
        return False


async def wait_until(predicate, timeout=1):
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition was not reached")


class MarketStreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ws = FakeWebSocket()
        self.connect_calls = []

        def connect(*args, **kwargs):
            self.connect_calls.append((args, kwargs))
            return FakeContext(self.ws)

        self.connect_patch = patch("app.services.market_stream.websockets.connect", side_effect=connect)
        self.connect_patch.start()
        self.stream = MarketStream()
        await self.stream.start()
        await wait_until(lambda: self.stream.status == "connected" and bool(self.ws.sent))

    async def asyncTearDown(self):
        await self.stream.stop()
        self.connect_patch.stop()

    def first_subscribe(self):
        return next(item for item in self.ws.sent if item.get("type") == "subscribe")

    async def test_initial_connection_preserves_all_btc_subscriptions(self):
        await asyncio.gather(self.stream.start(), self.stream.start())
        channels = self.first_subscribe()["payload"]["channels"]
        self.assertEqual(len(self.connect_calls), 1)
        self.assertEqual(channels, BASE_CHANNELS)
        self.assertIn({"type": "enable_heartbeat"}, self.ws.sent)
        self.assertEqual(self.connect_calls[0][0][0], "wss://public-socket.india.delta.exchange")

    async def test_dynamic_subscribe_ack_unsubscribe_and_duplicate_prevention(self):
        symbol = "C-BTC-100000-261231"
        await self.stream.subscribe_options(symbol)
        await self.stream.subscribe_options(symbol)
        dynamic = [x for x in self.ws.sent if x.get("type") == "subscribe" and
                   any(c.get("name") == "ob_l1" for c in x.get("payload", {}).get("channels", []))]
        self.assertEqual(len(dynamic), 1)
        self.assertEqual(dynamic[0]["payload"]["channels"][0]["symbols"], [symbol])
        await self.ws.feed({"type": "subscriptions", "channels": [{"name": "ob_l1", "symbols": [symbol]}]})
        await wait_until(lambda: symbol in self.stream.status_snapshot()["acknowledged_subscriptions"])
        self.assertEqual(await self.stream.unsubscribe_options(symbol), [symbol])
        self.assertEqual(self.ws.sent[-1]["type"], "unsubscribe")

    async def test_multiple_symbols_subscribed_as_exact_symbols(self):
        symbols = {"C-BTC-100000-261231", "P-BTC-100000-261231"}
        await self.stream.subscribe_options(symbols)
        message = self.ws.sent[-1]
        self.assertEqual(message["payload"]["channels"], [{"name": "ob_l1", "symbols": sorted(symbols)}])
        self.assertEqual(self.stream.status_snapshot()["active_candidate_subscriptions"], sorted(symbols))

    async def test_quote_message_routes_to_store_without_blocking_btc_broadcast(self):
        queue = await self.stream.subscribe()
        from datetime import datetime, timezone
        await self.ws.feed({"type": "ticker", "sy": "BTCUSD", "ts": 1})
        self.assertEqual((await asyncio.wait_for(queue.get(), 1))["type"], "ticker")
        stamp = int(datetime.now(timezone.utc).timestamp() * 1_000_000)
        event = {"type": "ob_l1", "sy": "C-BTC-100000-261231", "bp": 10, "bs": 2,
                 "ap": 11, "as": 3, "lts": stamp, "ts": stamp}
        await self.stream.subscribe_options(event["sy"])
        await self.ws.feed(event)
        delivered = await asyncio.wait_for(queue.get(), 1)
        self.assertEqual(delivered["type"], "ob_l1")
        self.assertTrue(self.stream.quote_store.status(event["sy"])["valid"])
        self.stream.unsubscribe(queue)

    async def test_acknowledgement_state_and_malformed_messages(self):
        await self.ws.feed_raw("{")
        await self.ws.feed({"type": "subscriptions", "channels": [
            {"name": "ticker", "symbols": ["BTCUSD"]},
            {"name": "spot_price", "symbols": [".DEXBTUSD"]},
            {"name": "candlestick_1m", "symbols": ["BTCUSD"]},
        ]})
        await wait_until(lambda: self.stream.status_snapshot()["base_subscription_acknowledged"])
        self.assertGreaterEqual(self.stream.reconnection_count, 0)

    async def test_reconnection_resubscribes_and_invalidates_old_quotes(self):
        symbol = "C-BTC-100000-261231"
        await self.stream.subscribe_options(symbol)
        from datetime import datetime, timezone
        stamp = int(datetime.now(timezone.utc).timestamp() * 1_000_000)
        await self.ws.feed({"type": "ob_l1", "sy": symbol, "bp": 10, "bs": 2, "ap": 11, "as": 3,
                            "lts": stamp, "ts": stamp})
        await wait_until(lambda: self.stream.quote_store.status(symbol)["valid"])
        await self.ws.disconnect()
        await wait_until(lambda: self.stream.status == "connected" and self.stream.reconnection_count >= 1, timeout=2)
        self.assertFalse(self.stream.quote_store.status(symbol)["valid"])
        initial = [x for x in self.ws.sent if x.get("type") == "subscribe"][-1]
        option_channels = [c for c in initial["payload"]["channels"] if c["name"] == "ob_l1"]
        self.assertEqual(option_channels[0]["symbols"], [symbol])

    async def test_graceful_shutdown_cancels_task(self):
        task = self.stream.task
        await self.stream.stop()
        self.assertTrue(task.done())
        self.assertIsNone(self.stream.task)
        self.assertEqual(self.stream.status, "disconnected")

    async def test_concurrent_subscription_changes_remain_consistent(self):
        symbols = [f"C-BTC-{i}-261231" for i in range(10)]
        await asyncio.gather(*(self.stream.subscribe_options(s) for s in symbols))
        self.assertEqual(self.stream.status_snapshot()["active_candidate_subscriptions"], sorted(symbols))
        await asyncio.gather(*(self.stream.unsubscribe_options(s) for s in symbols))
        self.assertEqual(self.stream.status_snapshot()["active_candidate_subscriptions"], [])

    async def test_trade_candidate_reference_counts_shared_symbols(self):
        call = "C-BTC-100000-261231"
        put_a = "P-BTC-100000-261231"
        put_b = "P-BTC-99000-261231"
        await self.stream.apply_trade_candidate(1, "open", call, put_a)
        await self.stream.apply_trade_candidate(2, "open", call, put_b)
        self.assertEqual(set(self.stream.status_snapshot()["active_candidate_subscriptions"]), {call, put_a, put_b})
        await self.stream.apply_trade_candidate(1, "closed", call, put_a)
        self.assertEqual(set(self.stream.status_snapshot()["active_candidate_subscriptions"]), {call, put_b})
        await self.stream.apply_trade_candidate(2, "closed", call, put_b)
        self.assertEqual(self.stream.status_snapshot()["active_candidate_subscriptions"], [])


if __name__ == "__main__":
    unittest.main()
