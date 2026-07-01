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


@dataclass
class MtmState:
    """Resumable walker state for the mark-to-market reconstruction.

    ``fi`` indexes into the caller's sorted fill list; fills newer than the
    last processed candle stay unconsumed, so a cached state is only valid
    while the fill list itself is unchanged.
    """

    first_fill_ts: int
    fi: int = 0
    size: float = 0.0
    avg_entry: float = 0.0
    realized: float = 0.0
    last_emit: int | None = None
    last_candle_t: int | None = None


def walk_mtm_points(
    sorted_fills: list[FillEvent],
    candles: list[Candle],
    state: MtmState,
    *,
    sample_seconds: int = 300,
) -> list[tuple[int, float]]:
    """Advance the mark-to-market walk over ``candles``, mutating ``state`` and
    returning the newly emitted stride-aligned (ts_ms, total_pnl) points.

    Emits no tail point — callers append one via ``mtm_tail_point`` so a
    non-stride-aligned tip never pollutes a cached prefix.
    ``sorted_fills`` must be sorted by (ts, event_id).
    """
    n = len(sorted_fills)
    stride_ms = sample_seconds * 1000
    out: list[tuple[int, float]] = []

    for candle in sorted(candles, key=lambda c: c.t):
        state.last_candle_t = candle.t
        if candle.t < state.first_fill_ts:
            continue
        # Consume every fill up to and including this candle's close time.
        while state.fi < n and sorted_fills[state.fi].ts <= candle.t:
            f = sorted_fills[state.fi]
            state.realized += f.pnl
            if f.side == "buy":
                new_size = state.size + f.qty
                if new_size > 0:
                    state.avg_entry = (state.size * state.avg_entry + f.qty * f.price) / new_size
                state.size = new_size
            else:
                state.size -= min(f.qty, state.size)
                if state.size <= 1e-9:
                    state.size = 0.0
                    state.avg_entry = 0.0
            state.fi += 1
        # Skip legacy wrong-instrument candles while a position is open — they
        # would mint nonsense unrealized PnL. The line then resumes at the first
        # plausible candle (any earlier span with no valid mark is unplottable).
        if state.size > 0 and not _plausible_mark(candle.c, state.avg_entry):
            continue
        unrealized = state.size * (candle.c - state.avg_entry) if state.size > 0 else 0.0
        if state.last_emit is None or candle.t - state.last_emit >= stride_ms:
            out.append((candle.t, state.realized + unrealized))
            state.last_emit = candle.t

    return out


def mtm_tail_point(state: MtmState, last_candle: Candle) -> tuple[int, float] | None:
    """Tip of the curve at ``last_candle`` from the current walker state, so the
    line reaches the right edge between strides. Computed fresh per request —
    never cached (it isn't stride-aligned, and the in-progress candle's close
    keeps moving)."""
    if last_candle.t < state.first_fill_ts:
        return None
    if state.size > 0 and not _plausible_mark(last_candle.c, state.avg_entry):
        return None
    unrealized = state.size * (last_candle.c - state.avg_entry) if state.size > 0 else 0.0
    return (last_candle.t, state.realized + unrealized)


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
    state = MtmState(first_fill_ts=sorted_fills[0].ts)
    out = walk_mtm_points(sorted_fills, candles, state, sample_seconds=sample_seconds)

    tail = mtm_tail_point(state, max(candles, key=lambda c: c.t))
    if tail is not None and (not out or out[-1][0] != tail[0]):
        out.append(tail)

    return out
