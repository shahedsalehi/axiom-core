"""Tiingo market-data provider plugin (Manifest v2 reference implementation).

Provides:
  - ``@data_provider("tiingo_bars", kind="bars")`` — daily EOD OHLCV + adjusted prices
  - ``@data_provider("tiingo_quotes", kind="quotes")`` — live intraday quotes via IEX
  - ``@data_provider("tiingo_news", kind="news")`` — optional Tiingo News API items
  - ``@command("quote")`` — read-only MCP-ready quote lookup

All outbound HTTP goes through ``self.ctx.http.get(...)`` (enforcing ``allowed_hosts``
= ``["api.tiingo.com"]``). Returns ``None`` when unconfigured or for symbols Tiingo
does not cover so Axiom falls back seamlessly to ``yfinance``.
"""

from __future__ import annotations

import os
import re
from typing import Any

import pandas as pd
from fastapi import APIRouter

from app.ext.sdk import Plugin, PluginContext, command, data_provider

_TIINGO_BASE = "https://api.tiingo.com"
_SHARE_CLASS_RE = re.compile(r"^([A-Z]{1,5})\.([A-Z])$")
_PLAIN_US_RE = re.compile(r"^[A-Z]{1,5}$")


def _clean_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _tiingo_symbol(symbol: str) -> str | None:
    """Normalize a US equity/ETF ticker for Tiingo, or return None if unsupported.

    Converts single-letter share classes like ``BRK.B`` -> ``BRK-B`` and skips
    Yahoo-only symbols (indices ``^GSPC``, futures ``=F``, FX ``=X``, crypto
    ``BTC-USD``, and non-US exchange suffixes like ``RY.TO`` or ``HSBA.L``).
    """
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    if any(ch in sym for ch in ("^", "=", "-", "/")):
        return None
    m = _SHARE_CLASS_RE.match(sym)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    if _PLAIN_US_RE.match(sym):
        return sym
    return None


