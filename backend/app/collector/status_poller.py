"""Polls JSON run status files produced by the Hyperliquid bot runtime."""

from __future__ import annotations

import asyncio
import json

from ..config import settings
from ..envelope import now_ms
from ..events.bus import bus
from ..logging import log
from ..models import BalanceSnapshot, HealthSnapshot, OrderAggregate
from ..persistence import repos


class BotStatusPoller:
    def __init__(self, transport) -> None:  # type: ignore[no-untyped-def]
        self.t = transport

    async def poll_once(self) -> int:
        try:
            status_raw = await self.t.read_file(settings.status_remote_path)
            try:
                engine_raw = await self.t.read_file(settings.engine_status_remote_path)
            except Exception:  # noqa: BLE001
                engine_raw = b"{}"
            poll_ok_ts = now_ms()
        except Exception as exc:  # noqa: BLE001
            log.warning("status_poller: read failed", error=str(exc))
            return 0

        try:
            status = json.loads(status_raw)
            engine_status = json.loads(engine_raw)
        except json.JSONDecodeError as exc:
            log.warning("status_poller: json parse failed", error=str(exc))
            return 0
        if not isinstance(status, dict):
            return 0
        if not isinstance(engine_status, dict):
            engine_status = {}

        snapshot_ts = _freshest_snapshot_ts(status, engine_status, fallback=poll_ok_ts)
        uptime_seconds = _uptime_seconds(status, snapshot_ts)
        ws_state = engine_status.get("ws_state") if isinstance(engine_status, dict) else None
        ws_connected = _ws_connected(ws_state)

        health = HealthSnapshot(
            ts=snapshot_ts,
            last_poll_ok=poll_ok_ts,
            vps_sync_age_ms=max(0, poll_ok_ts - snapshot_ts),
            bot_uptime_seconds=uptime_seconds,
            bot_errors=0 if not status.get("trip_reasons") else len(status.get("trip_reasons") or []),
            bot_ws_reconnects=_int_or_none(ws_state.get("reconnects")) if isinstance(ws_state, dict) else 0,
            bot_rate_limits=0,
            ws_connected=ws_connected,
        )
        balance_value = _float_or_none(status.get("equity"))
        if balance_value is None:
            balance_value = _float_or_none(engine_status.get("account_equity")) or _float_or_none(engine_status.get("balance"))
        balance = BalanceSnapshot(snapshot_ts=snapshot_ts, balance=balance_value) if balance_value is not None else None
        agg = OrderAggregate(
            snapshot_ts=snapshot_ts,
            orders_placed=0,
            orders_cancelled=0,
            fills_count=_int_or_none(status.get("fills_total")) or 0,
        )

        try:
            async with repos.transaction():
                await repos.save_health(health)
                if balance is not None:
                    await repos.upsert_balance(balance)
                await repos.upsert_order_aggregate(agg)
        except Exception as exc:  # noqa: BLE001
            log.warning("status_poller: write failed", error=str(exc))
            return 0

        await bus.publish("health.update", health)
        if balance is not None:
            await bus.publish("balance.update", balance)
        await bus.publish("order.update", agg)
        return 1

    async def run(self) -> None:
        log.info("status_poller: starting", interval=settings.health_log_poll_interval_seconds)
        while True:
            try:
                await self.poll_once()
            except Exception as exc:  # noqa: BLE001
                log.error("status_poller: error", error=str(exc))
            await asyncio.sleep(settings.health_log_poll_interval_seconds)


def _int_or_none(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _float_or_none(value: object) -> float | None:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _freshest_snapshot_ts(status: dict, engine_status: dict, *, fallback: int) -> int:
    candidates = [
        _int_or_none(status.get("ts_ms")),
        _int_or_none(engine_status.get("timestamp_ms")),
    ]
    valid = [ts for ts in candidates if ts is not None and ts > 0]
    return max(valid) if valid else fallback


def _uptime_seconds(status: dict, snapshot_ts: int) -> int | None:
    uptime_min = _float_or_none(status.get("uptime_min"))
    if uptime_min is not None:
        return int(uptime_min * 60)
    run_start_ms = _int_or_none(status.get("run_start_ms"))
    if run_start_ms is not None:
        return max(0, (snapshot_ts - run_start_ms) // 1000)
    return None


def _ws_connected(ws_state: object) -> bool:
    if not isinstance(ws_state, dict):
        return True
    return bool(ws_state.get("enabled", True) and ws_state.get("subscribed", True) and not ws_state.get("blocked", False))
