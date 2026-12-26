"""stooq.com daily OHLCV ingest — free, no-auth fallback to Yahoo.

stooq's symbol conventions are poorly documented, so the mapping is deliberately
conservative: anything we can't map confidently returns None and the caller
(``DataFetcher``) skips stooq for that symbol rather than crashing.

Caveats (verified 2026-08-19):
* stooq intermittently serves a JavaScript challenge page instead of the CSV
  (HTTP 200 but HTML body). We detect non-CSV responses and raise, so the
  fetcher falls back gracefully to serving the cache.
* Canadian symbol convention is uncertain: we map ``.TO``/``.V``/``.CN`` to
  ``<lower>.ca`` — if stooq has no such series the fetch just comes back empty.
* Index naming differs from Yahoo (stooq ``^spx`` vs Yahoo ``^GSPC``); we try a
  small alias map first, then a generic ``^<lower>`` mapping.
"""

from __future__ import annotations

import io
import logging
import time

import pandas as pd
from . import http_client, telemetry

from .http_client import get as http_get
from .local_cache import OHLCV_COLUMNS

log = logging.getLogger("axiom.data")

SOURCE_LABEL = "stooq"

_STOOQ_URLS = (
    "https://stooq.com/q/d/l/",
    "https://stooq.pl/q/d/l/",
)
_TIMEOUT = 20
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}

# Yahoo index ticker -> stooq index code (differs from the naive mapping).
_INDEX_ALIASES = {
    "^GSPC": "^spx",   # S&P 500
    "^SPX": "^spx",
    "^IXIC": "^ndq",   # Nasdaq Composite
    "^DJI": "^dji",    # Dow Jones
    "^VIX": "^vix",    # Volatility
    "^NDX": "^ndx",    # Nasdaq-100
    "^RUT": "^rut",    # Russell 2000
}


def map_symbol(symbol: str) -> str | None:
    """Map an Axiom symbol to a stooq code, or None if unknown/unsupported."""
    if not symbol:
        return None
    s = symbol.strip().upper()
    if not s:
        return None

    if s.startswith("^"):
        # Index: try known aliases first, then the naive ^<lower> mapping.
        return _INDEX_ALIASES.get(s, "^" + s[1:].lower())

    if s.endswith((".TO", ".V", ".CN")):
        # Canadian: convention uncertain — best effort <lower>.ca.
        return s.split(".")[0].lower() + ".ca"

    if "-" in s:
        # e.g. BTC-USD crypto pairs — stooq has no reliable mapping; skip.
        return None

    if all(c.isalnum() or c == "." for c in s) and s:
        return s.lower() + ".us"

    return None


def _is_csv_body(text: str) -> bool:
    head = (text or "").strip().lower()
    return head.startswith("date") or head.startswith("date,") or "date,open,high" in head


def _record_attempt(
    symbol: str,
    *,
    ok: bool,
    started: float,
    status: int | None = None,
    rows: int = 0,
    error: BaseException | str | None = None,
    error_class: str = "",
) -> None:
    """Record one stooq HTTP attempt (never raises)."""
    text = str(error or "")
    telemetry.fetch_log().record(
        provider="stooq",
        operation="csv",
        symbol=symbol,
        ok=ok,
        status=status,
        rows=rows,
        duration_ms=(time.perf_counter() - started) * 1000.0,
        error=text,
        error_class=error_class or telemetry.classify_error(error),
        rate_limited=telemetry.looks_rate_limited(status, text),
    )


def fetch_stooq_daily(symbol: str, start: str | None = None) -> pd.DataFrame:
    """Fetch daily OHLCV for `symbol` from stooq, normalized like Yahoo output.

    Returns a DataFrame with columns ``Open/High/Low/Close/Volume`` and a daily
    (tz-naive, sorted, deduped) DatetimeIndex. Empty DataFrame when the symbol
    can't be mapped or stooq has no series for it. Raises on transport /
    bot-check failures so the caller can fall back to its cache.
    """
    code = map_symbol(symbol)
    if code is None:
        log.info("No stooq mapping for %s; skipping", symbol)
        return pd.DataFrame()

    last_exc: Exception | None = None
    for base in _STOOQ_URLS:
        url = f"{base}?s={code}&i=d"
        started = time.perf_counter()
        status: int | None = None
        try:
            resp = http_get(url, timeout=_TIMEOUT, headers=_HEADERS)
            status = int(getattr(resp, "status_code", 0) or 0)
            resp.raise_for_status()
            body = resp.text
            if not _is_csv_body(body):
                last_exc = RuntimeError("stooq returned a non-CSV response (bot check?)")
                _record_attempt(
                    symbol, ok=False, status=status, started=started,
                    error=last_exc, error_class="bot_check",
                )
                continue
            df = _parse_csv(body)
            if df is None or df.empty:
                last_exc = ValueError(f"stooq returned no daily rows for {code}")
                _record_attempt(
                    symbol, ok=False, status=status, started=started, error=last_exc
                )
                continue
            if start is not None:
                df = df[df.index >= pd.to_datetime(start)]
            if not df.empty:
                _record_attempt(symbol, ok=True, status=status, rows=len(df), started=started)
                return df
            last_exc = ValueError(f"stooq series for {code} ends before {start}")
            _record_attempt(symbol, ok=False, status=status, started=started, error=last_exc)
        except http_client.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", status)
            last_exc = exc
            _record_attempt(symbol, ok=False, status=status, started=started, error=exc)
            continue

    if last_exc is not None:
        raise RuntimeError(f"stooq fetch failed for {symbol}: {last_exc}")
    return pd.DataFrame()


def _parse_csv(body: str) -> pd.DataFrame:
    """Parse stooq's daily CSV (date,open,high,low,close,volume) into the
    standard OHLCV shape. Volume may be blank for indices."""
    df = pd.read_csv(io.StringIO(body))
    if "date" not in df.columns:
        return pd.DataFrame()

    df = df.rename(columns={"date": "Date"})
    out = pd.DataFrame(index=pd.to_datetime(df["Date"]).dt.normalize())
    for col in OHLCV_COLUMNS:
        if col in df.columns:
            out[col] = pd.to_numeric(df[col], errors="coerce")
        else:
            out[col] = float("nan")

    out = out[~out.index.duplicated(keep="last")].sort_index()
    out = out[(out["Close"].notna()) | (out["Open"].notna())]
    out["Volume"] = out["Volume"].fillna(0.0)
    out.index.name = "date"
    return out


def backfill_payload(symbol: str, years: int = 20) -> dict:
    """Standalone helper for the backfill endpoint's smoke path.

    Fetches stooq history and reports what *would* be merged. Callers that
    actually merge into the cache use ``DataFetcher.backfill_history`` instead.
    """
    df = fetch_stooq_daily(symbol)
    return {
        "symbol": symbol.upper(),
        "source": SOURCE_LABEL,
        "ok": bool(len(df)),
        "rows": int(len(df)),
        "start": str(df.index.min().date()) if len(df) else None,
        "end": str(df.index.max().date()) if len(df) else None,
        "stooq_code": map_symbol(symbol),
    }
