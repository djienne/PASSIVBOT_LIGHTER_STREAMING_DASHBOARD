"""Typed repositories over the SQLite tables.

All writes are idempotent: re-inserting an event with the same `event_id`
is a no-op thanks to the UNIQUE PK. Snapshot tables use snapshot_ts as PK,
so replayed snapshots are deduped the same way.
"""

from __future__ import annotations

import asyncio
import json
import math
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator, Iterable
from typing import Any

from ..config import settings
from ..envelope import now_ms
from ..models import (
    BalanceSnapshot,
    Candle,
    FillEvent,
    HealthSnapshot,
    MetricsSnapshot,
    OrderAggregate,
    PositionSnapshot,
    StartingCapitalState,
    StartingCapitalSource,
    TimelineEvent,
    VpsLatencySnapshot,
)
from .db import db

_write_lock = asyncio.Lock()


@asynccontextmanager
async def transaction() -> AsyncIterator[None]:
    async with _write_lock:
        await db.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            await db.conn.rollback()
            raise
        else:
            await db.conn.commit()


@asynccontextmanager
async def consistent_read() -> AsyncIterator[None]:
    async with _write_lock:
        yield


async def next_cursor() -> int:
    async with db.conn.execute(
        "UPDATE cursor_state SET value = value + 1 WHERE id = 1 RETURNING value"
    ) as cur:
        row = await cur.fetchone()
        return int(row[0])


async def current_cursor() -> int:
    async with db.conn.execute("SELECT value FROM cursor_state WHERE id = 1") as cur:
        row = await cur.fetchone()
        return int(row[0]) if row else 0


async def _latest_timeline_cursor_unlocked() -> int:
    async with db.conn.execute("SELECT COALESCE(MAX(cursor), 0) FROM timeline_events") as cur:
        row = await cur.fetchone()
        return int(row[0]) if row else 0


async def latest_timeline_cursor(*, lock: bool = True) -> int:
    if lock:
        async with _write_lock:
            return await _latest_timeline_cursor_unlocked()
    return await _latest_timeline_cursor_unlocked()


async def upsert_candle(c: Candle) -> None:
    await db.conn.execute(
        """
        INSERT INTO candles (t, o, h, l, c, v) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(t) DO UPDATE SET
            o=excluded.o, h=excluded.h, l=excluded.l, c=excluded.c, v=excluded.v
        """,
        (c.t, c.o, c.h, c.l, c.c, c.v),
    )


async def recent_candles(limit: int = 2880) -> list[Candle]:
    async with db.conn.execute(
        "SELECT t, o, h, l, c, v FROM candles ORDER BY t DESC LIMIT ?", (limit,)
    ) as cur:
        rows = await cur.fetchall()
    rows.reverse()
    return [Candle(t=r[0], o=r[1], h=r[2], l=r[3], c=r[4], v=r[5]) for r in rows]


async def candles_since(start_ts_ms: int) -> list[Candle]:
    """All candles at or after start_ts_ms, ascending. Range-bounded read for
    the mark-to-market reconstruction (which needs the full live-trading span,
    not just the recent_candles DESC-limit window)."""
    async with db.conn.execute(
        "SELECT t, o, h, l, c, v FROM candles WHERE t >= ? ORDER BY t ASC", (start_ts_ms,)
    ) as cur:
        rows = await cur.fetchall()
    return [Candle(t=r[0], o=r[1], h=r[2], l=r[3], c=r[4], v=r[5]) for r in rows]


