from __future__ import annotations

import pytest

from app.metrics.cagr import compute_cagr
from app.metrics.engine import compute_snapshot, market
from app.models import Candle, FillEvent, MetricsSnapshot
from app.persistence import repos


def _snap(ts: int, total_pnl: float) -> MetricsSnapshot:
    baseline = 800.0
    return MetricsSnapshot(
        ts=ts,
        baseline=baseline,
        realized_pnl=total_pnl,
        unrealized_pnl=0.0,
        total_pnl=total_pnl,
        return_pct=(total_pnl / baseline) * 100,
        max_drawdown=min(total_pnl, 0.0),
        max_drawdown_pct=min((total_pnl / baseline) * 100, 0.0),
        sharpe=0.0,
        win_rate=0.0,
        avg_win=0.0,
        avg_loss=0.0,
        largest_win=0.0,
        largest_loss=0.0,
        exposure_pct=0.0,
        days_since_first_trade=0.0,
        days_since_last_trade=0.0,
        cagr=0.0,
        cagr_label="projected",
    )


@pytest.mark.asyncio
async def test_drawdown_uses_historical_equity_curve(tmp_db):
    async with repos.transaction():
        await repos.set_starting_capital(650.0, note="test baseline")

    await repos.save_metrics(_snap(1_000, 0.0))
    await repos.save_metrics(_snap(2_000, -100.0))
    await repos.save_metrics(_snap(3_000, -50.0))
    await repos.commit()

    snap = await compute_snapshot()

    assert snap.max_drawdown == pytest.approx(-100.0)
    assert snap.max_drawdown_pct == pytest.approx((-100.0 / 650.0) * 100)


@pytest.mark.asyncio
async def test_cagr_uses_total_pnl_including_unrealized(tmp_db):
    fills = [
        FillEvent(
            event_id="buy-1",
            ts=1_700_000_000_000,
            symbol="HYPE/USDC:USDC",
            side="buy",
            qty=1.0,
            price=100.0,
            pnl=0.0,
            position_side="long",
        ),
        FillEvent(
            event_id="sell-1",
            ts=1_700_000_600_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=0.5,
            price=180.0,
            pnl=40.0,
            position_side="long",
        ),
    ]
    for fill in fills:
        await repos.insert_fill(fill, fill.model_dump())
    await repos.commit()

    previous_mark = market.mark_price
    market.mark_price = 300.0  # Leaves a large unrealized gain on the remaining 0.5 position.
    try:
        snap = await compute_snapshot()
    finally:
        market.mark_price = previous_mark

    expected = compute_cagr(
        total_return_pct=((40.0 + 100.0) / snap.baseline) * 100,
        period_days=snap.days_since_first_trade,
        last_year_return_pct=None,
    )

    assert snap.realized_pnl == pytest.approx(40.0)
    assert snap.unrealized_pnl == pytest.approx(100.0)
    assert snap.cagr == pytest.approx(expected.cagr)


@pytest.mark.asyncio
async def test_mark_falls_back_to_latest_candle_close(tmp_db):
    """With no live ticker yet (restart window), the mark price must come from
    the latest persisted candle close, not the stale last fill price."""
    fill = FillEvent(
        event_id="buy-1",
        ts=1_700_000_000_000,
        symbol="HYPE/USDC:USDC",
        side="buy",
        qty=2.0,
        price=100.0,
        pnl=0.0,
        position_side="long",
    )
    await repos.insert_fill(fill, fill.model_dump())
    await repos.upsert_candle(Candle(t=1_700_000_060_000, o=100.0, h=100.0, l=90.0, c=90.0))
    await repos.commit()

    previous_mark = market.mark_price
    market.mark_price = 0.0  # WS ticker not connected yet.
    try:
        snap = await compute_snapshot()
    finally:
        market.mark_price = previous_mark

    # 2.0 * (90 - 100), not 2.0 * (100 - 100) == 0 from the last-fill fallback.
    assert snap.unrealized_pnl == pytest.approx(-20.0)


def _curve_snap(ts: int, *, realized: float, unrealized: float, exposure: float) -> MetricsSnapshot:
    snap = _snap(ts, realized + unrealized)
    return snap.model_copy(
        update={
            "realized_pnl": realized,
            "unrealized_pnl": unrealized,
            "exposure_pct": exposure,
        }
    )