class TiingoDataPlugin(Plugin):
    slug = "tiingo_data"
    version = "1.0.0"
    description = "Tiingo EOD daily bars, IEX intraday quotes, and optional news provider."
    permissions = ["data.provider", "http.outbound", "routes.mount", "ui.panel", "agent.tools"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    def on_settings_changed(self, new_cfg: dict[str, Any]) -> None:
        self.ctx.config = dict(new_cfg or {})

    def _token(self) -> str:
        cfg_val = self.ctx.config.get("api_key") if self.ctx else ""
        if cfg_val and not str(cfg_val).startswith("••••"):
            return str(cfg_val).strip()
        return str(os.environ.get("TIINGO_API_KEY") or "").strip()

    def _use_iex_quotes(self) -> bool:
        val = self.ctx.config.get("use_iex_quotes", True) if self.ctx else True
        return bool(val)

    def _use_news(self) -> bool:
        val = self.ctx.config.get("use_news", False) if self.ctx else False
        return bool(val)

    def _headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Token {token}",
            "Content-Type": "application/json",
        }

    @data_provider("tiingo_bars", kind="bars")
    def fetch_bars(
        self,
        symbol: str,
        start: str = "2020-01-01",
        end: str | None = None,
        auto_adjust: bool = True,
    ) -> pd.DataFrame | None:
        """Fetch daily EOD OHLCV bars from Tiingo (returns None on miss/unconfigured)."""
        token = self._token()
        tsym = _tiingo_symbol(symbol)
        if not token or not tsym:
            return None

        params: dict[str, Any] = {"startDate": str(start or "2020-01-01")}
        if end:
            params["endDate"] = str(end)

        resp = self.ctx.http.get(
            f"{_TIINGO_BASE}/tiingo/daily/{tsym}/prices",
            params=params,
            headers=self._headers(token),
            timeout=20,
        )
        if getattr(resp, "status_code", 0) != 200:
            return None
        rows = resp.json()
        if not isinstance(rows, list) or not rows:
            return None

        raw_df = pd.DataFrame(rows)
        if "date" not in raw_df.columns:
            return None

        idx = pd.to_datetime(raw_df["date"], utc=True, errors="coerce").dt.tz_localize(None).dt.normalize()
        raw_df = raw_df.assign(_idx=idx).dropna(subset=["_idx"]).set_index("_idx")
        raw_df.index.name = "Date"
        raw_df = raw_df[~raw_df.index.duplicated(keep="last")].sort_index()

        if auto_adjust and "adjClose" in raw_df.columns:
            df = pd.DataFrame(
                {
                    "Open": pd.to_numeric(raw_df.get("adjOpen"), errors="coerce"),
                    "High": pd.to_numeric(raw_df.get("adjHigh"), errors="coerce"),
                    "Low": pd.to_numeric(raw_df.get("adjLow"), errors="coerce"),
                    "Close": pd.to_numeric(raw_df.get("adjClose"), errors="coerce"),
                    "Volume": pd.to_numeric(raw_df.get("adjVolume"), errors="coerce").fillna(0.0),
                    "OpenRaw": pd.to_numeric(raw_df.get("open"), errors="coerce"),
                    "HighRaw": pd.to_numeric(raw_df.get("high"), errors="coerce"),
                    "LowRaw": pd.to_numeric(raw_df.get("low"), errors="coerce"),
                    "CloseRaw": pd.to_numeric(raw_df.get("close"), errors="coerce"),
                },
                index=raw_df.index,
            )
        else:
            df = pd.DataFrame(
                {
                    "Open": pd.to_numeric(raw_df.get("open"), errors="coerce"),
                    "High": pd.to_numeric(raw_df.get("high"), errors="coerce"),
                    "Low": pd.to_numeric(raw_df.get("low"), errors="coerce"),
                    "Close": pd.to_numeric(raw_df.get("close"), errors="coerce"),
                    "Volume": pd.to_numeric(raw_df.get("volume"), errors="coerce").fillna(0.0),
                },
                index=raw_df.index,
            )
        df = df[(df["Close"].notna()) | (df["Open"].notna())]
        return df if not df.empty else None

    @data_provider("tiingo_quotes", kind="quotes")
    def fetch_quote(self, symbol: str) -> dict[str, Any] | None:
        """Fetch a live intraday US quote from Tiingo IEX."""
        if not self._use_iex_quotes():
            return None
        token = self._token()
        tsym = _tiingo_symbol(symbol)
        if not token or not tsym:
            return None

        resp = self.ctx.http.get(
            f"{_TIINGO_BASE}/iex/{tsym}",
            headers=self._headers(token),
            timeout=15,
        )
        if getattr(resp, "status_code", 0) != 200:
            return None
        rows = resp.json()
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            return None

        row = rows[0]
        price = _clean_float(row.get("tngoLast"))
        if price is None:
            price = _clean_float(row.get("last"))
        if price is None:
            price = _clean_float(row.get("prevClose"))
        if price is None:
            return None

        prev = _clean_float(row.get("prevClose"))
        change = round(price - prev, 4) if prev is not None else None
        change_pct = round((price / prev - 1.0), 5) if prev else None
        return {
            "symbol": str(symbol).strip().upper(),
            "price": price,
            "previous_close": prev,
            "open": _clean_float(row.get("open")),
            "day_high": _clean_float(row.get("high")),
            "day_low": _clean_float(row.get("low")),
            "volume": _clean_float(row.get("volume")),
            "change": change,
            "change_pct": change_pct,
            "currency": "USD",
            "source": "tiingo_iex",
        }

    @data_provider("tiingo_news", kind="news")
    def fetch_news_items(
        self,
        symbols: list[str] | None = None,
        query: str = "",
        limit: int = 10,
    ) -> list[dict[str, Any]] | None:
        """Fetch news articles from Tiingo News API (only when explicitly enabled)."""
        if not self._use_news():
            return None
        token = self._token()
        if not token:
            return None

        params: dict[str, Any] = {"limit": max(1, min(int(limit or 10), 50))}
        norm_syms = [s for s in (_tiingo_symbol(x) for x in (symbols or [])) if s]
        if norm_syms:
            params["tickers"] = ",".join(norm_syms)

        resp = self.ctx.http.get(
            f"{_TIINGO_BASE}/tiingo/news",
            params=params,
            headers=self._headers(token),
            timeout=15,
        )
        if getattr(resp, "status_code", 0) != 200:
            return None
        rows = resp.json()
        if not isinstance(rows, list) or not rows:
            return None

        out: list[dict[str, Any]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            tickers = item.get("tickers") or []
            out.append(
                {
                    "title": str(item.get("title") or ""),
                    "url": str(item.get("url") or ""),
                    "published_at": str(item.get("publishedDate") or ""),
                    "source": str(item.get("source") or "tiingo"),
                    "summary": str(item.get("description") or ""),
                    "symbols": [str(t).upper() for t in tickers if t],
                }
            )
        return out

    @command("quote", permission="data.provider")
    def cmd_quote(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        sym = str((payload or {}).get("symbol") or "").strip().upper()
        if not sym:
            return {"ok": False, "configured": bool(self._token()), "error": "symbol is required"}
        if not self._token():
            return {
                "ok": False,
                "configured": False,
                "symbol": sym,
                "error": "Tiingo API token not configured",
            }
        quote = self.fetch_quote(sym)
        if quote is None:
            return {
                "ok": False,
                "configured": True,
                "symbol": sym,
                "error": f"No Tiingo IEX quote available for {sym}",
            }
        return {"ok": True, "configured": True, "symbol": sym, "quote": quote}

    def routes(self, ctx: PluginContext) -> APIRouter:
        router = APIRouter()

        @router.get("/status")
        def get_status() -> dict[str, Any]:
            return {
                "configured": bool(self._token()),
                "use_iex_quotes": self._use_iex_quotes(),
                "use_news": self._use_news(),
                "allowed_host": "api.tiingo.com",
            }

        return router

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        configured = bool(self._token())
        return {
            "title": "Tiingo Market Data",
            "subtitle": "Licensed EOD daily bars, IEX intraday quotes, and optional news provider.",
            "blocks": [
                {
                    "type": "alert",
                    "tone": "info" if configured else "warn",
                    "title": "Tiingo Licensing Note",
                    "message": (
                        "Free Starter supports personal research (50 req/hr, 1,000 req/day). "
                        "For commercial internal use (e.g. powering research briefs), upgrade to "
                        "Tiingo Commercial (~$50/mo) and confirm external redistribution rules "
                        "with sales@tiingo.com before displaying raw quotes publicly."
                    ),
                },
                {
                    "type": "stat_grid",
                    "items": [
                        {
                            "label": "Token Status",
                            "value": "Configured" if configured else "Not Set",
                            "status": "gain" if configured else "warn",
                            "sub": "Set api_key in /plugins or TIINGO_API_KEY env var",
                        },
                        {
                            "label": "EOD Bars",
                            "value": "Active" if configured else "Fallback",
                            "status": "gain" if configured else "neutral",
                            "sub": "Adjusted + raw OHLCV via /tiingo/daily",
                        },
                        {
                            "label": "IEX Quotes",
                            "value": "Enabled" if (configured and self._use_iex_quotes()) else "Off",
                            "status": "gain" if (configured and self._use_iex_quotes()) else "neutral",
                            "sub": "Regular-hours intraday US quotes",
                        },
                        {
                            "label": "Tiingo News",
                            "value": "Enabled" if (configured and self._use_news()) else "Off",
                            "status": "info" if (configured and self._use_news()) else "neutral",
                            "sub": "Requires Tiingo News plan",
                        },
                    ],
                },
            ],
        }