async def latest_candle_close() -> float | None:
    async with db.conn.execute(
        "SELECT c FROM candles ORDER BY t DESC LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    return float(row[0]) if row else None


async def latest_candle_ts() -> int | None:
    """Newest stored candle minute (ms), or None when the table is empty.
    Drives gap-aware candle backfill."""
    async with db.conn.execute("SELECT MAX(t) FROM candles") as cur:
        row = await cur.fetchone()
    return int(row[0]) if row and row[0] is not None else None


async def insert_fill(f: FillEvent, raw: dict[str, Any]) -> bool:
    """Returns True if inserted (new), False if already present."""
    async with db.conn.execute(
        """
        INSERT OR IGNORE INTO fills
            (event_id, ts, symbol, side, qty, price, pnl, position_side, raw_id, raw_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            f.event_id, f.ts, f.symbol, f.side, f.qty, f.price, f.pnl,
            f.position_side, f.raw_id, json.dumps(raw),
        ),
    ) as cur:
        inserted = cur.rowcount > 0
    return inserted


async def all_fills(start_ts_ms: int | None = None) -> list[FillEvent]:
    # start_ts_ms (the live-trading cutoff) is opt-in per caller: display/metrics
    # readers pass it to discard pre-cutoff test trades, while infrastructure
    # callers (dedupe, capital discovery, funding window, timeline reconcile)
    # omit it and keep seeing every fill.
    clauses: list[str] = []
    params: tuple[object, ...] = ()
    if settings.filter_fills_to_symbol:
        placeholders = ", ".join("?" for _ in settings.fill_symbols)
        clauses.append(f"symbol IN ({placeholders})")
        params += tuple(settings.fill_symbols)
    if start_ts_ms is not None:
        clauses.append("ts >= ?")
        params += (start_ts_ms,)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    async with db.conn.execute(
        f"SELECT event_id, ts, symbol, side, qty, price, pnl, position_side, raw_id FROM fills {where} ORDER BY ts",
        params,
    ) as cur:
        rows = await cur.fetchall()
    return [
        FillEvent(
            event_id=r[0], ts=r[1], symbol=r[2], side=r[3], qty=r[4], price=r[5],
            pnl=r[6], position_side=r[7], raw_id=r[8],
        )
        for r in rows
    ]


async def insert_timeline(ev: TimelineEvent, cursor: int) -> bool:
    async with db.conn.execute(
        """
        INSERT OR IGNORE INTO timeline_events
            (event_id, ts, category, label, side, price, qty, pnl, win_loss, payload, cursor)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ev.event_id, ev.ts, ev.category, ev.label, ev.side, ev.price, ev.qty,
            ev.pnl, ev.win_loss, json.dumps(ev.payload), cursor,
        ),
    ) as cur:
        inserted = cur.rowcount > 0
    return inserted


async def update_trade_timeline_events(events: Iterable[TimelineEvent]) -> int:
    """Refresh existing trade timeline rows while preserving their cursors."""
    updated = 0
    for ev in events:
        async with db.conn.execute(
            """
            UPDATE timeline_events
            SET ts = ?, label = ?, side = ?, price = ?, qty = ?, pnl = ?, win_loss = ?, payload = ?
            WHERE event_id = ? AND category = 'trade'
            """,
            (
                ev.ts, ev.label, ev.side, ev.price, ev.qty, ev.pnl, ev.win_loss,
                json.dumps(ev.payload), ev.event_id,
            ),
        ) as cur:
            if cur.rowcount > 0:
                updated += cur.rowcount
    return updated


def _timeline_event_matches_configured_market(ev: TimelineEvent) -> bool:
    if not settings.filter_fills_to_symbol or ev.category != "trade":
        return True

    payload = ev.payload or {}
    symbol = str(payload.get("symbol") or "").upper()
    base_asset = str(payload.get("base_asset") or "").upper()
    coin = str(payload.get("coin") or payload.get("market_coin") or "").upper()
    fill_symbols = {s.upper() for s in settings.fill_symbols}

    return (
        symbol in fill_symbols
        or base_asset == settings.symbol.upper()
        or coin == settings.market_coin.upper()
    )


async def recent_timeline(limit: int = 200) -> list[TimelineEvent]:
    sql = (
        "SELECT event_id, ts, category, label, side, price, qty, pnl, win_loss, payload "
        "FROM timeline_events"
    )
    params: tuple[object, ...] = ()
    # Live-trading cutoff: drop pre-cutoff test trades from the action feed and
    # from the chart (the frontend folds these timeline trades into the curve).
    if settings.live_start_ts_ms is not None:
        sql += " WHERE ts >= ?"
        params += (settings.live_start_ts_ms,)
    sql += " ORDER BY ts DESC"
    if not settings.filter_fills_to_symbol:
        sql += " LIMIT ?"
        params += (limit,)
    async with db.conn.execute(
        sql,
        params,
    ) as cur:
        rows = await cur.fetchall()
    out = []
    for r in rows:
        payload = json.loads(r[9]) if r[9] else {}
        ev = TimelineEvent(
            event_id=r[0], ts=r[1], category=r[2], label=r[3],
            side=r[4], price=r[5], qty=r[6], pnl=r[7], win_loss=r[8], payload=payload,
        )
        if not _timeline_event_matches_configured_market(ev):
            continue
        out.append(ev)
        if len(out) >= limit:
            break
    return out


