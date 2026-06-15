"""Runtime configuration loaded from .env + environment."""

from __future__ import annotations

from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


def _resolve_from_repo(value: Path | str | None) -> Path | None:
    if value is None:
        return None
    path = Path(value).expanduser()
    if str(path) == ".":
        return None
    if path.is_absolute():
        return path
    return REPO_ROOT / path


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Shared repo defaults stay generic; set real connection details in .env.
    # This keeps the public repo free of private infrastructure details.
    # VPS
    vps_host: str = "your-vps-host"
    vps_user: str = "ubuntu"
    ssh_key_path: Path = Path("infos/lighter.pem")
    ssh_known_hosts_path: Path | None = None
    require_ssh_on_start: bool = False
    remote_docker_container: str | None = None
    remote_dir: str = "/home/ubuntu/passivbot_HL_SP500"
    pnls_remote_relative_path: str = "caches/hyperliquid/hyperliquid_01_pnls.json"
    status_remote_relative_path: str = "runs/sp500_live/status.json"
    engine_status_remote_relative_path: str = "runs/sp500_live/engine_status.json"

    # Dashboard
    market_exchange: str = "hyperliquid"
    exchange_name: str = "Hyperliquid"
    symbol: str = "SP500"
    quote_asset: str = "USDC"
    market_coin: str = "xyz:SP500"
    account_label: str = "Hyperliquid account"
    account_value: str = "HL:0x3cf556cdcff082082f683eb7fafd43c4744d8ee6"
    market_id: int = 0
    starting_capital_fallback: float = 1000.0
    # Deprecated compatibility name. Use STARTING_CAPITAL_FALLBACK for new setups.
    display_baseline: float = 1000.0

    # Collector cadence. `poll_interval_seconds` remains the active fill-cache
    # cadence for compatibility with older .env files.
    poll_interval_seconds: float = 30.0
    poll_idle_interval_seconds: float = 120.0
    poll_active_window_seconds: float = 180.0
    health_log_poll_interval_seconds: float = 300.0
    vps_latency_interval_seconds: float = 1800.0
    vps_latency_enabled: bool = False
    ssh_compress_file_reads: bool = True

    # Candle history continuity. The live WS ingests candles only while connected
    # and never backfills minutes missed during a disconnect; this REST sync loop
    # re-pulls the recent window on a cadence and upserts (idempotent) so the 1m
    # history stays gap-free — the mark-to-market reconstruction depends on it.
    # Hyperliquid's candleSnapshot serves only ~2-3 days of 1m, so a gap from
    # downtime longer than candle_backfill_max_hours is unrecoverable from the API.
    candle_backfill_interval_seconds: float = 600.0  # 10 min
    candle_backfill_max_hours: int = 72  # API ~5000-candle / ~3-day ceiling

    # Backend bind
    backend_host: str = "127.0.0.1"
    backend_port: int = 8787
    frontend_dist: Path = Path("frontend/dist")
    enable_dev_routes: bool = False

    # Hyperliquid market data
    hyperliquid_ws_url: str = "wss://api.hyperliquid.xyz/ws"
    hyperliquid_info_url: str = "https://api.hyperliquid.xyz/info"
    hyperliquid_dex: str = "xyz"
    candle_interval: str = "1m"
    latency_target: str = "api.hyperliquid.xyz"

    # Deprecated Lighter market data knobs kept so older .env files do not fail.
    lighter_ws_url: str = "wss://mainnet.zklighter.elliot.ai/stream"
    lighter_rest_url: str = "https://mainnet.zklighter.elliot.ai"

    # Keep old rows in persistent SQLite from contaminating a retargeted dashboard.
    filter_fills_to_symbol: bool = True
    # Hyperliquid-only display metric cutoff. Completed position cycles ending
    # before this timestamp are ignored for win/loss stats, but still count
    # toward realized PnL and chart history.
    win_rate_start_ts_ms: int | None = None
    # Trading-fee estimate. Hyperliquid charges per-fill commissions that the
    # bot's pnls cache does not record, so we estimate them from fill notional.
    # Passivbot rests limit orders (all-maker); calibrated against a real fill
    # extract the effective rate is a flat 0.0030% on every fill. Lighter charges
    # no trading fees, so this is ignored in Lighter mode.
    trading_fee_rate: float = 0.00003  # 0.0030% flat
    # Live-trading start cutoff. Fills AND timeline events before this ms
    # timestamp are excluded from all display and metrics (chart, action feed,
    # realized PnL, win rate, drawdown, position). Unlike win_rate_start_ts_ms
    # (stats only), this discards the trades entirely. Rows stay in the DB —
    # reversible. Leave unset to keep all history.
    live_start_ts_ms: int | None = None

    # Persistence
    database_path: Path = Path("data/dashboard.db")

    # Logging
    log_level: str = "INFO"

    # Replay / test-only
    use_fake_ssh: bool = False
    fixtures_dir: Path = Path("data/fixtures")

    @field_validator("ssh_key_path", "database_path", "fixtures_dir", "frontend_dist", mode="after")
    @classmethod
    def _resolve_required_path(cls, value: Path) -> Path:
        resolved = _resolve_from_repo(value)
        if resolved is None:
            raise ValueError("path setting cannot be empty")
        return resolved

    @field_validator(
        "poll_interval_seconds",
        "poll_idle_interval_seconds",
        "poll_active_window_seconds",
        "health_log_poll_interval_seconds",
        "vps_latency_interval_seconds",
        "candle_backfill_interval_seconds",
        mode="after",
    )
    @classmethod
    def _positive_interval(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("interval settings must be positive")
        return value

    @field_validator("ssh_known_hosts_path", mode="before")
    @classmethod
    def _empty_optional_path_to_none(cls, value: object) -> object:
        if value is None or value == "":
            return None
        return value

    @field_validator("remote_docker_container", mode="before")
    @classmethod
    def _empty_optional_str_to_none(cls, value: object) -> object:
        if value is None or value == "":
            return None
        return value

    @field_validator("market_exchange", mode="after")
    @classmethod
    def _normalize_market_exchange(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"lighter", "hyperliquid"}:
            raise ValueError("MARKET_EXCHANGE must be either 'lighter' or 'hyperliquid'")
        return normalized

    @field_validator("pnls_remote_relative_path", "status_remote_relative_path", "engine_status_remote_relative_path", mode="after")
    @classmethod
    def _strip_relative_remote_path(cls, value: str) -> str:
        return value.strip().strip("/")

    @field_validator("ssh_known_hosts_path", mode="after")
    @classmethod
    def _resolve_optional_path(cls, value: Path | None) -> Path | None:
        return _resolve_from_repo(value)

    # Remote paths derived
    @property
    def pnls_remote_path(self) -> str:
        return f"{self.remote_dir}/{self.pnls_remote_relative_path}"

    @property
    def debug_log_remote_path(self) -> str:
        return f"{self.remote_dir}/logs/passivbot_debug.log"

    @property
    def status_remote_path(self) -> str:
        return f"{self.remote_dir}/{self.status_remote_relative_path}"

    @property
    def engine_status_remote_path(self) -> str:
        return f"{self.remote_dir}/{self.engine_status_remote_relative_path}"

    @property
    def display_symbol(self) -> str:
        return f"{self.symbol}/{self.quote_asset}"

    @property
    def ccxt_symbol(self) -> str:
        return f"{self.symbol}/{self.quote_asset}:{self.quote_asset}"

    @property
    def fill_symbols(self) -> set[str]:
        return {self.ccxt_symbol, self.display_symbol, self.symbol}

    @property
    def ssh_target_configured(self) -> bool:
        return bool(self.vps_host and self.vps_host != "your-vps-host")

    @property
    def hyperliquid_account_address(self) -> str:
        """Bot's on-chain account address for public Hyperliquid `userFunding`
        queries. Derived from `account_value` (e.g. "HL:0x3cf…") by taking the
        0x… segment."""
        raw = self.account_value.strip()
        idx = raw.lower().find("0x")
        return raw[idx:] if idx >= 0 else raw

    @property
    def funding_archive_path(self) -> Path:
        """Local archive of realized Hyperliquid funding events. Lives next to
        the SQLite DB so it shares the persisted /data volume in Docker and
        survives restarts — Hyperliquid only serves a limited recent funding
        window, so we accumulate events here over time."""
        return self.database_path.parent / "hyperliquid_funding.json"


settings = Settings()
