"""HTTP endpoints — /api/bootstrap and /api/health."""

from __future__ import annotations

import time
from dataclasses import dataclass

from fastapi import APIRouter, Query

from ..config import settings
from ..envelope import SCHEMA_VERSION, now_ms
from ..market.runtime import ws_client
from ..metrics.engine import compute_snapshot
from ..metrics.pnl import (
    MtmState,
    current_position_from_fills,
    mtm_tail_point,
    reconstruct_pnl_from_fills,
    walk_mtm_points,
)
from ..models import FillEvent
from ..persistence import repos
from ..persistence.db import db

router = APIRouter()
DELTA_LIMIT = 500


@router.get("/api/bootstrap")
async def bootstrap(since: int | None = Query(default=None)) -> dict:
    """Full page state, or deltas since a WS cursor on reconnect."""
    if since is not None:
        delivered_cursor, server_cursor, has_more, timeline_delta = await repos.timeline_delta_since(
            since,
            limit=DELTA_LIMIT,
        )
        delta_events = [
            {"cursor": c, "event": ev.model_dump()}
            for c, ev in timeline_delta
        ]
        return {
            "schema_version": SCHEMA_VERSION,
            "server_time": now_ms(),
            "cursor": delivered_cursor,
            "server_cursor": server_cursor,
            "has_more": has_more,
            "since": since,
            "timeline": delta_events,
        }

    async with repos.consistent_read():
        candles = [c.model_dump() for c in await repos.recent_candles(2880)]
        fills = await repos.all_fills(settings.live_start_ts_ms)
        pos_state = current_position_from_fills(fills)
        # Same mark fallback chain as the metrics engine: live WS ticker →
        # latest persisted candle close → last fill price. A bare
        # ws_client.last_price is 0.0 until the WS delivers, which would make
        # the frontend mint a huge phantom unrealized loss.
        mark = (
            ws_client.last_price
            or (await repos.latest_candle_close())
            or (fills[-1].price if fills else 0.0)
        )
        # Always recompute metrics on bootstrap so the UI sees a fresh value.
        metrics = await compute_snapshot()
        starting_capital = await repos.resolve_starting_capital()

        latest_health = await repos.latest_health()
        latest_balance = await repos.latest_balance()
        latest_agg = await repos.latest_order_aggregate()
        latest_latency = await repos.latest_vps_latency()
        server_cursor = await repos.latest_timeline_cursor(lock=False)
        timeline = [ev.model_dump() for ev in await repos.recent_timeline(200)]

    latest_funding = ws_client.latest_funding
    latest_funding_total = ws_client.latest_funding_total
    position = {
        "side": "long" if pos_state.size > 0 else "flat",
        "size": pos_state.size,
        "avg_entry": pos_state.avg_entry,
        "mark": mark,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "server_time": now_ms(),
        "cursor": server_cursor,
        "symbol": settings.symbol,
        "market_id": settings.market_id,
        "market_exchange": settings.market_exchange,
        "exchange_name": settings.exchange_name,
        "market_coin": settings.market_coin,
        "display_symbol": settings.display_symbol,
        "account_label": settings.account_label,
        "account_value": settings.account_value,
        "baseline": starting_capital.value,
        "starting_capital": starting_capital.value,
        "starting_capital_source": {
            "source": starting_capital.source,
            "updated_ts": starting_capital.updated_ts,
            "note": starting_capital.note,
        },
        "candles": candles,
        "position": position,
        "balance": latest_balance.model_dump() if latest_balance else None,
        "order_aggregate": latest_agg.model_dump() if latest_agg else None,
        "funding": latest_funding.model_dump() if latest_funding else None,
        "funding_total": latest_funding_total.model_dump() if latest_funding_total else None,
        "metrics": metrics.model_dump(),
        "timeline": timeline,
        "health": latest_health.model_dump() if latest_health else None,
        "market_ws_connected": ws_client.connected,
        "vps_latency": latest_latency.model_dump() if latest_latency else None,
    }


@router.get("/api/health")
async def health() -> dict:
    latest_health = await repos.latest_health()
    return {
        "schema_version": SCHEMA_VERSION,
        "server_time": now_ms(),
        "backend_ok": True,
        "ws_connected": ws_client.connected,
        "last_price": ws_client.last_price,
        "health": latest_health.model_dump() if latest_health else None,
    }


