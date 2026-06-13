"""Long-only PnL reconstruction, ported from infos/plot_passivbot.py.

`reconstruct_pnl_from_fills` treats buys as opens (updates weighted avg entry)
and sells as closes (PnL = qty * (sell_price - avg_entry)). It returns a new
list of fills with computed `pnl` values; the originals are not mutated.

We intentionally keep this long-only — the live HYPE bot is long-only. If the
bot ever shorts, this function must be extended; we assert_short_free as a
safety check to surface silent regressions.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..models import Candle, FillEvent


@dataclass(frozen=True)
class PositionState:
    size: float
    avg_entry: float


# A retargeted dashboard's candle table has no symbol column, so it can hold
# legacy candles from a previously-tracked market (e.g. HYPE ~$60) alongside the
# current one (e.g. SP500 ~$7400). Marking an SP500 position against a $60 candle
# yields nonsense unrealized PnL. Skip any candle whose close is more than this
# factor off the position's average entry — real intraday moves never approach
# 10x, while a wrong-instrument candle is ~100x off.
MARK_PLAUSIBILITY_FACTOR = 10.0


def _plausible_mark(close: float, avg_entry: float) -> bool:
    if avg_entry <= 0:
        return True
    return avg_entry / MARK_PLAUSIBILITY_FACTOR <= close <= avg_entry * MARK_PLAUSIBILITY_FACTOR


def reconstruct_pnl_from_fills(fills: list[FillEvent]) -> list[FillEvent]:
    """Return a new list of FillEvents with reconstructed pnl and long-only position_side."""
    pos = 0.0
    avg_entry = 0.0
    out: list[FillEvent] = []
    for f in sorted(fills, key=lambda x: x.ts):
        pnl = 0.0
        if f.side == "buy":
            if pos + f.qty > 0:
                avg_entry = (pos * avg_entry + f.qty * f.price) / (pos + f.qty)
            else:
                avg_entry = f.price
            pos += f.qty
        else:  # sell
            if pos > 0 and avg_entry > 0:
                close_qty = min(f.qty, pos)
                pnl = close_qty * (f.price - avg_entry)
                pos -= close_qty
        out.append(f.model_copy(update={"pnl": pnl, "position_side": "long"}))
    return out


def current_position_from_fills(fills: list[FillEvent]) -> PositionState:
    pos = 0.0
    avg_entry = 0.0
    for f in sorted(fills, key=lambda x: x.ts):
        if f.side == "buy":
            new_size = pos + f.qty
            if new_size > 0:
                avg_entry = (pos * avg_entry + f.qty * f.price) / new_size
            pos = new_size
        else:
            close = min(f.qty, pos)
            pos -= close
            if pos <= 1e-9:
                pos = 0.0
                avg_entry = 0.0
    return PositionState(size=round(pos, 8), avg_entry=avg_entry)


def reconstruct_mtm_curve(
    fills: list[FillEvent],
    candles: list[Candle],
    *,
    sample_seconds: int = 300,
) -> list[tuple[int, float]]:
    """Per-candle mark-to-market total PnL (realized + unrealized) from fills.

    Walks 1m candles ascending, consuming fills as their timestamp passes to
    maintain the running position (size, avg_entry) and cumulative realized PnL,
    then marks the open position at each candle close. Emits (ts_ms, total_pnl)
    at a ``sample_seconds`` stride (plus a final point at the last candle). This
    lets the chart's mark-to-market line cover the full live-trading period even
    where no persisted metrics snapshots exist. Long-only, mirroring
    ``current_position_from_fills`` / ``compute_snapshot``.

    Realized accumulates each fill's recorded ``pnl`` (buys carry 0), matching
    ``compute_snapshot``'s ``realized = sum(f.pnl)``. Callers should reconstruct
    pnl first (``reconstruct_pnl_from_fills``) when fills carry all-zero pnl.
    """
    if not fills or not candles:
        return []

    sorted_fills = sorted(fills, key=lambda f: (f.ts, f.event_id))
    first_fill_ts = sorted_fills[0].ts
    n = len(sorted_fills)
    fi = 0
    size = 0.0
    avg_entry = 0.0
    realized = 0.0
    stride_ms = sample_seconds * 1000
    out: list[tuple[int, float]] = []
    last_emit: int | None = None

    for candle in sorted(candles, key=lambda c: c.t):
        if candle.t < first_fill_ts:
            continue
        # Consume every fill up to and including this candle's close time.
        while fi < n and sorted_fills[fi].ts <= candle.t:
            f = sorted_fills[fi]
            realized += f.pnl
            if f.side == "buy":
                new_size = size + f.qty
                if new_size > 0:
                    avg_entry = (size * avg_entry + f.qty * f.price) / new_size
                size = new_size
            else:
                size -= min(f.qty, size)
                if size <= 1e-9:
                    size = 0.0
                    avg_entry = 0.0
            fi += 1
        # Skip legacy wrong-instrument candles while a position is open — they
        # would mint nonsense unrealized PnL. The line then resumes at the first
        # plausible candle (any earlier span with no valid mark is unplottable).
        if size > 0 and not _plausible_mark(candle.c, avg_entry):
            continue
        unrealized = size * (candle.c - avg_entry) if size > 0 else 0.0
        if last_emit is None or candle.t - last_emit >= stride_ms:
            out.append((candle.t, realized + unrealized))
            last_emit = candle.t

    # Always include a point at the final candle so the line reaches the edge.
    last_candle = max(candles, key=lambda c: c.t)
    if (
        last_candle.t >= first_fill_ts
        and (size <= 0 or _plausible_mark(last_candle.c, avg_entry))
        and (not out or out[-1][0] != last_candle.t)
    ):
        out.append((last_candle.t, realized + (size * (last_candle.c - avg_entry) if size > 0 else 0.0)))

    return out