@pytest.mark.asyncio
async def test_equity_curve_drops_restart_phantoms(tmp_db):
    """Samples claiming zero unrealized while reporting open exposure were
    computed without a mark price and must not appear in the equity curve."""
    await repos.save_metrics(_curve_snap(1_000, realized=10.0, unrealized=-5.0, exposure=30.0))
    await repos.save_metrics(_curve_snap(2_000, realized=10.0, unrealized=0.0, exposure=30.0))
    await repos.save_metrics(_curve_snap(3_000, realized=10.0, unrealized=-6.0, exposure=30.0))
    # Flat position: zero unrealized with zero exposure is legitimate.
    await repos.save_metrics(_curve_snap(4_000, realized=10.0, unrealized=0.0, exposure=0.0))
    await repos.commit()

    curve = await repos.historical_equity_curve(baseline=0.0)

    assert [ts for ts, _ in curve] == [1_000, 3_000, 4_000]
    assert [eq for _, eq in curve] == pytest.approx([5.0, 4.0, 10.0])


@pytest.mark.asyncio
async def test_cagr_period_starts_at_first_fill(tmp_db):
    fills = [
        FillEvent(
            event_id="buy-1",
            ts=1_700_000_000_000,
            symbol="HYPE/USDC:USDC",
            side="buy",
            qty=1.0,
            price=100.0,
            pnl=0.0,
            position_side="long",
        ),
        FillEvent(
            event_id="sell-1",
            ts=1_700_086_400_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=1.0,
            price=101.0,
            pnl=1.0,
            position_side="flat",
        ),
    ]
    for fill in fills:
        await repos.insert_fill(fill, fill.model_dump())
    await repos.commit()

    snap = await compute_snapshot()

    expected_period_days = (snap.ts - fills[0].ts) / 86_400_000
    expected = compute_cagr(
        total_return_pct=(snap.total_pnl / snap.baseline) * 100,
        period_days=expected_period_days,
        last_year_return_pct=None,
    )

    assert snap.days_since_first_trade == pytest.approx(expected_period_days)
    assert snap.cagr == pytest.approx(expected.cagr)


@pytest.mark.asyncio
async def test_win_rate_counts_completed_position_cycles(tmp_db, monkeypatch):
    monkeypatch.setattr("app.config.settings.win_rate_start_ts_ms", None)

    fills = [
        FillEvent(
            event_id="cycle-1-buy",
            ts=1_700_000_000_000,
            symbol="HYPE/USDC:USDC",
            side="buy",
            qty=3.0,
            price=100.0,
            pnl=0.0,
            position_side="long",
        ),
        FillEvent(
            event_id="cycle-1-partial-win",
            ts=1_700_000_001_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=1.0,
            price=101.0,
            pnl=1.0,
            position_side="long",
        ),
        FillEvent(
            event_id="cycle-1-partial-loss",
            ts=1_700_000_002_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=2.0,
            price=99.0,
            pnl=-2.0,
            position_side="flat",
        ),
        FillEvent(
            event_id="cycle-2-buy",
            ts=1_700_000_003_000,
            symbol="HYPE/USDC:USDC",
            side="buy",
            qty=2.0,
            price=100.0,
            pnl=0.0,
            position_side="long",
        ),
        FillEvent(
            event_id="cycle-2-partial-win",
            ts=1_700_000_004_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=1.0,
            price=102.0,
            pnl=2.0,
            position_side="long",
        ),
        FillEvent(
            event_id="cycle-2-close-win",
            ts=1_700_000_005_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=1.0,
            price=103.0,
            pnl=3.0,
            position_side="flat",
        ),
    ]
    for fill in fills:
        await repos.insert_fill(fill, fill.model_dump())
    await repos.commit()

    snap = await compute_snapshot()

    assert snap.realized_pnl == pytest.approx(4.0)
    assert snap.closed_trades_count == 2
    assert snap.partial_exit_count == 2
    assert snap.win_rate == pytest.approx(50.0)
    assert snap.avg_win == pytest.approx(5.0)
    assert snap.avg_loss == pytest.approx(-1.0)
    assert snap.largest_win == pytest.approx(5.0)
    assert snap.largest_loss == pytest.approx(-1.0)


