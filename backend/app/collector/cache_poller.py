"""Polls the single authoritative pnls JSON on the VPS.

Strategy
--------
1. Every ``POLL_INTERVAL_SECONDS`` while active, read the remote file mtime + size.
2. If both are unchanged, skip (cheap cache-friendly stat).
3. If either stat value changed, read the whole file and SHA256 it.
4. If the hash changed, parse + insert idempotently. New fills emit both
   `fill` and `timeline.append` events on the bus.
5. After a quiet window, back off to ``POLL_IDLE_INTERVAL_SECONDS`` until the
   remote file changes again.

The pnls JSON is tiny (tens of KB) so full-file reads are fine. For very
large files we could switch to trailing-read via `tail_bytes`, but there's
no need yet.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time

from ..config import settings
from ..envelope import now_ms
from ..events.bus import bus
from ..logging import log
from ..models import FillEvent, TimelineEvent
from ..persistence import repos
from .dedupe import LRUSet
from .parsers import fill_matches_configured_market, parse_fill_record
from .ssh_client import SSHTransport
from .trade_classifier import timeline_events_from_fills


class CachePoller:
    def __init__(self, transport: SSHTransport) -> None:
        self.t = transport
        self._seen = LRUSet(10_000)
        self._last_hash: str | None = None
        self._last_mtime_ms: int | None = None
        self._last_size: int | None = None
        self._last_sync_ts: int = 0
        self._last_remote_change_monotonic: float = time.monotonic()
        self._last_poll_failed: bool = False

    @property
    def last_sync_ts(self) -> int:
        return self._last_sync_ts

    def _mark_remote_changed(self) -> None:
        self._last_remote_change_monotonic = time.monotonic()

    def _is_idle(self) -> bool:
        return (
            time.monotonic() - self._last_remote_change_monotonic
            >= settings.poll_active_window_seconds
        )

    def _poll_mode(self) -> str:
        if self._last_poll_failed:
            return "error_backoff"
        return "idle" if self._is_idle() else "active"

    def next_sleep_interval(self) -> float:
        if self._last_poll_failed or self._is_idle():
            return settings.poll_idle_interval_seconds
        return settings.poll_interval_seconds

    async def _backfill_seen_from_db(self) -> None:
        for f in await repos.all_fills():
            self._seen.add(f.event_id)

    async def poll_once(self) -> int:
        """Returns the number of new fills ingested in this pass."""
        remote = settings.pnls_remote_path
        try:
            mtime_ms, size = await self.t.file_stat(remote)
        except Exception as exc:  # noqa: BLE001
            self._last_poll_failed = True
            log.warning("cache_poller: stat failed", error=str(exc))
            return 0

        if (
            self._last_size is not None
            and self._last_mtime_ms is not None
            and size == self._last_size
            and mtime_ms == self._last_mtime_ms
        ):
            self._last_poll_failed = False
            return 0

        try:
            raw = await self.t.read_file(remote)
        except Exception as exc:  # noqa: BLE001
            self._last_poll_failed = True
            log.warning("cache_poller: read failed", error=str(exc))
            return 0
        self._last_poll_failed = False

        digest = hashlib.sha256(raw).hexdigest()
        if digest == self._last_hash:
            self._last_size = size
            self._last_mtime_ms = mtime_ms
            self._mark_remote_changed()
            return 0

        try:
            records = json.loads(raw)
        except json.JSONDecodeError as exc:
            log.warning("cache_poller: json parse failed", error=str(exc))
            return 0
        if not isinstance(records, list):
            log.warning("cache_poller: expected a JSON array", kind=type(records).__name__)
            return 0

        pending: list[tuple[FillEvent, dict]] = []
        batch_seen: set[str] = set()
        for rec in records:
            try:
                fill = parse_fill_record(rec)
            except Exception as exc:  # noqa: BLE001
                log.warning("cache_poller: parse_fill_record failed", error=str(exc), rec=rec)
                continue
            if not fill_matches_configured_market(rec, fill):
                continue
            if fill.event_id in self._seen or fill.event_id in batch_seen:
                continue
            batch_seen.add(fill.event_id)
            pending.append((fill, rec))

        known_fills = await repos.all_fills()
        timeline_by_id = timeline_events_from_fills([
            *known_fills,
            *(fill for fill, _ in pending),
        ])

        published: list[tuple[int, FillEvent, TimelineEvent]] = []
        try:
            async with repos.transaction():
                for fill, rec in pending:
                    inserted = await repos.insert_fill(fill, rec)
                    if not inserted:
                        continue
                    tl = timeline_by_id[fill.event_id]
                    cursor = await repos.next_cursor()
                    tl_inserted = await repos.insert_timeline(tl, cursor)
                    if tl_inserted:
                        published.append((cursor, fill, tl))
        except Exception as exc:  # noqa: BLE001
            log.warning("cache_poller: write failed", error=str(exc))
            return 0

        self._last_hash = digest
        self._last_size = size
        self._last_mtime_ms = mtime_ms
        self._last_sync_ts = now_ms()
        self._mark_remote_changed()
        for event_id in batch_seen:
            self._seen.add(event_id)

        for cursor, fill, tl in published:
            await bus.publish("fill", fill)
            await bus.publish("timeline.append", (cursor, tl))

        new_count = len(published)
        if new_count:
            log.info("cache_poller: ingested new fills", count=new_count)
        return new_count

    async def run(self) -> None:
        await self._backfill_seen_from_db()
        log.info(
            "cache_poller: starting",
            active_interval=settings.poll_interval_seconds,
            idle_interval=settings.poll_idle_interval_seconds,
            active_window=settings.poll_active_window_seconds,
            compressed_reads=settings.ssh_compress_file_reads,
        )
        last_mode: str | None = None
        while True:
            try:
                await self.poll_once()
            except Exception as exc:  # noqa: BLE001
                self._last_poll_failed = True
                log.error("cache_poller: loop error", error=str(exc))
            mode = self._poll_mode()
            interval = self.next_sleep_interval()
            if mode != last_mode:
                log.info("cache_poller: mode changed", mode=mode, next_poll_interval=interval)
                last_mode = mode
            await asyncio.sleep(interval)