@router.get("/api/pnl-curve")
async def pnl_curve() -> dict:
    """All fill-derived trade points for the cumulative PnL chart."""
    starting_capital = await repos.resolve_starting_capital()
    fills = await repos.all_fills(settings.live_start_ts_ms)
    if fills and all(f.pnl == 0 for f in fills):
        fills = reconstruct_pnl_from_fills(fills)

    cumulative = 0.0
    points = []
    for fill in fills:
        cumulative += fill.pnl
        points.append({
            "event_id": fill.event_id,
            "ts": fill.ts,
            "side": fill.side,
            "qty": fill.qty,
            "price": fill.price,
            "pnl": fill.pnl,
            "value": cumulative,
        })

    return {
        "schema_version": SCHEMA_VERSION,
        "server_time": now_ms(),
        "baseline": starting_capital.value,
        "starting_capital": starting_capital.value,
        "points": points,
    }


# Incremental cache for /api/equity-curve. The full reconstruction scans every
# 1m candle since the first fill (unbounded growth, hit every 60s per open
# page); with the cache, steady-state requests only walk candles newer than the
# cached prefix. Full recompute on: fill set change (fills consumed mid-walk
# make the state fill-dependent), connection swap (tests), or TTL expiry (the
# candle backfill can rewrite recent closes the cached prefix already consumed).
# The non-stride-aligned tail point is computed fresh per request and NEVER
# cached — it would otherwise become a stale mid-curve point.
@dataclass
class _MtmCurveCache:
    fills_key: tuple
    sorted_fills: list[FillEvent]
    state: MtmState
    points: list[tuple[int, float]]
    computed_monotonic: float
    conn_ref: object


_mtm_curve_cache: _MtmCurveCache | None = None
_MTM_CURVE_TTL_SECONDS = 15 * 60


async def _mtm_curve_points(fills: list[FillEvent]) -> list[tuple[int, float]]:
    global _mtm_curve_cache
    cache = _mtm_curve_cache
    fills_key = (len(fills), fills[-1].event_id, settings.live_start_ts_ms)
    now = time.monotonic()

    if (
        cache is None
        or cache.fills_key != fills_key
        or cache.conn_ref is not db.conn
        or now - cache.computed_monotonic >= _MTM_CURVE_TTL_SECONDS
    ):
        sorted_fills = sorted(fills, key=lambda f: (f.ts, f.event_id))
        state = MtmState(first_fill_ts=sorted_fills[0].ts)
        candles = await repos.candles_since(sorted_fills[0].ts)
        points = walk_mtm_points(sorted_fills, candles, state)
        cache = _MtmCurveCache(
            fills_key=fills_key,
            sorted_fills=sorted_fills,
            state=state,
            points=points,
            computed_monotonic=now,
            conn_ref=db.conn,
        )
        _mtm_curve_cache = cache
    else:
        new_candles = await repos.candles_since((cache.state.last_candle_t or 0) + 1)
        if new_candles:
            cache.points.extend(walk_mtm_points(cache.sorted_fills, new_candles, cache.state))

    curve = cache.points
    last_candle = await repos.latest_candle()
    if last_candle is not None:
        tail = mtm_tail_point(cache.state, last_candle)
        if tail is not None:
            if curve and curve[-1][0] == tail[0]:
                # Replace, don't drop: the in-progress minute's close moves, so
                # the fresh tail keeps the curve tip current between strides.
                curve = [*curve[:-1], tail]
            else:
                curve = [*curve, tail]
    return curve


@router.get("/api/equity-curve")
async def equity_curve() -> dict:
    """Mark-to-market total PnL curve (realized + unrealized) reconstructed from
    fills + 1m candles. Covers the full live-trading period and re-bases on the
    live-start cutoff, so it is independent of persisted metrics snapshots (which
    only exist from the SP500 retarget onward). Dashboard-only."""
    starting_capital = await repos.resolve_starting_capital()
    baseline = starting_capital.value
    fills = await repos.all_fills(settings.live_start_ts_ms)
    if fills and all(f.pnl == 0 for f in fills):
        fills = reconstruct_pnl_from_fills(fills)
    curve = await _mtm_curve_points(fills) if fills else []
    points = [
        {"ts": ts, "equity": baseline + total_pnl, "total_pnl": total_pnl}
        for ts, total_pnl in curve
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "server_time": now_ms(),
        "baseline": baseline,
        "points": points,
    }
