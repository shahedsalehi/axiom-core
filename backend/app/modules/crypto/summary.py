"""Crypto market summary logic for the /crypto dashboard + Daily Crypto Brief.

Symbol universe: a static ranked fallback list of ~60 majors in Yahoo form
(``BTC-USD``), optionally refined by the free CoinGecko markets endpoint (no
API key). Everything is stale-tolerant and never-raises: any failure degrades
to the static list / an ``ok: False`` payload, so the page always answers.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any

import pandas as pd
from ...data import http_client

from ...agent.tools import _clean
from ...data.fetcher import DataFetcher
from ...data.local_cache import LocalCache

log = logging.getLogger("axiom.crypto")

# --- symbol universe --------------------------------------------------------
# Static ranked fallback (rank 1..N, Yahoo `-USD` form). Used verbatim when the
# live CoinGecko ranking is unavailable and used to fill gaps when CoinGecko
# returns coins we can't map to a Yahoo pair.
# Aliases for renamed/delisted Yahoo tickers — one retry per aliased symbol.
# If the canonical symbol has no frame but its alias does, the alias data is
# used for that row (canonical symbol/name kept). Guards against future renames
# like the MATIC→POL migration without ever counting a renamed coin as missing.
SYMBOL_ALIASES: dict[str, str] = {
    "MATIC-USD": "POL-USD",
    "POL-USD": "MATIC-USD",
}

TOP_CRYPTO: list[str] = [
    "BTC-USD", "ETH-USD", "USDT-USD", "BNB-USD", "SOL-USD",
    "XRP-USD", "ADA-USD", "DOGE-USD", "AVAX-USD", "DOT-USD",
    "TRX-USD", "LINK-USD", "USDC-USD", "DAI-USD", "TON-USD",
    "SHIB-USD", "LTC-USD", "BCH-USD", "WLD-USD", "ATOM-USD",
    "XLM-USD", "NEAR-USD", "KAS-USD", "ARB-USD", "OP-USD",
    "FIL-USD", "INJ-USD", "RENDER-USD", "RUNE-USD", "SEI-USD",
    "TIA-USD", "ENA-USD", "ONDO-USD", "FET-USD", "AAVE-USD",
    "ALGO-USD", "VET-USD", "HBAR-USD", "ICP-USD", "MKR-USD",
    "JUP-USD", "LDO-USD", "BONK-USD", "SAND-USD", "MANA-USD",
    "AXS-USD", "EGLD-USD", "FLOW-USD", "THETA-USD", "XTZ-USD",
    "CHZ-USD", "GALA-USD", "ENJ-USD", "CRV-USD", "WIF-USD",
    "SNX-USD", "ZEC-USD", "DASH-USD", "ETC-USD", "XMR-USD",
]

RANK: dict[str, int] = {sym: i + 1 for i, sym in enumerate(TOP_CRYPTO)}

_NAMES: dict[str, str] = {
    "BTC-USD": "Bitcoin",
    "ETH-USD": "Ethereum",
    "USDT-USD": "Tether",
    "BNB-USD": "BNB",
    "SOL-USD": "Solana",
    "XRP-USD": "XRP",
    "ADA-USD": "Cardano",
    "DOGE-USD": "Dogecoin",
    "AVAX-USD": "Avalanche",
    "DOT-USD": "Polkadot",
}


def name_for(symbol: str) -> str:
    """Human label for a Yahoo crypto pair: hardcoded for the top names,
    otherwise the ticker minus ``-USD``, title-cased. Never raises."""
    try:
        sym = str(symbol or "").strip().upper()
        if sym in _NAMES:
            return _NAMES[sym]
        return sym.replace("-USD", "").replace("-", " ").title() or sym
    except Exception:  # noqa: BLE001
        return str(symbol or "")


# --- live ranking (CoinGecko, no key) ---------------------------------------
_CG_TTL = 6 * 3600.0  # seconds a successful ranking stays hot
_CG_URL = "https://api.coingecko.com/api/v3/coins/markets"
_CG_LOCK = threading.Lock()
_CG_CACHE: dict[str, Any] = {"ts": 0.0, "symbols": []}
_CG_RETRY_CAP = 30.0  # never sleep longer than this on Retry-After


def _retry_after_seconds(resp: Any, cap: float = _CG_RETRY_CAP) -> float | None:
    """Bounded numeric ``Retry-After`` from a response, or None.

    Honors only plain second values (the HTTP-date form is ignored); waits
    longer than ``cap`` are treated as "no guidance" so callers degrade to the
    static fallback immediately instead of stalling the request thread.
    """
    try:
        raw = (getattr(resp, "headers", None) or {}).get("Retry-After")
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        secs = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if secs <= 0.0 or secs > cap:
        return None
    return secs


def _is_rate_limited(resp: Any) -> bool:
    """True for HTTP 429 / 5xx responses (the retry-worthy statuses)."""
    status = getattr(resp, "status_code", None)
    if not isinstance(status, int):
        return False
    return status == 429 or 500 <= status < 600


def _fetch_coingecko_ranking(n: int) -> list[str]:
    """One CoinGecko markets call mapped to Yahoo pairs. Raises on any error.

    On HTTP 429/5xx with a bounded ``Retry-After`` header (≤30s), sleeps once
    and retries a single time before giving up; anything else raises straight
    away so the caller falls through to the static TOP-60 list.
    """
    params = {
        "vs_currency": "usd",
        "order": "market_cap_desc",
        "per_page": int(n),
        "page": 1,
    }
    resp = http_client.get(_CG_URL, params=params, timeout=(3, 5))
    if _is_rate_limited(resp):
        wait = _retry_after_seconds(resp)
        if wait is not None:
            log.warning(
                "CoinGecko rate-limited/error (HTTP %s); honoring Retry-After=%.0fs (single retry)",
                getattr(resp, "status_code", "?"), wait,
            )
            time.sleep(wait)
            resp = http_client.get(_CG_URL, params=params, timeout=(3, 5))
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, list):
        raise ValueError("CoinGecko returned unexpected payload")
    picked: list[str] = []
    seen: set[str] = set()
    for row in data:
        if not isinstance(row, dict):
            continue
        base = str(row.get("symbol") or "").strip().upper()
        sym = f"{base}-USD"
        if sym not in RANK or sym in seen:
            continue  # no Yahoo mapping / duplicate entry
        seen.add(sym)
        picked.append(sym)
    # Fill any gaps from the static ranked list so callers always get exactly
    # min(n, len(RANK)) symbols.
    for sym in TOP_CRYPTO:
        if len(picked) >= n:
            break
        if sym not in seen:
            seen.add(sym)
            picked.append(sym)
    return picked[:n]


def top_crypto_symbols(n: int = 20, refresh: bool = False) -> list[str]:
    """Top-N crypto symbols by market cap (CoinGecko first, static fallback).

    Cached in-memory for 6 hours; on ANY error (timeout/HTTP/bad JSON) the
    static ranked list is returned. Never raises; always returns exactly
    ``min(n, len(RANK))`` symbols.
    """
    n = max(1, int(n or 20))
    n = min(n, len(RANK))
    now = time.time()
    if not refresh:
        with _CG_LOCK:
            ts = float(_CG_CACHE.get("ts") or 0.0)
            syms = _CG_CACHE.get("symbols") or []
            if syms and now - ts < _CG_TTL and len(syms) >= n:
                return list(syms)[:n]
    try:
        syms = _fetch_coingecko_ranking(n)
        if len(syms) != n:
            raise ValueError(f"CoinGecko mapping short: {len(syms)}/{n}")
        with _CG_LOCK:
            _CG_CACHE["ts"] = time.time()
            _CG_CACHE["symbols"] = list(syms)
        return syms
    except Exception as exc:  # noqa: BLE001 — degrade to the static universe
        log.warning("CoinGecko ranking unavailable (%s); using static list", exc)
        return list(TOP_CRYPTO)[:n]


# --- market summary ---------------------------------------------------------
# How far back a cold auto-fetch goes when a symbol has no cached bars yet.
# The merge in DataFetcher is additive, so this never truncates deeper history;
# the summary only needs ~2 weeks of daily bars anyway.
_FETCH_WINDOW_DAYS = 40


def _load_frame(symbol: str, cache: LocalCache, start: str) -> pd.DataFrame | None:
    """Cached-or-fetched daily frame for one symbol; None when unavailable."""
    try:
        df = DataFetcher(cache).fetch(symbol, start=start, force=False)
        if df is None or df.empty:
            return None
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index)
        df = df.sort_index()
        return df if len(df) else None
    except Exception as exc:  # noqa: BLE001 — one bad coin must not sink the page
        log.info("crypto frame unavailable for %s: %s", symbol, exc)
        return None


def _load_frames(symbols: list[str], cache: LocalCache | None = None) -> dict[str, pd.DataFrame]:
    """Batch-load frames for many symbols in parallel (network misses only).

    Cache hits are cheap parquet reads; uncached symbols auto-download via the
    existing DataFetcher helpers. Failures map to a missing key — never raise.

    Alias fallback: if a canonical symbol has no frame but its alias (per
    SYMBOL_ALIASES) does, the alias frame is reused for the canonical row
    (one retry per aliased symbol, never raises).
    """
    cache = cache or LocalCache()
    start = (pd.Timestamp.today().normalize() - pd.Timedelta(days=_FETCH_WINDOW_DAYS)).strftime("%Y-%m-%d")
    out: dict[str, pd.DataFrame] = {}
    if not symbols:
        return out
    from concurrent.futures import ThreadPoolExecutor

    workers = min(8, len(symbols))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for sym, df in zip(symbols, ex.map(lambda s: _load_frame(s, cache, start), symbols)):
            if df is not None and not df.empty:
                out[sym] = df
    # Alias fallback — one retry per missing aliased symbol, never raises
    for sym in list(symbols):
        if sym in out:
            continue
        alias = SYMBOL_ALIASES.get(sym)
        if not alias:
            continue
        try:
            if alias in out and out[alias] is not None and not out[alias].empty:
                out[sym] = out[alias]
                continue
            df_alias = _load_frame(alias, cache, start)
            if df_alias is not None and not df_alias.empty:
                out[sym] = df_alias
        except Exception:  # noqa: BLE001 — alias lookup must never break the page
            continue
    return out


def _pct(last: float, base: float | None) -> float | None:
    """Fractional change last/base (None-safe; base<=0 -> None)."""
    try:
        if base is None or base == 0:
            return None
        return float(last / base - 1.0)
    except Exception:  # noqa: BLE001
        return None


def _coin_row(symbol: str, rank: int, name: str, df: pd.DataFrame) -> dict | None:
    """Per-coin summary row from a daily OHLCV frame (pure, JSON-shaped)."""
    try:
        closes = df["Close"].dropna() if "Close" in df.columns else pd.Series(dtype=float)
        if closes.empty:
            return None
        price = float(closes.iloc[-1])
        prev = float(closes.iloc[-2]) if len(closes) >= 2 else None
        change_24h = _pct(price, prev)
        if len(closes) > 7:
            change_7d = _pct(price, float(closes.iloc[-8]))
        elif len(closes) >= 2:
            change_7d = _pct(price, float(closes.iloc[0]))
        else:
            change_7d = None
        volume = 0.0
        if "Volume" in df.columns and len(df):
            try:
                # Approximate USD volume straight off the pair's last bar;
                # NaN is intentionally left in place for _clean() to null out.
                volume = float(df["Volume"].iloc[-1])
            except Exception:  # noqa: BLE001
                volume = 0.0
        as_of = ""
        try:
            as_of = df.index.max().strftime("%Y-%m-%d")
        except Exception:  # noqa: BLE001
            pass
        return {
            "symbol": symbol,
            "name": name,
            "rank": int(rank),
            "price": price,
            "change_24h_pct": change_24h,
            "change_7d_pct": change_7d,
            "volume_usd": volume,
            "cached_as_of": as_of,
        }
    except Exception as exc:  # noqa: BLE001
        log.info("crypto row build failed for %s: %s", symbol, exc)
        return None


def crypto_summary(top_n: int = 20, cache: LocalCache | None = None) -> dict:
    """Crypto market summary over the top-N coins (for the /crypto page).

    Stale-tolerant: coins without usable data are skipped and counted in
    ``unavailable``; when NOTHING has data the payload degrades to
    ``{"ok": False, "error": ...}`` (HTTP 200 — the page shows empty state).
    Always returns through :func:`app.agent.tools._clean`, so it's JSON-safe.
    """
    try:
        top_n = max(5, min(50, int(top_n or 20)))
        symbols = top_crypto_symbols(top_n)
        frames = _load_frames(symbols, cache=cache)

        rows: list[dict] = []
        missing: list[str] = []
        for sym in symbols:
            df = frames.get(sym)
            row = _coin_row(sym, RANK.get(sym, 10_000), name_for(sym), df) if df is not None else None
            if row is None:
                missing.append(sym)
            else:
                rows.append(row)

        if not rows:
            return {"ok": False, "error": "no crypto market data available", "top": top_n}

        changes = [r["change_24h_pct"] for r in rows if r.get("change_24h_pct") is not None]
        advancers = sum(1 for c in changes if c > 0)
        decliners = sum(1 for c in changes if c < 0)
        flat = sum(1 for c in changes if c == 0)
        avg_change = (sum(changes) / len(changes)) if changes else None
        by_sym = {r["symbol"]: r for r in rows}
        btc = by_sym.get("BTC-USD") or {}
        eth = by_sym.get("ETH-USD") or {}
        total_vol = sum(float(r.get("volume_usd") or 0.0) for r in rows)
        btc_vol_share = (
            round(100.0 * float(btc.get("volume_usd") or 0.0) / total_vol, 2) if total_vol > 0 else None
        )

        def _brief(r: dict) -> dict:
            return {
                "symbol": r["symbol"],
                "name": r["name"],
                "price": r.get("price"),
                "change_24h_pct": r.get("change_24h_pct"),
            }

        gainers = sorted(
            (r for r in rows if r.get("change_24h_pct") is not None),
            key=lambda r: r["change_24h_pct"],
            reverse=True,
        )[:3]
        losers = sorted(
            (r for r in rows if r.get("change_24h_pct") is not None),
            key=lambda r: r["change_24h_pct"],
        )[:3]

        ts = datetime.now().strftime("%Y-%m-%d %H:%M")
        out = {
            "ok": True,
            "top": top_n,
            "generated_at": ts,
            "coins": rows,
            "unavailable": len(missing),
            "missing": missing,
            "market": {
                "advancers": advancers,
                "decliners": decliners,
                "flat": flat,
                "avg_change_24h": avg_change,
                "btc_change_24h": btc.get("change_24h_pct"),
                "eth_change_24h": eth.get("change_24h_pct"),
                "btc_volume_share_pct": btc_vol_share,
                "top_gainers": [_brief(r) for r in gainers],
                "top_losers": [_brief(r) for r in losers],
                "generated_at": ts,
            },
        }
        return _clean(out)
    except Exception as exc:  # noqa: BLE001 — the endpoint must still answer
        log.exception("crypto_summary failed")
        return _clean({"ok": False, "error": f"crypto summary failed: {exc}"})
