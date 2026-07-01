"""Tests for the dashboard-review fixes: auto-discover unrealized exclusion,
bootstrap mark fallback, equity-sample cache coherence, incremental MTM walk,
recent_timeline fetch cap, and the funding coin filter."""

from __future__ import annotations

import asyncio

import pytest

from app.api.routes_http import bootstrap
from app.collector.auto_discover import auto_discover_starting_capital
from app.config import settings
from app.events.bus import bus
from app.metrics.engine import market
from app.metrics.pnl import (
    MtmState,
    mtm_tail_point,
    reconstruct_mtm_curve,
    walk_mtm_points,
)
from app.models import BalanceSnapshot, Candle, FillEvent, MetricsSnapshot, TimelineEvent
from app.persistence import repos


def _fill(event_id: str, ts: int, side: str, qty: float, price: float, pnl: float = 0.0) -> FillEvent:
    return FillEvent(
        event_id=event_id,
        ts=ts,
        symbol=settings.ccxt_symbol,
        side=side,  # type: ignore[arg-type]
        qty=qty,
        price=price,
        pnl=pnl,
        position_side="long",
    )


def _metric_snap(ts: int, total_pnl: float, *, unrealized: float = 0.0, exposure: float = 0.0) -> MetricsSnapshot:
    return MetricsSnapshot(
        ts=ts,
        baseline=1000.0,
        realized_pnl=total_pnl - unrealized,
        unrealized_pnl=unrealized,
        total_pnl=total_pnl,
        return_pct=(total_pnl / 1000.0) * 100,
        max_drawdown=0.0,
        max_drawdown_pct=0.0,
        sharpe=0.0,
        win_rate=0.0,
        avg_win=0.0,
        avg_loss=0.0,
        largest_win=0.0,
        largest_loss=0.0,
        exposure_pct=exposure,
        days_since_first_trade=0.0,
        days_since_last_trade=0.0,
        cagr=0.0,
        cagr_label="projected",
    )


# --- A1: auto-discover must exclude unrealized PnL --------------------------


@pytest.mark.asyncio
async def test_auto_discover_excludes_unrealized(tmp_db, monkeypatch):
    # Open long 2 @ 100 with mark 110 → unrealized +20. Account equity 1020
    # therefore implies a true starting capital of 1000, not 1020.
    monkeypatch.setattr(market, "mark_price", 110.0)
    async with repos.transaction():
        buy = _fill("b1", 1_000, "buy", 2.0, 100.0)
        await repos.insert_fill(buy, buy.model_dump())
        await repos.upsert_balance(BalanceSnapshot(snapshot_ts=2_000, balance=1020.0))

    task = asyncio.create_task(auto_discover_starting_capital())
    await asyncio.sleep(0.05)  # let it subscribe before publishing
    await bus.publish("balance.update", None)
    await asyncio.wait_for(task, timeout=2)

    state = await repos.get_starting_capital_state()
    assert state is not None
    assert state.source == "auto_discover"
    assert state.value == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_auto_discover_waits_for_plausible_mark(tmp_db, monkeypatch):
    # Open position but no mark source at all: the candidate must NOT be
    # persisted on the first balance event; once a mark exists it resolves.
    monkeypatch.setattr(market, "mark_price", 0.0)
    async with repos.transaction():
        buy = _fill("b1", 1_000, "buy", 2.0, 100.0)
        await repos.insert_fill(buy, buy.model_dump())
        await repos.upsert_balance(BalanceSnapshot(snapshot_ts=2_000, balance=1020.0))

    task = asyncio.create_task(auto_discover_starting_capital())
    await asyncio.sleep(0.05)
    await bus.publish("balance.update", None)
    await asyncio.sleep(0.1)
    assert not task.done()
    assert await repos.get_starting_capital_state() is None

    market.mark_price = 110.0
    await bus.publish("balance.update", None)
    await asyncio.wait_for(task, timeout=2)
    state = await repos.get_starting_capital_state()
    assert state is not None
    assert state.value == pytest.approx(1000.0)


# --- A3: bootstrap mark falls back to the latest candle close ---------------


@pytest.mark.asyncio
async def test_bootstrap_mark_falls_back_to_candle_close(tmp_db, monkeypatch):
    from app.market.runtime import ws_client

    monkeypatch.setattr(ws_client, "last_price", 0.0)
    monkeypatch.setattr(market, "mark_price", 0.0)
    async with repos.transaction():
        buy = _fill("b1", 1_000, "buy", 2.0, 100.0)
        await repos.insert_fill(buy, buy.model_dump())
        await repos.upsert_candle(Candle(t=60_000, o=108.0, h=112.0, l=107.0, c=110.0, v=1.0))

    boot = await bootstrap(since=None)
    assert boot["position"]["mark"] == pytest.approx(110.0)


# --- B1: equity-sample cache stays coherent with the table ------------------


