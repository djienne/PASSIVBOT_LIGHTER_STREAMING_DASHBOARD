"""Gap-aware 1m candle backfill.

The live WS (`hyperliquid_ws` / `lighter_ws`) only ingests candles while
connected and never re-fetches minutes missed during a disconnect, and a cold
start would otherwise only seed a fixed recent window. This module re-pulls the
recent candle window from REST on a cadence and upserts it (idempotent
`ON CONFLICT(t)`), so the persisted 1m history stays gap-free — which the
mark-to-market chart reconstruction depends on.

Hyperliquid's candleSnapshot only serves ~2-3 days of 1m history, so a gap left
by downtime longer than `candle_backfill_max_hours` is unrecoverable from the
public API; the periodic loop plus the container restart policy keep that from
happening in practice.
"""

from __future__ import annotations

import asyncio
from math import ceil

from ..config import settings
from ..envelope import now_ms
from ..logging import log
from ..persistence import repos
from .runtime import fetch_candles_1m


async def backfill_candles_to_now() -> int:
    """Fetch the candle window since the last stored candle (capped at the API
    ceiling) and upsert it. Returns the number of candles fetched."""
    last = await repos.latest_candle_ts()
    cap = settings.candle_backfill_max_hours
    if last is None:
        hours = cap  # fresh DB: pull the full available window
    else:
        gap_hours = (now_ms() - last) / 3_600_000
        # Steady state ≈ 2h (cheap, also catches late WS corrections); grows up
        # to the cap after downtime.
        hours = max(2, min(cap, ceil(gap_hours) + 1))

    candles = await fetch_candles_1m(hours=hours)
    if candles:
        async with repos.transaction():
            for c in candles:
                await repos.upsert_candle(c)
    return len(candles)


async def candle_sync_loop() -> None:
    """Periodically backfill the recent candle window so the 1m history never
    develops holes from WS disconnects or restarts."""
    log.info("candle_sync: starting", interval_s=settings.candle_backfill_interval_seconds)
    while True:
        try:
            count = await backfill_candles_to_now()
            log.info("candle_sync: backfilled", count=count)
        except Exception as exc:  # noqa: BLE001
            log.warning("candle_sync: backfill failed", error=str(exc))
        await asyncio.sleep(settings.candle_backfill_interval_seconds)
