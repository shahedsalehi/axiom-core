"""Tiingo commercially licensable EOD + corporate actions market data provider."""

from __future__ import annotations

import os

from .. import http_client
from .base import MarketDataProvider


class TiingoProvider(MarketDataProvider):
    name = "tiingo"
    commercial_licensed = True
    BASE_URL = "https://api.tiingo.com"

    def __init__(self, api_key: str | None = None, *, timeout: float = 20.0) -> None:
        self._api_key = api_key if api_key is not None else os.environ.get("TIINGO_API_KEY", "")
        self.timeout = float(timeout)

    def configured(self) -> bool:
        return bool((self._api_key or "").strip())

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Token {(self._api_key or '').strip()}",
        }

    def _fetch_raw(self, symbol: str, start: str, end: str) -> list[dict]:
        if not self.configured():
            raise RuntimeError("Tiingo API key not configured")
        sym = str(symbol or "").strip().upper()
        url = f"{self.BASE_URL}/tiingo/daily/{sym}/prices"
        resp = http_client.get(
            url,
            params={"startDate": start[:10], "endDate": end[:10]},
            headers=self._headers(),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        rows = resp.json()
        return rows if isinstance(rows, list) else []

    def fetch_daily_bars(self, symbol: str, start: str, end: str) -> list[dict]:
        rows = self._fetch_raw(symbol, start, end)
        bars: list[dict] = []
        for row in rows:
            dt_str = str(row.get("date") or "")[:10]
            if not dt_str:
                continue
            bars.append(
                {
                    "date": dt_str,
                    "open": float(row.get("adjOpen") or row.get("open") or 0.0),
                    "high": float(row.get("adjHigh") or row.get("high") or 0.0),
                    "low": float(row.get("adjLow") or row.get("low") or 0.0),
                    "close": float(row.get("adjClose") or row.get("close") or 0.0),
                    "volume": float(row.get("adjVolume") or row.get("volume") or 0.0),
                }
            )
        return bars

    def fetch_corporate_actions(self, symbol: str) -> list[dict]:
        sym = str(symbol or "").strip().upper()
        rows = self._fetch_raw(sym, "2010-01-01", "2099-12-31")
        actions: list[dict] = []
        for row in rows:
            dt_str = str(row.get("date") or "")[:10]
            if not dt_str:
                continue
            split = float(row.get("splitFactor") or 1.0)
            if split != 1.0:
                actions.append(
                    {
                        "symbol": sym,
                        "action_type": "split",
                        "ex_date": dt_str,
                        "ratio": split,
                        "cash_amount": None,
                        "source": self.name,
                    }
                )
            div = float(row.get("divCash") or 0.0)
            if div > 0:
                actions.append(
                    {
                        "symbol": sym,
                        "action_type": "dividend",
                        "ex_date": dt_str,
                        "ratio": None,
                        "cash_amount": div,
                        "source": self.name,
                    }
                )
        return actions
