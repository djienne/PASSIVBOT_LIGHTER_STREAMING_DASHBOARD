"""Hyperliquid public Info API helpers for candle bootstrap and mark fallback."""

from __future__ import annotations

import time
from typing import Any

import httpx

from ..config import settings
from ..logging import log
from ..models import Candle


def parse_hyperliquid_candle(row: dict[str, Any]) -> Candle:
    return Candle(
        t=int(row["t"]),
        o=float(row["o"]),
        h=float(row["h"]),
        l=float(row["l"]),
        c=float(row["c"]),
        v=float(row.get("v", 0) or 0),
    )


async def fetch_candles(
    *,
    interval: str,
    start_ms: int,
    end_ms: int,
    coin: str | None = None,
) -> list[Candle]:
    market_coin = coin or settings.market_coin
    payload = {
        "type": "candleSnapshot",
        "req": {
            "coin": market_coin,
            "interval": interval,
            "startTime": start_ms,
            "endTime": end_ms,
        },
    }
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(settings.hyperliquid_info_url, json=payload)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, list):
        log.warning("hyperliquid_rest: unexpected candle response", kind=type(data).__name__)
        return []
    candles = []
    for row in data:
        if not isinstance(row, dict):
            continue
        try:
            candles.append(parse_hyperliquid_candle(row))
        except (KeyError, ValueError, TypeError) as exc:
            log.warning("hyperliquid_rest: candle parse failed", error=str(exc), row=row)
    return sorted({c.t: c for c in candles}.values(), key=lambda c: c.t)


async def fetch_candles_1m(*, hours: int = 48, coin: str | None = None) -> list[Candle]:
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - hours * 3_600_000
    candles = await fetch_candles(
        interval=settings.candle_interval,
        start_ms=start_ms,
        end_ms=end_ms,
        coin=coin,
    )
    log.info("hyperliquid_rest: candles fetched", count=len(candles), coin=coin or settings.market_coin, hours=hours)
    return candles


async def fetch_mid_price(*, coin: str | None = None) -> float | None:
    market_coin = coin or settings.market_coin
    payload: dict[str, object] = {"type": "allMids"}
    if settings.hyperliquid_dex:
        payload["dex"] = settings.hyperliquid_dex
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(settings.hyperliquid_info_url, json=payload)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, dict):
        return None
    raw_price = data.get(market_coin)
    if raw_price is None:
        return None
    try:
        price = float(raw_price)
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None
