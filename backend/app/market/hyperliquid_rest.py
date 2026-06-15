"""Hyperliquid public Info API helpers for candle bootstrap and mark fallback."""

from __future__ import annotations

import time
from typing import Any

import httpx

from ..config import settings
from ..envelope import now_ms
from ..logging import log
from ..models import Candle, FundingSnapshot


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


async def fetch_current_funding(*, coin: str | None = None) -> FundingSnapshot | None:
    """Current funding rate for the configured perp via the public
    `metaAndAssetCtxs` Info endpoint.

    Hyperliquid settles funding hourly. The `funding` field is a per-hour
    FRACTION (e.g. "0.00000625" = 0.000625 %/hour), so we multiply by 100 to
    match the percent convention used elsewhere, then annualize as
    rate_pct_hour * 24 * 365.25 (same formula as the Lighter path).
    """
    market_coin = coin or settings.market_coin
    payload: dict[str, object] = {"type": "metaAndAssetCtxs"}
    if settings.hyperliquid_dex:
        payload["dex"] = settings.hyperliquid_dex
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(settings.hyperliquid_info_url, json=payload)
        response.raise_for_status()
        data = response.json()
    if not (isinstance(data, list) and len(data) == 2):
        log.warning("hyperliquid_rest: unexpected metaAndAssetCtxs response", kind=type(data).__name__)
        return None
    meta, ctxs = data
    universe = (meta or {}).get("universe") or []
    if not isinstance(ctxs, list):
        return None
    # Builder-dex universes use the fully namespaced name (e.g. "xyz:SP500"),
    # but fall back to the bare symbol just in case.
    candidates = {market_coin, market_coin.split(":")[-1], settings.symbol}
    idx = next(
        (i for i, u in enumerate(universe) if isinstance(u, dict) and u.get("name") in candidates),
        None,
    )
    if idx is None or idx >= len(ctxs):
        log.warning("hyperliquid_rest: funding coin not found in universe", coin=market_coin)
        return None
    ctx = ctxs[idx] or {}
    try:
        rate_fraction_hour = float(ctx["funding"])
    except (KeyError, ValueError, TypeError):
        log.warning("hyperliquid_rest: funding field missing", coin=market_coin)
        return None
    rate_pct_hour = rate_fraction_hour * 100.0
    return FundingSnapshot(
        ts=now_ms(),
        market_id=settings.market_id,
        current_rate_pct_hour=rate_pct_hour,
        annualized_apr_pct=rate_pct_hour * 24 * 365.25,
        funding_timestamp=None,
    )


async def fetch_user_funding(*, start_ms: int, end_ms: int | None = None) -> list[dict]:
    """Realized funding payments for the bot's account via the public
    `userFunding` Info endpoint (address only — no signature required).

    Returns one dict per funding event: ``{time, coin, usdc, fundingRate, szi}``.
    ``usdc`` is the signed amount credited to the account — NEGATIVE when the
    account PAID funding, positive when it received. Note: Hyperliquid leaves
    the per-event ``hash`` as all-zeros for funding events, so callers must
    dedup by ``(coin, time)`` rather than by hash.
    """
    payload: dict[str, object] = {
        "type": "userFunding",
        "user": settings.hyperliquid_account_address,
        "startTime": int(start_ms),
    }
    if end_ms is not None:
        payload["endTime"] = int(end_ms)
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(settings.hyperliquid_info_url, json=payload)
        response.raise_for_status()
        data = response.json()
    if not isinstance(data, list):
        log.warning("hyperliquid_rest: unexpected userFunding response", kind=type(data).__name__)
        return []
    events: list[dict] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        delta = row.get("delta") or {}
        if delta.get("type") != "funding":
            continue
        try:
            events.append(
                {
                    "time": int(row["time"]),
                    "coin": str(delta.get("coin", "")),
                    "usdc": float(delta["usdc"]),
                    "fundingRate": float(delta.get("fundingRate", 0) or 0),
                    "szi": float(delta.get("szi", 0) or 0),
                }
            )
        except (KeyError, ValueError, TypeError) as exc:
            log.warning("hyperliquid_rest: userFunding row parse failed", error=str(exc), row=row)
    return events