async def timeline_since(cursor: int, limit: int = 500) -> list[tuple[int, TimelineEvent]]:
    sql = (
        "SELECT cursor, event_id, ts, category, label, side, price, qty, pnl, win_loss, payload "
        "FROM timeline_events WHERE cursor > ? ORDER BY cursor ASC"
    )
    params: tuple[object, ...] = (cursor,)
    if not settings.filter_fills_to_symbol:
        sql += " LIMIT ?"
        params = (cursor, limit)
    async with db.conn.execute(
        sql,
        params,
    ) as cur:
        rows = await cur.fetchall()
    out: list[tuple[int, TimelineEvent]] = []
    for r in rows:
        payload = json.loads(r[10]) if r[10] else {}
        ev = TimelineEvent(
            event_id=r[1], ts=r[2], category=r[3], label=r[4],
            side=r[5], price=r[6], qty=r[7], pnl=r[8], win_loss=r[9], payload=payload,
        )
        if not _timeline_event_matches_configured_market(ev):
            continue
        out.append((int(r[0]), ev))
        if len(out) >= limit:
            break
    return out


async def timeline_delta_since(
    cursor: int,
    limit: int = 500,
) -> tuple[int, int, bool, list[tuple[int, TimelineEvent]]]:
    async with _write_lock:
        rows = await timeline_since(cursor, limit=limit)
        server_cursor = await _latest_timeline_cursor_unlocked()
        delivered_cursor = rows[-1][0] if rows else max(cursor, server_cursor)
        return delivered_cursor, server_cursor, delivered_cursor < server_cursor, rows


async def upsert_position(p: PositionSnapshot) -> None:
    await db.conn.execute(
        "INSERT OR REPLACE INTO positions (snapshot_ts, side, size, avg_entry, source) VALUES (?, ?, ?, ?, ?)",
        (p.snapshot_ts, p.side, p.size, p.avg_entry, p.source),
    )


