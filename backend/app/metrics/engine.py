"""Metrics engine.

Driven by a 5-minute equity sampler + event-triggered recomputes (on fill,
new candle, position update, balance update). Publishes `metrics.update`
events on the bus when the snapshot changes materially.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from ..envelope import now_ms
from ..events.bus import bus
from ..config import settings
from ..logging import log
from ..models import FillEvent, MetricsSnapshot
from ..persistence import repos
from .cagr import compute_cagr
from .pnl import current_position_from_fills, reconstruct_pnl_from_fills
from .risk import drawdown, exposure_pct, sharpe_from_equity


@dataclass
class _MarketRef:
    mark_price: float = 0.0


@dataclass(frozen=True)
class _TradeStats:
    win_rate: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    largest_win: float = 0.0
    largest_loss: float = 0.0
    opens_count: int = 0
    dca_count: int = 0
    closed_trades_count: int = 0
    partial_exit_count: int = 0


market = _MarketRef()


async def on_ticker(price: float) -> None:
    market.mark_price = price


def _completed_cycle_stats(fills: list[FillEvent], *, win_rate_start_ts_ms: int | None = None) -> _TradeStats:
    running_size = 0.0
    cycle_pnl = 0.0
    cycle_pnls: list[tuple[int, float]] = []
    cycle_included = True
    opens_count = 0
    dca_count = 0
    closed_trades_count = 0
    partial_exit_count = 0

    for f in sorted(fills, key=lambda x: (x.ts, x.event_id)):
        if f.side == "buy":
            if running_size <= 1e-9:
                cycle_included = win_rate_start_ts_ms is None or f.ts >= win_rate_start_ts_ms
                if cycle_included:
                    opens_count += 1
                cycle_pnl = 0.0
            else:
                if cycle_included:
                    dca_count += 1
            running_size += f.qty
            continue

        if running_size <= 1e-9:
            orphan_included = win_rate_start_ts_ms is None or f.ts >= win_rate_start_ts_ms
            if orphan_included:
                closed_trades_count += 1
            if orphan_included and f.pnl != 0:
                cycle_pnls.append((f.ts, f.pnl))
            cycle_pnl = 0.0
            running_size = 0.0
            cycle_included = True
            continue

        running_size = max(0.0, running_size - min(f.qty, running_size))
        cycle_pnl += f.pnl
        if running_size <= 1e-9:
            running_size = 0.0
            if cycle_included:
                closed_trades_count += 1
            if cycle_included and cycle_pnl != 0:
                cycle_pnls.append((f.ts, cycle_pnl))
            cycle_pnl = 0.0
            cycle_included = True
        else:
            if cycle_included:
                partial_exit_count += 1

    completed_cycle_pnls = [pnl for _, pnl in cycle_pnls]
    wins = [pnl for pnl in completed_cycle_pnls if pnl > 0]
    losses = [pnl for pnl in completed_cycle_pnls if pnl < 0]
    win_rate = (len(wins) / len(completed_cycle_pnls) * 100) if completed_cycle_pnls else 0.0
    return _TradeStats(
        win_rate=win_rate,
        avg_win=sum(wins) / len(wins) if wins else 0.0,
        avg_loss=sum(losses) / len(losses) if losses else 0.0,
        largest_win=max(wins) if wins else 0.0,
        largest_loss=min(losses) if losses else 0.0,
        opens_count=opens_count,
        dca_count=dca_count,
        closed_trades_count=closed_trades_count,
        partial_exit_count=partial_exit_count,
    )


async def compute_snapshot() -> MetricsSnapshot:
    fills = await repos.all_fills(settings.live_start_ts_ms)
    # Prefer recorded pnl; fall back to reconstruction when all zeros (Lighter quirk).
    if fills and all(f.pnl == 0 for f in fills):
        fills = reconstruct_pnl_from_fills(fills)

    baseline = (await repos.resolve_starting_capital()).value
    realized = sum(f.pnl for f in fills)

    pos = current_position_from_fills(fills)
    # Mark price fallback chain: live WS ticker → latest persisted 1m candle
    # close (seeded from REST before the metrics loop starts, so it survives
    # restarts) → last fill price. The last-fill fallback alone can be hours
    # stale and used to mint phantom equity points right after a restart.
    mark = (
        market.mark_price
        or (await repos.latest_candle_close())
        or (fills[-1].price if fills else 0.0)
    )
    unrealized = pos.size * (mark - pos.avg_entry) if pos.size > 0 else 0.0

    total_pnl = realized + unrealized
    equity = baseline + total_pnl
    return_pct = (total_pnl / baseline) * 100 if baseline > 0 else 0.0
    ts_now = now_ms()

    # Fill-derived equity path for Sharpe and cold-start fallback drawdown.
    fill_curve: list[tuple[int, float]] = []
    cum = 0.0
    for f in fills:
        cum += f.pnl
        fill_curve.append((f.ts, baseline + cum))
    if fill_curve:
        fill_curve.append((ts_now, baseline + cum + unrealized))

    # Max drawdown should only worsen over time. Once we have persisted equity
    # samples in `metrics_snapshots`, compute drawdown from that sampled history
    # instead of only the current live point, which can recover and make the
    # displayed drawdown appear to shrink.
    historical_curve = await repos.historical_equity_curve(baseline)
    if historical_curve:
        dd_curve = [pt for pt in fill_curve if pt[0] < historical_curve[0][0]]
        dd_curve.extend(historical_curve)
        if not dd_curve or ts_now > dd_curve[-1][0] or abs(dd_curve[-1][1] - equity) > 1e-9:
            dd_curve.append((ts_now, equity))
    else:
        dd_curve = fill_curve

    dd = drawdown(dd_curve)
    # Sharpe is computed from the mark-to-market equity curve — total capital
    # INCLUDING unrealized PnL — sampled on a ~5-minute grid. historical_curve
    # comes from the persisted 5-minute metrics snapshots (baseline + total_pnl,
    # so unrealized is already baked in). sharpe_from_equity() resamples it onto
    # a fixed 5-min grid before computing returns. Falls back to the fill-derived
    # curve only before any snapshots exist (cold start).
    sharpe_curve = historical_curve if historical_curve else fill_curve
    sharpe = sharpe_from_equity(sharpe_curve, interval_seconds=300) if sharpe_curve else 0.0

    trade_stats = _completed_cycle_stats(
        fills,
        win_rate_start_ts_ms=(
            settings.win_rate_start_ts_ms
            if settings.market_exchange == "hyperliquid"
            else None
        ),
    )

    if fills:
        period_ms = ts_now - min(f.ts for f in fills)
        period_days = period_ms / 86_400_000
        last_trade_days = (ts_now - max(f.ts for f in fills)) / 86_400_000
    else:
        period_days = 0.0
        last_trade_days = 0.0

    # CAGR intentionally starts at the first fill: before the first trade
    # there is no trading period to annualize.
    cagr = compute_cagr(
        total_return_pct=return_pct,
        period_days=period_days,
        last_year_return_pct=None,  # extended when history >= 1y
    )

    pos_value = pos.size * mark
    exp = exposure_pct(pos_value, equity)

    # Total notional traded across all fills (buys + sells). Sum of |qty| * price.
    total_volume_usd = sum(abs(f.qty) * f.price for f in fills)
    # Estimated cumulative trading fees. Hyperliquid commissions aren't in the
    # bot's pnls cache; estimate them as a flat rate * notional (all-maker).
    # Zero on Lighter, which charges no trading fees.
    total_trading_fees_usd = (
        total_volume_usd * settings.trading_fee_rate
        if settings.market_exchange == "hyperliquid"
        else 0.0
    )
    snap = MetricsSnapshot(
        ts=ts_now,
        symbol=settings.ccxt_symbol,
        market_exchange=settings.market_exchange,
        baseline=baseline,
        realized_pnl=realized,
        unrealized_pnl=unrealized,
        total_pnl=total_pnl,
        return_pct=return_pct,
        max_drawdown=dd.max_drawdown,
        max_drawdown_pct=dd.max_drawdown_pct,
        sharpe=sharpe,
        win_rate=trade_stats.win_rate,
        avg_win=trade_stats.avg_win,
        avg_loss=trade_stats.avg_loss,
        largest_win=trade_stats.largest_win,
        largest_loss=trade_stats.largest_loss,
        exposure_pct=exp,
        days_since_first_trade=period_days,
        days_since_last_trade=last_trade_days,
        total_volume_usd=total_volume_usd,
        total_trading_fees_usd=total_trading_fees_usd,
        opens_count=trade_stats.opens_count,
        dca_count=trade_stats.dca_count,
        closed_trades_count=trade_stats.closed_trades_count,
        partial_exit_count=trade_stats.partial_exit_count,
        cagr=cagr.cagr,
        cagr_label=cagr.label,
    )
    return snap


async def _compute_publish_metrics(*, persist: bool) -> bool:
    # Mirror compute_snapshot's cutoff so the "any fills yet?" guard reflects
    # real (post-cutoff) trades, not leftover test fills.
    fills = await repos.all_fills(settings.live_start_ts_ms)
    if not fills:
        return False
    snap = await compute_snapshot()
    if persist:
        async with repos.transaction():
            await repos.save_metrics(snap)
    await bus.publish("metrics.update", snap)
    return True


async def _periodic_metrics_loop() -> None:
    """5-minute sampler - recompute, persist, and publish on a cadence.

    Skips persisting the snapshot while the fill DB is still empty —
    otherwise the cold-start sample (realized=$0, equity=$baseline) sticks
    around in the equity curve and becomes a phantom "peak" that makes
    subsequent drawdown look catastrophic relative to nothing.
    """
    while True:
        try:
            # Don't persist a sample while no price source exists at all
            # (WS ticker not yet connected AND the REST candle bootstrap
            # failed): the mark would fall back to the last fill price and
            # write a mispriced equity point into the curve.
            if market.mark_price <= 0 and await repos.latest_candle_close() is None:
                log.info("metrics_loop: no mark price source yet, waiting")
                await asyncio.sleep(15)
                continue
            if not await _compute_publish_metrics(persist=True):
                log.info("metrics_loop: no fills yet, waiting for collector")
                await asyncio.sleep(15)
                continue
        except Exception as exc:  # noqa: BLE001
            log.error("metrics_loop: error", error=str(exc))
        await asyncio.sleep(300)


async def _event_metrics_loop() -> None:
    last_market_publish = 0.0
    async for topic, _payload in bus.subscribe("fill", "candle.update", "candle.new", "balance.update"):
        try:
            persist = topic == "fill"
            if topic in ("candle.update", "candle.new"):
                now = time.monotonic()
                if now - last_market_publish < 3.0:
                    continue
                last_market_publish = now
            await _compute_publish_metrics(persist=persist)
        except Exception as exc:  # noqa: BLE001
            log.error("metrics_loop: event recompute failed", topic=topic, error=str(exc))


async def metrics_loop() -> None:
    """Run periodic persisted samples plus event-triggered live recomputes."""
    log.info("metrics_loop: starting")
    await asyncio.gather(_periodic_metrics_loop(), _event_metrics_loop())