@pytest.mark.asyncio
async def test_win_rate_cutoff_applies_only_to_hyperliquid(tmp_db, monkeypatch):
    fills = [
        FillEvent(
            event_id="cycle-1-buy",
            ts=1_700_000_000_000,
            symbol="HYPE/USDC:USDC",
            side="buy",
            qty=1.0,
            price=100.0,
            pnl=0.0,
            position_side="long",
        ),
        FillEvent(
            event_id="cycle-1-close",
            ts=1_700_000_001_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=1.0,
            price=99.0,
            pnl=-1.0,
            position_side="flat",
        ),
        FillEvent(
            event_id="cycle-2-buy",
            ts=1_700_000_002_000,
            symbol="HYPE/USDC:USDC",
            side="buy",
            qty=1.0,
            price=100.0,
            pnl=0.0,
            position_side="long",
        ),
        FillEvent(
            event_id="cycle-2-close",
            ts=1_700_000_003_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=1.0,
            price=105.0,
            pnl=5.0,
            position_side="flat",
        ),
        FillEvent(
            event_id="cycle-3-buy",
            ts=1_700_000_004_000,
            symbol="HYPE/USDC:USDC",
            side="buy",
            qty=2.0,
            price=100.0,
            pnl=0.0,
            position_side="long",
        ),
        FillEvent(
            event_id="cycle-3-dca",
            ts=1_700_000_005_000,
            symbol="HYPE/USDC:USDC",
            side="buy",
            qty=1.0,
            price=99.0,
            pnl=0.0,
            position_side="long",
        ),
        FillEvent(
            event_id="cycle-3-partial",
            ts=1_700_000_006_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=1.0,
            price=102.0,
            pnl=2.0,
            position_side="long",
        ),
        FillEvent(
            event_id="cycle-3-close",
            ts=1_700_000_007_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=2.0,
            price=103.0,
            pnl=3.0,
            position_side="flat",
        ),
    ]
    for fill in fills:
        await repos.insert_fill(fill, fill.model_dump())
    await repos.commit()

    monkeypatch.setattr("app.config.settings.win_rate_start_ts_ms", 1_700_000_002_500)
    monkeypatch.setattr("app.config.settings.market_exchange", "hyperliquid")

    hyperliquid_snap = await compute_snapshot()

    assert hyperliquid_snap.realized_pnl == pytest.approx(9.0)
    assert hyperliquid_snap.opens_count == 1
    assert hyperliquid_snap.dca_count == 1
    assert hyperliquid_snap.closed_trades_count == 1
    assert hyperliquid_snap.partial_exit_count == 1
    assert hyperliquid_snap.win_rate == pytest.approx(100.0)
    assert hyperliquid_snap.avg_win == pytest.approx(5.0)
    assert hyperliquid_snap.avg_loss == pytest.approx(0.0)

    monkeypatch.setattr("app.config.settings.market_exchange", "lighter")

    lighter_snap = await compute_snapshot()

    assert lighter_snap.realized_pnl == pytest.approx(9.0)
    assert lighter_snap.opens_count == 3
    assert lighter_snap.dca_count == 1
    assert lighter_snap.closed_trades_count == 3
    assert lighter_snap.partial_exit_count == 1
    assert lighter_snap.win_rate == pytest.approx(2 / 3 * 100)
    assert lighter_snap.avg_win == pytest.approx(5.0)
    assert lighter_snap.avg_loss == pytest.approx(-1.0)


@pytest.mark.asyncio
async def test_trading_fees_estimated_on_hyperliquid_only(tmp_db, monkeypatch):
    fills = [
        FillEvent(
            event_id="buy-1",
            ts=1_700_000_000_000,
            symbol="HYPE/USDC:USDC",
            side="buy",
            qty=1.0,
            price=100.0,
            pnl=0.0,
            position_side="long",
        ),
        FillEvent(
            event_id="sell-1",
            ts=1_700_000_001_000,
            symbol="HYPE/USDC:USDC",
            side="sell",
            qty=1.0,
            price=105.0,
            pnl=5.0,
            position_side="flat",
        ),
    ]
    for fill in fills:
        await repos.insert_fill(fill, fill.model_dump())
    await repos.commit()

    # |1.0*100| + |1.0*105| = 205 notional across both fills.
    expected_volume = 205.0
    monkeypatch.setattr("app.config.settings.live_start_ts_ms", None)
    monkeypatch.setattr("app.config.settings.trading_fee_rate", 0.00003)

    monkeypatch.setattr("app.config.settings.market_exchange", "hyperliquid")
    hl_snap = await compute_snapshot()
    assert hl_snap.total_volume_usd == pytest.approx(expected_volume)
    assert hl_snap.total_trading_fees_usd == pytest.approx(expected_volume * 0.00003)

    # Lighter charges no trading fees — estimate must be exactly zero.
    monkeypatch.setattr("app.config.settings.market_exchange", "lighter")
    lighter_snap = await compute_snapshot()
    assert lighter_snap.total_volume_usd == pytest.approx(expected_volume)
    assert lighter_snap.total_trading_fees_usd == 0.0