async def latest_position() -> PositionSnapshot | None:
    async with db.conn.execute(
        "SELECT snapshot_ts, side, size, avg_entry, source FROM positions ORDER BY snapshot_ts DESC LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    if not row:
        return None
    return PositionSnapshot(
        snapshot_ts=row[0], side=row[1], size=row[2], avg_entry=row[3], source=row[4]
    )


async def upsert_balance(b: BalanceSnapshot) -> None:
    await db.conn.execute(
        "INSERT OR REPLACE INTO balances (snapshot_ts, balance, source) VALUES (?, ?, ?)",
        (b.snapshot_ts, b.balance, b.source),
    )


async def latest_balance() -> BalanceSnapshot | None:
    async with db.conn.execute(
        "SELECT snapshot_ts, balance, source FROM balances ORDER BY snapshot_ts DESC LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    return BalanceSnapshot(snapshot_ts=row[0], balance=row[1], source=row[2]) if row else None


def validate_starting_capital(value: float) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError("starting capital must be a finite positive number")
    return parsed


def _fallback_starting_capital() -> StartingCapitalState:
    for value, source in (
        (settings.starting_capital_fallback, "config_fallback"),
        (settings.display_baseline, "display_baseline_fallback"),
        (1000.0, "code_fallback"),
    ):
        try:
            parsed = validate_starting_capital(value)
        except (TypeError, ValueError):
            continue
        return StartingCapitalState(
            value=parsed,
            source=source,  # type: ignore[arg-type]
            updated_ts=None,
            note=None,
        )
    raise ValueError("no valid starting capital fallback configured")


async def get_starting_capital_state() -> StartingCapitalState | None:
    async with db.conn.execute(
        "SELECT value, source, updated_ts, note FROM starting_capital_state WHERE id = 1"
    ) as cur:
        row = await cur.fetchone()
    if not row:
        return None
    return StartingCapitalState(
        value=float(row[0]),
        source=row[1],
        updated_ts=row[2],
        note=row[3],
    )


async def resolve_starting_capital() -> StartingCapitalState:
    stored = await get_starting_capital_state()
    if stored is not None:
        return stored
    return _fallback_starting_capital()


async def set_starting_capital(
    value: float,
    *,
    source: StartingCapitalSource = "manual",
    note: str | None = None,
) -> StartingCapitalState:
    parsed = validate_starting_capital(value)
    state = StartingCapitalState(
        value=parsed,
        source=source,
        updated_ts=now_ms(),
        note=note,
    )
    await db.conn.execute(
        """
        INSERT INTO starting_capital_state (id, value, source, updated_ts, note)
        VALUES (1, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            value=excluded.value,
            source=excluded.source,
            updated_ts=excluded.updated_ts,
            note=excluded.note
        """,
        (state.value, state.source, state.updated_ts, state.note),
    )
    return state


async def clear_starting_capital() -> None:
    await db.conn.execute("DELETE FROM starting_capital_state WHERE id = 1")


async def upsert_order_aggregate(o: OrderAggregate) -> None:
    await db.conn.execute(
        "INSERT OR REPLACE INTO order_aggregates (snapshot_ts, orders_placed, orders_cancelled, fills_count) VALUES (?, ?, ?, ?)",
        (o.snapshot_ts, o.orders_placed, o.orders_cancelled, o.fills_count),
    )


async def latest_order_aggregate() -> OrderAggregate | None:
    async with db.conn.execute(
        "SELECT snapshot_ts, orders_placed, orders_cancelled, fills_count FROM order_aggregates ORDER BY snapshot_ts DESC LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    if not row:
        return None
    return OrderAggregate(
        snapshot_ts=row[0], orders_placed=row[1], orders_cancelled=row[2], fills_count=row[3]
    )


async def save_metrics(m: MetricsSnapshot) -> None:
    await db.conn.execute(
        "INSERT OR REPLACE INTO metrics_snapshots (ts, json) VALUES (?, ?)",
        (m.ts, m.model_dump_json()),
    )


async def latest_metrics() -> MetricsSnapshot | None:
    async with db.conn.execute(
        "SELECT json FROM metrics_snapshots ORDER BY ts DESC LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    return MetricsSnapshot.model_validate_json(row[0]) if row else None


async def historical_equity_curve(baseline: float | None = None) -> list[tuple[int, float]]:
    """Sampled equity history from previously saved metrics snapshots.

    Drops cold-start phantoms: samples where `realized_pnl == 0` while a
    later sample in the same session has non-zero realized. That pattern
    only happens if metrics ran before the collector finished ingesting
    fills, so the sample doesn't reflect true equity at that moment.
    """
    async with db.conn.execute(
        "SELECT ts, json FROM metrics_snapshots ORDER BY ts ASC"
    ) as cur:
        rows = await cur.fetchall()

    snaps: list[tuple[int, MetricsSnapshot]] = []
    for row in rows:
        snap = MetricsSnapshot.model_validate_json(row[1])
        if settings.filter_fills_to_symbol:
            if snap.market_exchange != settings.market_exchange or snap.symbol not in settings.fill_symbols:
                continue
        snaps.append((int(row[0]), snap))

    if not snaps:
        return []

    max_realized = max(s.realized_pnl for _, s in snaps)
    filtered: list[tuple[int, MetricsSnapshot]] = []
    for ts, s in snaps:
        # Drop samples that look like cold-start phantoms: no realized PnL
        # even though some later sample in this session recorded positive
        # realized PnL (i.e. fills existed but the snapshot captured state
        # before the collector ingested them).
        if s.realized_pnl == 0 and max_realized > 1.0:
            continue
        # Drop restart phantoms: zero unrealized while reporting open
        # exposure is contradictory — it means the snapshot was computed
        # before any mark price was available (WS not yet connected), so
        # the equity point is mispriced.
        if s.unrealized_pnl == 0 and s.exposure_pct > 0:
            continue
        filtered.append((ts, s))

    if baseline is None:
        baseline = (await resolve_starting_capital()).value
    return [(ts, baseline + s.total_pnl) for ts, s in filtered]


async def save_health(h: HealthSnapshot) -> None:
    await db.conn.execute(
        "INSERT OR REPLACE INTO health_snapshots (ts, json) VALUES (?, ?)",
        (h.ts, h.model_dump_json()),
    )


async def latest_health() -> HealthSnapshot | None:
    async with db.conn.execute(
        "SELECT json FROM health_snapshots ORDER BY ts DESC LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    return HealthSnapshot.model_validate_json(row[0]) if row else None


async def save_vps_latency(v: VpsLatencySnapshot) -> None:
    await db.conn.execute(
        "INSERT OR REPLACE INTO vps_latency_snapshots (ts, json) VALUES (?, ?)",
        (v.ts, v.model_dump_json()),
    )


async def latest_vps_latency() -> VpsLatencySnapshot | None:
    async with db.conn.execute(
        "SELECT json FROM vps_latency_snapshots ORDER BY ts DESC LIMIT 1"
    ) as cur:
        row = await cur.fetchone()
    return VpsLatencySnapshot.model_validate_json(row[0]) if row else None


async def commit() -> None:
    await db.conn.commit()