@pytest.mark.asyncio
async def test_equity_sample_cache_matches_fresh_scan(tmp_db):
    async with repos.transaction():
        await repos.set_starting_capital(1000.0, note="test")
        await repos.save_metrics(_metric_snap(1_000, 5.0))
        await repos.save_metrics(_metric_snap(2_000, 7.5))

    cached = await repos.historical_equity_curve()

    # Append-after-load path: a new save must land in the cache.
    async with repos.transaction():
        await repos.save_metrics(_metric_snap(3_000, 9.0))
    appended = await repos.historical_equity_curve()
    assert [ts for ts, _ in appended] == [1_000, 2_000, 3_000]

    # Same-ts replace mirrors INSERT OR REPLACE.
    async with repos.transaction():
        await repos.save_metrics(_metric_snap(3_000, 11.0))
    replaced = await repos.historical_equity_curve()
    assert replaced[-1][1] == pytest.approx(1011.0)

    # Cold rebuild from disk must agree exactly.
    repos._equity_cache_rows = None
    fresh = await repos.historical_equity_curve()
    assert fresh == replaced
    assert cached == fresh[:2]


# --- B2: incremental MTM walk equals the one-shot reconstruction ------------


def test_walk_mtm_incremental_equals_full():
    base = 1_000_000
    fills = [
        _fill("b1", base + 30_000, "buy", 2.0, 100.0),
        _fill("b2", base + 400_000, "buy", 1.0, 103.0),
        _fill("s1", base + 900_000, "sell", 1.5, 106.0, pnl=7.5),
        _fill("s2", base + 1_500_000, "sell", 1.5, 99.0, pnl=-3.0),
        _fill("b3", base + 1_700_000, "buy", 1.0, 101.0),
    ]
    candles = [
        Candle(t=base + i * 60_000, o=100.0, h=101.0, l=99.0, c=100.0 + (i % 7) - 3, v=1.0)
        for i in range(35)
    ]

    full = reconstruct_mtm_curve(fills, candles, sample_seconds=300)

    # Same walk in three uneven batches (one lands mid-stride).
    sorted_fills = sorted(fills, key=lambda f: (f.ts, f.event_id))
    state = MtmState(first_fill_ts=sorted_fills[0].ts)
    pts: list[tuple[int, float]] = []
    for lo, hi in ((0, 12), (12, 13), (13, 35)):
        pts.extend(walk_mtm_points(sorted_fills, candles[lo:hi], state, sample_seconds=300))
    tail = mtm_tail_point(state, candles[-1])
    if tail is not None and (not pts or pts[-1][0] != tail[0]):
        pts.append(tail)

    assert pts == full
    assert state.last_candle_t == candles[-1].t


# --- B3: recent_timeline caps its fetch under the market filter -------------


@pytest.mark.asyncio
async def test_recent_timeline_filtered_respects_limit(tmp_db, monkeypatch):
    monkeypatch.setattr(settings, "filter_fills_to_symbol", True)
    async with repos.transaction():
        for i in range(10):
            ev = TimelineEvent(
                event_id=f"match-{i}",
                ts=100_000 + i,
                category="trade",
                label="entry opened",
                side="buy",
                price=100.0,
                qty=1.0,
                pnl=0.0,
                payload={"symbol": settings.ccxt_symbol},
            )
            await repos.insert_timeline(ev, await repos.next_cursor())
        for i in range(5):
            ev = TimelineEvent(
                event_id=f"other-{i}",
                ts=50_000 + i,
                category="trade",
                label="entry opened",
                side="buy",
                price=1.0,
                qty=1.0,
                pnl=0.0,
                payload={"symbol": "OTHER/USDC:USDC"},
            )
            await repos.insert_timeline(ev, await repos.next_cursor())

    rows = await repos.recent_timeline(limit=8)
    assert len(rows) == 8
    assert all(ev.payload.get("symbol") == settings.ccxt_symbol for ev in rows)
    # Newest-first within the configured market.
    assert rows[0].event_id == "match-9"


# --- D2: funding total only counts the configured market's coin -------------


@pytest.mark.asyncio
async def test_funding_total_counts_only_configured_coin(tmp_db, tmp_path, monkeypatch):
    from app.collector import funding_hyperliquid as fh

    # Redirect the archive next to a temp DB path.
    monkeypatch.setattr(settings, "database_path", tmp_path / "dash.db")

    async with repos.transaction():
        buy = _fill("b1", 500_000, "buy", 1.0, 100.0)
        await repos.insert_fill(buy, buy.model_dump())

    events = [
        {"time": 1_000_000, "coin": "xyz:SP500", "usdc": -1.5, "fundingRate": 0.0, "szi": 1.0},
        {"time": 1_060_000, "coin": "HYPE", "usdc": -99.0, "fundingRate": 0.0, "szi": 1.0},
    ]

    async def fake_fetch_user_funding(*, start_ms: int, end_ms: int | None = None) -> list[dict]:
        return events

    monkeypatch.setattr(fh, "fetch_user_funding", fake_fetch_user_funding)

    collector = fh.HyperliquidFundingCollector()
    await collector._refresh_total()

    total = fh.ws_client.latest_funding_total
    assert total is not None
    assert total.samples_count == 1
    assert total.total_paid_usd == pytest.approx(1.5)
    # The archive itself keeps every coin.
    archive = collector._load_archive()
    assert len(archive) == 2
