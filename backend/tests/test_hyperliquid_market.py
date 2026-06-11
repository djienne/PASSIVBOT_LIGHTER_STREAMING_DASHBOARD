from __future__ import annotations

import json

import pytest

from app.collector.cache_poller import CachePoller
from app.collector.parsers import fill_matches_configured_market, parse_fill_record
from app.collector.status_poller import BotStatusPoller
from app.market.hyperliquid_rest import parse_hyperliquid_candle
from app.models import TimelineEvent
from app.persistence import repos


class MutableCacheTransport:
    def __init__(self, raw: bytes, mtime_ms: int) -> None:
        self.raw = raw
        self.mtime_ms = mtime_ms

    async def read_file(self, remote_path: str) -> bytes:  # noqa: ARG002
        return self.raw

    async def file_stat(self, remote_path: str) -> tuple[int, int]:  # noqa: ARG002
        return self.mtime_ms, len(self.raw)


class StatusTransport:
    def __init__(self, status: dict, engine_status: dict) -> None:
        self.status = status
        self.engine_status = engine_status

    async def read_file(self, remote_path: str) -> bytes:
        if remote_path.endswith("engine_status.json"):
            return json.dumps(self.engine_status).encode()
        return json.dumps(self.status).encode()


def test_parse_hyperliquid_candle_shape():
    candle = parse_hyperliquid_candle({
        "t": 1781210880000,
        "T": 1781210939999,
        "s": "xyz:SP500",
        "i": "1m",
        "o": "7386.8",
        "c": "7386.0",
        "h": "7387.4",
        "l": "7386.0",
        "v": "18.796",
        "n": 23,
    })

    assert candle.t == 1781210880000
    assert candle.o == 7386.8
    assert candle.h == 7387.4
    assert candle.l == 7386.0
    assert candle.c == 7386.0
    assert candle.v == 18.796


def test_fill_market_filter_matches_symbol_and_coin(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "filter_fills_to_symbol", True)
    monkeypatch.setattr(settings, "symbol", "SP500")
    monkeypatch.setattr(settings, "quote_asset", "USDC")
    monkeypatch.setattr(settings, "market_coin", "xyz:SP500")

    sp500 = {"symbol": "SP500/USDC:USDC", "info": {"coin": "xyz:SP500"}}
    nvda = {"symbol": "NVDA/USDC:USDC", "info": {"coin": "xyz:NVDA"}}

    assert fill_matches_configured_market(sp500)
    assert not fill_matches_configured_market(nvda)


@pytest.mark.asyncio
async def test_cache_poller_filters_non_configured_symbols(tmp_db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "filter_fills_to_symbol", True)
    monkeypatch.setattr(settings, "symbol", "SP500")
    monkeypatch.setattr(settings, "quote_asset", "USDC")
    monkeypatch.setattr(settings, "market_coin", "xyz:SP500")

    raw_records = [
        {
            "timestamp": 1780831102244,
            "id": "sp500-open",
            "symbol": "SP500/USDC:USDC",
            "side": "buy",
            "qty": 0.002,
            "price": 7401.1,
            "pnl": 0.0,
            "position_side": "long",
            "info": {"coin": "xyz:SP500"},
        },
        {
            "timestamp": 1780831109159,
            "id": "nvda-open",
            "symbol": "NVDA/USDC:USDC",
            "side": "buy",
            "qty": 0.056,
            "price": 206.53,
            "pnl": 0.0,
            "position_side": "long",
            "info": {"coin": "xyz:NVDA"},
        },
    ]
    raw = json.dumps(raw_records).encode()
    poller = CachePoller(MutableCacheTransport(raw, mtime_ms=1000))

    assert await poller.poll_once() == 1
    fills = await repos.all_fills()
    assert len(fills) == 1
    assert fills[0].symbol == "SP500/USDC:USDC"


@pytest.mark.asyncio
async def test_recent_timeline_filters_non_configured_trade_symbols(tmp_db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "filter_fills_to_symbol", True)
    monkeypatch.setattr(settings, "symbol", "SP500")
    monkeypatch.setattr(settings, "quote_asset", "USDC")
    monkeypatch.setattr(settings, "market_coin", "xyz:SP500")

    hype_cursor = await repos.next_cursor()
    await repos.insert_timeline(
        TimelineEvent(
            event_id="old-hype",
            ts=1781206554475,
            category="trade",
            label="position closed",
            side="sell",
            price=40.0,
            qty=1.0,
            pnl=18.09,
            win_loss="win",
            payload={"symbol": "HYPE/USDC:USDC", "base_asset": "HYPE", "quote_asset": "USDC"},
        ),
        hype_cursor,
    )
    sp500_cursor = await repos.next_cursor()
    await repos.insert_timeline(
        TimelineEvent(
            event_id="active-sp500",
            ts=1781206555000,
            category="trade",
            label="partial exit",
            side="sell",
            price=7380.0,
            qty=0.01,
            pnl=0.5,
            win_loss="win",
            payload={"symbol": "SP500/USDC:USDC", "base_asset": "SP500", "quote_asset": "USDC"},
        ),
        sp500_cursor,
    )

    timeline = await repos.recent_timeline(10)
    assert [ev.event_id for ev in timeline] == ["active-sp500"]


@pytest.mark.asyncio
async def test_status_poller_uses_fresh_engine_heartbeat(tmp_db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "status_remote_relative_path", "runs/sp500_live/status.json")
    monkeypatch.setattr(settings, "engine_status_remote_relative_path", "runs/sp500_live/engine_status.json")

    poller = BotStatusPoller(StatusTransport(
        {
            "ts_ms": 1_000,
            "equity": 309.15,
            "uptime_min": 10,
            "fills_total": 3,
            "trip_reasons": [],
        },
        {
            "timestamp_ms": 10_000,
            "account_equity": 1_333.62,
            "ws_state": {"enabled": True, "subscribed": True, "blocked": False, "reconnects": 0},
        },
    ))

    assert await poller.poll_once() == 1
    health = await repos.latest_health()
    assert health is not None
    assert health.ts == 10_000
    assert health.vps_sync_age_ms is not None
    assert health.vps_sync_age_ms >= 0
    assert health.ws_connected is True


@pytest.mark.asyncio
async def test_status_poller_preserves_stale_heartbeat_when_engine_is_stale(tmp_db, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "status_remote_relative_path", "runs/sp500_live/status.json")
    monkeypatch.setattr(settings, "engine_status_remote_relative_path", "runs/sp500_live/engine_status.json")

    poller = BotStatusPoller(StatusTransport(
        {"ts_ms": 9_000, "equity": 309.15, "uptime_min": 10, "fills_total": 3},
        {"timestamp_ms": 8_000, "ws_state": {"enabled": True, "subscribed": True}},
    ))

    assert await poller.poll_once() == 1
    health = await repos.latest_health()
    assert health is not None
    assert health.ts == 9_000


def test_default_fill_symbol_uses_config(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "symbol", "SP500")
    monkeypatch.setattr(settings, "quote_asset", "USDC")
    fill = parse_fill_record({
        "timestamp": 1780831102244,
        "id": "no-symbol",
        "side": "buy",
        "qty": 0.002,
        "price": 7401.1,
        "pnl": 0.0,
        "position_side": "long",
    })

    assert fill.symbol == "SP500/USDC:USDC"
