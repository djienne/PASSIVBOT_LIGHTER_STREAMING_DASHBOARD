"""Background task (Hyperliquid): publish the current funding rate and the
total realized funding paid, refreshed hourly.

Hyperliquid settles funding once an hour and only serves a limited recent
window of `userFunding` events, so we persist every event we see to a local
JSON archive (next to the SQLite DB, under the persisted /data volume) and
compute the running total from the accumulated archive — the window never
erases old payments once we've captured them.

Funding events are deduplicated by ``(coin, time)``: Hyperliquid leaves the
per-event ``hash`` as all-zeros for funding, so the (coin, funding-hour) pair
is the natural key.

On startup we run once immediately (so the UI has a value on first page-load),
then every hour at ~2 minutes past the hour (to let Hyperliquid close out the
previous funding tick).
"""

from __future__ import annotations

import asyncio
import json
import os
import time

from ..config import settings
from ..envelope import now_ms
from ..events.bus import bus
from ..logging import log
from ..market.hyperliquid_rest import fetch_current_funding, fetch_user_funding
from ..market.hyperliquid_ws import ws_client
from ..models import FundingTotal
from ..persistence import repos


def _event_key(e: dict) -> tuple[str, int]:
    return (str(e.get("coin", "")), int(e.get("time", 0)))


class HyperliquidFundingCollector:
    def _load_archive(self) -> dict[tuple[str, int], dict]:
        path = settings.funding_archive_path
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("funding_hl: archive read failed; starting fresh", error=str(exc))
            return {}
        events = raw.get("events") if isinstance(raw, dict) else None
        if not isinstance(events, list):
            return {}
        out: dict[tuple[str, int], dict] = {}
        for e in events:
            if isinstance(e, dict) and "time" in e:
                out[_event_key(e)] = e
        return out

    def _save_archive(self, events: list[dict]) -> None:
        path = settings.funding_archive_path
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"updated_ts": now_ms(), "events": events}
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)  # atomic on the same filesystem

    async def _refresh_current(self) -> None:
        snap = await fetch_current_funding()
        if snap is None:
            return
        ws_client.latest_funding = snap
        await bus.publish("funding.update", snap)
        log.info("funding_hl: current rate", apr_pct=round(snap.annualized_apr_pct, 4))

    async def _refresh_total(self) -> None:
        archive = self._load_archive()
        fills = await repos.all_fills(settings.live_start_ts_ms)
        earliest_fill_ms = min((f.ts for f in fills), default=None)

        # Fetch from just after the newest archived event; on the first run
        # (empty archive) start from the first post-cutoff fill so we grab
        # whatever recent window Hyperliquid still serves.
        if archive:
            start_ms = max(t for _, t in archive.keys()) + 1
        elif earliest_fill_ms is not None:
            start_ms = earliest_fill_ms - 3_600_000  # pad one hour back
        else:
            log.info("funding_hl: no fills or archive yet, skipping total")
            return

        new_events = await fetch_user_funding(start_ms=start_ms)
        for e in new_events:
            archive[_event_key(e)] = e

        merged = sorted(archive.values(), key=lambda e: e["time"])
        self._save_archive(merged)

        # Respect the live-trading cutoff for the displayed total (consistent
        # with realized PnL / volume). Hyperliquid `usdc` is NEGATIVE when we
        # paid; our convention is positive = we paid, so negate the sum.
        # Only count the configured market's coin — userFunding returns every
        # coin the account ever held; the archive keeps them all, the displayed
        # total must not. (Live archive events use the namespaced "xyz:SP500".)
        cutoff = settings.live_start_ts_ms or 0
        counted_coins = {
            settings.market_coin.lower(),
            settings.market_coin.split(":")[-1].lower(),
            settings.symbol.lower(),
        }
        counted = [
            e
            for e in merged
            if int(e["time"]) >= cutoff and str(e.get("coin", "")).lower() in counted_coins
        ]
        total_paid = -sum(float(e["usdc"]) for e in counted)
        start_ts = int(counted[0]["time"]) if counted else int(earliest_fill_ms or now_ms())
        hours_covered = (now_ms() - start_ts) // 3_600_000 if counted else 0

        total = FundingTotal(
            ts=now_ms(),
            start_ts=start_ts,
            total_paid_usd=round(total_paid, 4),
            samples_count=len(counted),
            hours_covered=int(hours_covered),
            method="user_funding",
        )
        ws_client.latest_funding_total = total
        await bus.publish("funding_total.update", total)
        log.info(
            "funding_hl: total refreshed",
            total_usd=total.total_paid_usd,
            samples=total.samples_count,
            new=len(new_events),
        )

    async def _refresh_once(self) -> None:
        await self._refresh_current()
        await self._refresh_total()

    async def run(self) -> None:
        log.info("funding_hl: starting")
        await asyncio.sleep(20)  # let the collector bootstrap fills first
        try:
            await self._refresh_once()
        except Exception as exc:  # noqa: BLE001
            log.warning("funding_hl: initial refresh failed", error=str(exc))

        while True:
            # Sleep until 2 min past the next hour.
            now = time.time()
            next_hour = (int(now) // 3600 + 1) * 3600
            wait = max(60, next_hour - int(now) + 120)
            await asyncio.sleep(wait)
            try:
                await self._refresh_once()
            except Exception as exc:  # noqa: BLE001
                log.warning("funding_hl: refresh failed", error=str(exc))


estimator = HyperliquidFundingCollector()
