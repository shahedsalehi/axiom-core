"""Base contract for pluggable market data providers (v0.3)."""

from __future__ import annotations

from abc import ABC, abstractmethod


class MarketDataProvider(ABC):
    """Unified OHLCV + corporate actions interface for commercial or public feeds."""

    name: str = ""
    commercial_licensed: bool = False

    @abstractmethod
    def configured(self) -> bool:
        """True when required API credentials are present."""

    @abstractmethod
    def fetch_daily_bars(self, symbol: str, start: str, end: str) -> list[dict]:
        """Return list of {date, open, high, low, close, volume} dicts sorted ascending."""

    @abstractmethod
    def fetch_corporate_actions(self, symbol: str) -> list[dict]:
        """Return list of {symbol, action_type: 'split'|'dividend', ex_date, ratio, cash_amount, source}."""
