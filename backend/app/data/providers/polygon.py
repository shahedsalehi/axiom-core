"""Polygon.io (Massive) commercially licensable market data provider."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

from .. import http_client
from .base import MarketDataProvider


class PolygonProvider(MarketDataProvider):
    name = "polygon"
    commercial_licensed = True
    BASE_URL = "https://api.polygon.io"

    def __init__(self, api_key: str | None = None, *, timeout: float = 20.0) -> None:
        self._api_key = api_key if api_key is not None else os.environ.get("POLYGON_API_KEY", "")
        self.timeout = float(timeout)

    def configured(self) -> bool:
        return bool((self._api_key or "").strip())

    def _params(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"apiKey": (self._api_key or "").strip()}
        if extra:
            out.update(extra)
        return out

    def fetch_daily_bars(self, symbol: str, start: str, end: str) -> list[dict]:
        if not self.configured():
            raise RuntimeError("Polygon API key not configured")
        sym = str(symbol or "").strip().upper()
        url = f"{self.BASE_URL}/v2/aggs/ticker/{sym}/range/1/day/{start[:10]}/{end[:10]}"
        resp = http_client.get(
            url,
            params=self._params({"adjusted": "true", "sort": "asc", "limit": 50000}),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        payload = resp.json() or {}
        bars: list[dict] = []
        for row in payload.get("results") or []:
            ts_ms = row.get("t")
            dt_str = (
                datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                if ts_ms is not None
                else ""
            )
            if not dt_str:
                continue
            bars.append(
                {
                    "date": dt_str,
                    "open": float(row.get("o") or 0.0),
                    "high": float(row.get("h") or 0.0),
                    "low": float(row.get("l") or 0.0),
                    "close": float(row.get("c") or 0.0),
                    "volume": float(row.get("v") or 0.0),
                }
            )
        return bars

    def fetch_corporate_actions(self, symbol: str) -> list[dict]:
        if not self.configured():
            raise RuntimeError("Polygon API key not configured")
        sym = str(symbol or "").strip().upper()
        actions: list[dict] = []

        splits_resp = http_client.get(
            f"{self.BASE_URL}/v3/reference/splits",
            params=self._params({"ticker": sym, "limit": 100}),
            timeout=self.timeout,
        )
        splits_resp.raise_for_status()
        for row in (splits_resp.json() or {}).get("results") or []:
            ex_date = str(row.get("execution_date") or "")[:10]
            split_from = float(row.get("split_from") or 1.0)
            split_to = float(row.get("split_to") or 1.0)
            ratio = (split_to / split_from) if split_from > 0 else 1.0
            if ex_date and ratio != 1.0:
                actions.append(
                    {
                        "symbol": sym,
                        "action_type": "split",
                        "ex_date": ex_date,
                        "ratio": round(ratio, 6),
                        "cash_amount": None,
                        "source": self.name,
                    }
                )

        div_resp = http_client.get(
            f"{self.BASE_URL}/v3/reference/dividends",
            params=self._params({"ticker": sym, "limit": 100}),
            timeout=self.timeout,
        )
        div_resp.raise_for_status()
        for row in (div_resp.json() or {}).get("results") or []:
            ex_date = str(row.get("ex_dividend_date") or "")[:10]
            cash = row.get("cash_amount")
            if ex_date and cash is not None:
                actions.append(
                    {
                        "symbol": sym,
                        "action_type": "dividend",
                        "ex_date": ex_date,
                        "ratio": None,
                        "cash_amount": float(cash),
                        "source": self.name,
                    }
                )
        return actions
