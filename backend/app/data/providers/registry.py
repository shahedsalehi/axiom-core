"""Provider resolution with strict commercial-only guard for publishing."""

from __future__ import annotations

from .base import MarketDataProvider
from .polygon import PolygonProvider
from .tiingo import TiingoProvider


def resolve_provider(
    *,
    commercial_only: bool = False,
    providers: list[MarketDataProvider] | None = None,
) -> MarketDataProvider | None:
    """Return the highest-priority configured market data provider.

    When ``commercial_only=True``, refuses to fall back to personal-only feeds
    and raises ``RuntimeError`` if no commercially licensed provider is configured.
    """
    candidates = providers if providers is not None else [PolygonProvider(), TiingoProvider()]
    for provider in candidates:
        if commercial_only and not provider.commercial_licensed:
            continue
        if provider.configured():
            return provider
    if commercial_only:
        raise RuntimeError(
            "No commercially licensed market data provider configured "
            "(set POLYGON_API_KEY or TIINGO_API_KEY)"
        )
    return None
