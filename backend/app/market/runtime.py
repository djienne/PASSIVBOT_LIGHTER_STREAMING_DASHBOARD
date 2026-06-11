"""Config-selected market data adapter."""

from __future__ import annotations

from ..config import settings

if settings.market_exchange == "lighter":
    from .lighter_rest import fetch_candles_1m  # noqa: F401
    from .lighter_ws import ws_client  # noqa: F401
elif settings.market_exchange == "hyperliquid":
    from .hyperliquid_rest import fetch_candles_1m  # noqa: F401
    from .hyperliquid_ws import ws_client  # noqa: F401
else:  # pragma: no cover - validated in config
    raise RuntimeError(f"unsupported market exchange: {settings.market_exchange}")
