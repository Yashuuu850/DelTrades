"""Existing BTC public stream, extended with read-only option ob_l1 quotes."""

import asyncio
import json
import logging
import random
import time
from typing import Any

import websockets

from app.config import settings
from app.services.delta_rest import delta
from app.services.option_quote_store import OptionQuoteStore

log = logging.getLogger(__name__)
PUBLIC_WS = settings.public_websocket_url
BASE_CHANNELS = [
    {"name": "ticker", "symbols": ["BTCUSD"]},
    {"name": "spot_price", "symbols": [".DEXBTUSD"]},
    {"name": "candlestick_1m", "symbols": ["BTCUSD"]},
]


class MarketStream:
    def __init__(self, quote_store: OptionQuoteStore | None = None):
        self.clients: set[asyncio.Queue] = set()
        self.status = "disconnected"
        self.task: asyncio.Task | None = None
        self.quote_store = quote_store or OptionQuoteStore()
        self._ws = None
        self._lifecycle_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._desired_lock = asyncio.Lock()
        self._desired_option_symbols: set[str] = set()
        self._acknowledged_option_symbols: set[str] = set()
        self._subscription_acknowledged = False
        self.reconnection_count = 0
        self.last_error: str | None = None
        self.candidate_subscription_error: str | None = None
        self._trade_symbols: dict[int, set[str]] = {}
        self._lifecycle_tasks: set[asyncio.Task] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_lifecycle_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop

    def schedule_trade_candidate(self, trade_id: int, state: str | None,
                                 call_symbol: str | None, put_symbol: str | None):
        """Schedule DB-commit lifecycle updates without awaiting in entry/close code."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(self._create_lifecycle_task, trade_id, state, call_symbol, put_symbol)

    def _create_lifecycle_task(self, trade_id: int, state: str | None,
                               call_symbol: str | None, put_symbol: str | None):
        task = asyncio.create_task(
            self.apply_trade_candidate(trade_id, state, call_symbol, put_symbol),
            name=f"option-candidate-trade-{trade_id}",
        )
        self._lifecycle_tasks.add(task)
        task.add_done_callback(self._lifecycle_task_done)

    def _lifecycle_task_done(self, task: asyncio.Task):
        self._lifecycle_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error:
            self.candidate_subscription_error = f"{error.__class__.__name__}: {error}"
            log.warning("Option candidate subscription update failed (%s)", error.__class__.__name__)

    async def apply_trade_candidate(self, trade_id: int, state: str | None,
                                    call_symbol: str | None, put_symbol: str | None):
        """Reference-count symbols across open platform records, without position claims."""
        async with self._desired_lock:
            before = set(self._desired_option_symbols)
            previous_trade_symbols = self._trade_symbols.get(trade_id)
            symbols = {s for s in (call_symbol, put_symbol) if isinstance(s, str) and s.strip()}
            if state == "open" and symbols:
                self._trade_symbols[trade_id] = {s.strip() for s in symbols}
            else:
                self._trade_symbols.pop(trade_id, None)
            after = set().union(*self._trade_symbols.values()) if self._trade_symbols else set()
            if len(after) > settings.option_max_managed_subscriptions:
                self.candidate_subscription_error = "Configured maximum option subscription count exceeded"
                # Keep previous desired subscriptions intact; retry after state changes.
                if previous_trade_symbols is None:
                    self._trade_symbols.pop(trade_id, None)
                else:
                    self._trade_symbols[trade_id] = previous_trade_symbols
                raise ValueError(self.candidate_subscription_error)
            self._desired_option_symbols = after
            added, removed = after - before, before - after
            self._acknowledged_option_symbols.difference_update(added | removed)
            for symbol in removed:
                self.quote_store.remove(symbol)
            self.candidate_subscription_error = None
            if added:
                await self._send_option_subscription("subscribe", sorted(added))
            if removed:
                await self._send_option_subscription("unsubscribe", sorted(removed))

    async def start(self):
        async with self._lifecycle_lock:
            if not self.task or self.task.done():
                self.task = asyncio.create_task(self._run(), name="delta-public-market-stream")

    async def stop(self):
        async with self._lifecycle_lock:
            if self._lifecycle_tasks:
                await asyncio.gather(*tuple(self._lifecycle_tasks), return_exceptions=True)
            task = self.task
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.task = None
            self._ws = None
            self.status = "disconnected"

    async def subscribe(self):
        queue: asyncio.Queue = asyncio.Queue(maxsize=100)
        self.clients.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue):
        self.clients.discard(queue)

    async def publish(self, event: dict):
        # Keep the existing bounded, drop-oldest browser broadcast behavior.
        for queue in list(self.clients):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(event)

    async def subscribe_options(self, symbols: str | list[str] | set[str]) -> list[str]:
        requested = {symbols} if isinstance(symbols, str) else set(symbols)
        if any(not isinstance(s, str) or not s.strip() or len(s) > 64 for s in requested):
            raise ValueError("Option subscriptions require non-empty exact product symbols")
        requested = {s.strip() for s in requested}
        async with self._desired_lock:
            new = requested - self._desired_option_symbols
            if len(self._desired_option_symbols | requested) > settings.option_max_managed_subscriptions:
                raise ValueError("Configured maximum option subscription count exceeded")
            self._desired_option_symbols.update(requested)
            self.candidate_subscription_error = None
            for symbol in requested:
                self._acknowledged_option_symbols.discard(symbol)
            if new:
                await self._send_option_subscription("subscribe", sorted(new))
        return sorted(requested)

    async def unsubscribe_options(self, symbols: str | list[str] | set[str]) -> list[str]:
        requested = {symbols} if isinstance(symbols, str) else set(symbols)
        async with self._desired_lock:
            removed = requested & self._desired_option_symbols
            self._desired_option_symbols.difference_update(removed)
            self._acknowledged_option_symbols.difference_update(removed)
            for symbol in removed:
                self.quote_store.remove(symbol)
            if removed:
                await self._send_option_subscription("unsubscribe", sorted(removed))
        return sorted(removed)

    async def _send_option_subscription(self, action: str, symbols: list[str]):
        async with self._state_lock:
            ws = self._ws
            if ws is not None and self.status == "connected":
                try:
                    await ws.send(json.dumps({"type": action, "payload": {
                        "channels": [{"name": "ob_l1", "symbols": symbols}],
                    }}))
                except Exception:
                    try:
                        await ws.close()
                    except Exception:
                        pass
                    raise

    async def _connect_and_subscribe(self, ws):
        # Hold the desired-symbol lock across connection publication and the
        # initial subscribe frame. Concurrent lifecycle updates then either
        # enter that frame or send once immediately after it.
        async with self._desired_lock:
            async with self._state_lock:
                self._ws = ws
                self.status = "connected"
            channels = list(BASE_CHANNELS)
            if self._desired_option_symbols:
                channels.append({"name": "ob_l1", "symbols": sorted(self._desired_option_symbols)})
                self._acknowledged_option_symbols.clear()
            self._subscription_acknowledged = False
            await ws.send(json.dumps({"type": "subscribe", "payload": {"channels": channels}}))
            # Delta documents application heartbeat messages; this is a public
            # WebSocket control message and does not invoke the REST deadman API.
            await ws.send(json.dumps({"type": "enable_heartbeat"}))

    async def _handle_ack(self, message: dict[str, Any]):
        if message.get("type") != "subscriptions":
            return
        channels = message.get("channels")
        if not isinstance(channels, list):
            return
        names = set()
        acked = set()
        for channel in channels:
            if not isinstance(channel, dict):
                continue
            name = channel.get("name")
            if isinstance(name, str):
                names.add(name)
            values = channel.get("symbols", [])
            if isinstance(values, list):
                acked.update(x for x in values if isinstance(x, str))
        if set(x["name"] for x in BASE_CHANNELS).issubset(names):
            self._subscription_acknowledged = True
        self._acknowledged_option_symbols.update(acked & self._desired_option_symbols)

    async def _run(self):
        delay = settings.option_ws_reconnect_initial_seconds
        connected_once = False
        while True:
            try:
                async with websockets.connect(PUBLIC_WS, ping_interval=25, ping_timeout=10) as ws:
                    if connected_once:
                        self.reconnection_count += 1
                    connected_once = True
                    self.last_error = None
                    delay = settings.option_ws_reconnect_initial_seconds
                    self.quote_store.invalidate()
                    await self._connect_and_subscribe(ws)
                    await self.publish({"type": "connection", "status": self.status})
                    heartbeat_deadline = time.monotonic() + 35
                    while True:
                        # Data messages do not extend Delta's 35s heartbeat
                        # deadline; otherwise quote traffic could mask a dead
                        # heartbeat path.
                        remaining = heartbeat_deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("Delta application heartbeat timed out")
                        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                        try:
                            message = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            log.warning("Ignoring malformed Delta public WebSocket JSON")
                            continue
                        if not isinstance(message, dict):
                            log.warning("Ignoring non-object Delta public WebSocket message")
                            continue
                        if message.get("type") == "heartbeat":
                            heartbeat_deadline = time.monotonic() + 35
                        await self._handle_ack(message)
                        if message.get("type") == "ob_l1" and message.get("sy") in self._desired_option_symbols:
                            accepted, reason = self.quote_store.ingest(message)
                            if not accepted:
                                log.debug("Rejected option quote for %s (%s)", message.get("sy", "unknown"), reason)
                        # Preserve existing browser event fan-out for received data.
                        await self.publish(message)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                async with self._state_lock:
                    self.status = "disconnected"
                    self._ws = None
                self._subscription_acknowledged = False
                self._acknowledged_option_symbols.clear()
                self.quote_store.invalidate()
                self.last_error = exc.__class__.__name__
                log.warning("Delta public WebSocket disconnected (%s)", self.last_error)
                await self.publish({"type": "connection", "status": self.status})
                pause = min(delay, settings.option_ws_reconnect_max_seconds)
                await asyncio.sleep(pause * random.uniform(0.9, 1.1))
                delay = min(delay * 2, settings.option_ws_reconnect_max_seconds)

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "connection_status": self.status,
            "active_candidate_subscriptions": sorted(self._desired_option_symbols),
            "acknowledged_subscriptions": sorted(self._acknowledged_option_symbols),
            "base_subscription_acknowledged": self._subscription_acknowledged,
            "reconnection_count": self.reconnection_count,
            "last_error": self.last_error,
            "candidate_subscription_error": self.candidate_subscription_error,
            "rest_fallback_enabled": False,
            "maximum_candidate_subscriptions": settings.option_max_managed_subscriptions,
            "quote_max_age_seconds": settings.option_quote_max_age_seconds,
            "quote_max_observation_gap_seconds": settings.option_quote_max_observation_gap_seconds,
        }

    def quote_snapshot(self) -> list[dict[str, Any]]:
        return self.quote_store.snapshot(self._desired_option_symbols)


market_stream = MarketStream()
