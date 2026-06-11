"""Hyperliquid public WS client for live candle updates."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import websockets

from ..config import settings
from ..events.bus import bus
from ..logging import log
from ..metrics.engine import on_ticker as metrics_on_ticker
from ..models import Candle
from ..persistence import repos
from .hyperliquid_rest import fetch_mid_price, parse_hyperliquid_candle


class HyperliquidWSClient:
    def __init__(self) -> None:
        self._stop = asyncio.Event()
        self.current_candle: Candle | None = None
        self.last_price: float = 0.0
        self.latest_funding = None
        self.latest_funding_total = None
        self.connected: bool = False

    def stop(self) -> None:
        self._stop.set()

    async def _set_mark(self, price: float) -> None:
        if price <= 0:
            return
        self.last_price = price
        await metrics_on_ticker(price)

    async def _seed_mark_from_all_mids(self) -> None:
        try:
            price = await fetch_mid_price()
        except Exception as exc:  # noqa: BLE001
            log.warning("hyperliquid_ws: allMids fallback failed", error=str(exc))
            return
        if price is not None:
            await self._set_mark(price)

    async def _handle_candle(self, data: dict[str, Any]) -> None:
        try:
            candle = parse_hyperliquid_candle(data)
        except (KeyError, ValueError, TypeError) as exc:
            log.warning("hyperliquid_ws: candle parse failed", error=str(exc), data=data)
            return
        await self._set_mark(candle.c)

        if self.current_candle is None or candle.t > self.current_candle.t:
            if self.current_candle is not None:
                async with repos.transaction():
                    await repos.upsert_candle(self.current_candle)
                await bus.publish("candle.update", self.current_candle)
            self.current_candle = candle
            await bus.publish("candle.new", candle)
            return

        if candle.t == self.current_candle.t:
            self.current_candle = candle
            await bus.publish("candle.update", candle)

    async def _run_once(self) -> None:
        url = settings.hyperliquid_ws_url
        coin = settings.market_coin
        interval = settings.candle_interval
        log.info("hyperliquid_ws: connecting", url=url, coin=coin, interval=interval)
        await self._seed_mark_from_all_mids()
        async with websockets.connect(url, ping_interval=15, close_timeout=5) as ws:
            await ws.send(json.dumps({
                "method": "subscribe",
                "subscription": {
                    "type": "candle",
                    "coin": coin,
                    "interval": interval,
                },
            }))
            self.connected = True
            await bus.publish("market_ws.update", True)
            try:
                while not self._stop.is_set():
                    raw = await ws.recv()
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if msg.get("channel") != "candle":
                        continue
                    data = msg.get("data")
                    if isinstance(data, dict):
                        await self._handle_candle(data)
            finally:
                self.connected = False
                await bus.publish("market_ws.update", False)

    async def run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                await self._run_once()
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001
                log.warning("hyperliquid_ws: disconnected; reconnecting", error=str(exc), backoff=backoff)
                self.connected = False
                await bus.publish("market_ws.update", False)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)


ws_client = HyperliquidWSClient()
