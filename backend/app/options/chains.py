"""Live option-chain fetch/cache + IV analytics (feature #37).

yfinance exposes only the *current* chain (no historical options), so this
module fetches and caches chains per symbol/expiry and derives what analytics
are possible from a single snapshot: put/call ratios, max pain, the IV smile
across strikes, and an ATM IV reference. IV *rank* (vs a 52-week IV history)
needs a historical IV feed and is out of scope here.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

import pandas as pd
import numpy as np
import yfinance as yf

from ..core.io_utils import atomic_write_json

log = logging.getLogger("axiom.options")

DEFAULT_ROOT = Path(__file__).resolve().parent.parent.parent / "data_cache" / "options"

_CALL_PUT_COLS = [
    "contractSymbol", "strike", "lastPrice", "bid", "ask", "volume",
    "openInterest", "impliedVolatility", "inTheMoney", "lastTradeDate",
]


class OptionChainCache:
    """JSON cache of fetched option chains keyed by symbol + expiry."""

    def __init__(self, root: Path = DEFAULT_ROOT, ttl_seconds: int = 900) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.ttl = ttl_seconds

    def _file(self, symbol: str, expiry: str) -> Path:
        safe = symbol.replace("^", "P").replace("/", "_")
        return self.root / f"{safe}_{expiry}.json"

    def load(self, symbol: str, expiry: str) -> dict | None:
        p = self._file(symbol, expiry)
        if not p.exists():
            return None
        if time.time() - p.stat().st_mtime > self.ttl:
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None

    def save(self, symbol: str, expiry: str, data: dict) -> None:
        atomic_write_json(self._file(symbol, expiry), data)


_cache = OptionChainCache()


class ChainSnapshotStore:
    """Persistent daily IV snapshots per symbol (feature #19/#58).

    Each snapshot records, per expiry, the ATM IV + put/call ratio + max pain.
    Snapshots accumulate day over day so we can compute IV RANK (current ATM IV
    percentile vs the symbol's own 52-week history) and the TERM STRUCTURE
    (ATM IV across expiries) — neither is possible from a single live chain.
    """

    def __init__(self, root: Path = None, max_days: int = 400) -> None:
        self.root = Path(root or (DEFAULT_ROOT / "snapshots"))
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_days = max_days

    def _file(self, symbol: str) -> Path:
        safe = symbol.replace("^", "P").replace("/", "_").upper()
        return self.root / f"{safe}.json"

    def load(self, symbol: str) -> list[dict]:
        p = self._file(symbol)
        if not p.exists():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    def add(self, symbol: str, row: dict) -> list[dict]:
        rows = [r for r in self.load(symbol) if r.get("date") != row.get("date")]
        rows.append(row)
        rows = rows[-self.max_days :]
        atomic_write_json(self._file(symbol), rows)
        return rows

    def history(self, symbol: str, lookback_days: int = 365) -> list[dict]:
        rows = self.load(symbol)
        if lookback_days and len(rows) > 0:
            # Snapshot dates are naive; comparing them with a tz-aware utcnow()
            # raised TypeError as soon as any snapshot existed.
            cutoff = pd.Timestamp.now(tz="UTC").tz_localize(None) - pd.Timedelta(days=lookback_days)
            rows = [r for r in rows if pd.Timestamp(r.get("date", "2000-01-01")) >= cutoff]
        return rows


_snapshots = ChainSnapshotStore()


def snapshot_symbol(symbol: str) -> dict:
    """Fetch + persist a daily IV snapshot for the near-term expiries."""
    expiries = get_expiries(symbol)[:6]
    rows = []
    for exp in expiries:
        try:
            a = iv_analytics(symbol, exp)
            rows.append(
                {
                    "expiry": exp,
                    "atm_iv": a.get("atm_iv"),
                    "put_call_ratio_oi": a.get("put_call_ratio_oi"),
                    "max_pain": a.get("max_pain"),
                }
            )
        except Exception:  # noqa: BLE001
            continue
    today = time.strftime("%Y-%m-%d")
    snapshot = {"date": today, "fetched_at": time.time(), "expiries": rows}
    _snapshots.add(symbol.upper(), snapshot)
    return {"symbol": symbol.upper(), "date": today, "snapshot": rows, "n_history_days": len(_snapshots.load(symbol.upper()))}


def iv_rank(symbol: str, lookback_days: int = 365) -> dict:
    """IV rank: where the current ATM IV sits vs the symbol's own history."""
    symbol = symbol.upper()
    history = _snapshots.history(symbol, lookback_days)
    ivs = []
    for row in history:
        for e in row.get("expiries", []):
            iv = e.get("atm_iv")
            if iv:
                ivs.append(float(iv))
    if not ivs:
        return {
            "symbol": symbol,
            "error": "No IV history yet — POST /api/options/{symbol}/snapshot daily to build IV rank.",
        }
    current = ivs[-1]
    rank = float((sum(1 for v in ivs if v <= current) / len(ivs)))
    q10, q50, q90 = (float(np.percentile(ivs, p)) for p in (10, 50, 90))
    return {
        "symbol": symbol,
        "current_atm_iv": round(current, 4),
        "iv_rank": round(rank, 3),
        "n_days": len(history),
        "n_samples": len(ivs),
        "p10": round(q10, 4),
        "p50": round(q50, 4),
        "p90": round(q90, 4),
        "verdict": (
            "High IV (rich options)"
            if rank >= 0.8
            else ("Low IV (cheap options)" if rank <= 0.2 else "Mid IV")
        ),
        "note": "IV rank = percentile of current ATM IV within the symbol's own snapshot history (0-1).",
    }


def term_structure(symbol: str) -> dict:
    """Term structure: ATM IV across expiries from the latest snapshot."""
    symbol = symbol.upper()
    history = _snapshots.load(symbol)
    if not history:
        return {"symbol": symbol, "error": "No snapshot yet — POST /api/options/{symbol}/snapshot first."}
    latest = history[-1]
    expiries = [
        {
            "expiry": e["expiry"],
            "atm_iv": round(float(e["atm_iv"]), 4) if e.get("atm_iv") else None,
        }
        for e in latest.get("expiries", [])
    ]
    expiries = [e for e in expiries if e["atm_iv"] is not None]
    expiries.sort(key=lambda e: e["expiry"])
    slope = None
    if len(expiries) >= 2:
        slope = round(expiries[-1]["atm_iv"] - expiries[0]["atm_iv"], 4)
    return {
        "symbol": symbol,
        "date": latest.get("date"),
        "term": expiries,
        "slope": slope,
        "shape": "contango (longer-dated pricier)" if slope and slope > 0 else ("backwardation" if slope and slope < 0 else "flat"),
    }


def _clean(v) -> Any:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _df_to_records(df: pd.DataFrame) -> list[dict]:
    out = []
    for _, row in df.iterrows():
        rec = {}
        for col in _CALL_PUT_COLS:
            if col in row.index:
                rec[col] = _clean(row[col]) if col not in ("contractSymbol", "lastTradeDate", "inTheMoney") else row[col]
        rec["strike"] = _clean(row.get("strike"))
        rec["impliedVolatility"] = _clean(row.get("impliedVolatility"))
        rec["openInterest"] = _clean(row.get("openInterest")) or 0
        rec["volume"] = _clean(row.get("volume")) or 0
        out.append(rec)
    return out


def get_expiries(symbol: str) -> list[str]:
    """Available option expiry dates (YYYY-MM-DD) for a symbol."""
    try:
        t = yf.Ticker(symbol)
        return list(t.options)
    except Exception as exc:  # noqa: BLE001
        log.warning("No options for %s: %s", symbol, exc)
        return []


def get_chain(symbol: str, expiry: str, force: bool = False) -> dict:
    """Fetch (or load cached) call + put chain for one expiry."""
    if not force:
        cached = _cache.load(symbol, expiry)
        if cached:
            return cached
    t = yf.Ticker(symbol)
    chain = t.option_chain(expiry)
    data = {
        "symbol": symbol.upper(),
        "expiry": expiry,
        "fetched_at": time.time(),
        "calls": _df_to_records(chain.calls),
        "puts": _df_to_records(chain.puts),
    }
    _cache.save(symbol, expiry, data)
    return data


def _max_pain(calls: list[dict], puts: list[dict]) -> float | None:
    """Strike where total option-holder value is minimized (writers profit most)."""
    strikes = sorted({c["strike"] for c in calls if c.get("strike") is not None})
    if not strikes:
        return None
    best_strike, best_pain = None, float("inf")
    for s in strikes:
        pain = 0.0
        for c in calls:
            if c.get("strike") is not None and s > c["strike"]:
                pain += (s - c["strike"]) * (c.get("openInterest") or 0)
        for p in puts:
            if p.get("strike") is not None and s < p["strike"]:
                pain += (p["strike"] - s) * (p.get("openInterest") or 0)
        if pain < best_pain:
            best_pain, best_strike = pain, s
    return best_strike


def iv_analytics(symbol: str, expiry: str, spot: float | None = None, force: bool = False) -> dict:
    """Snapshot IV analytics for one expiry: ratios, max pain, IV smile, ATM IV."""
    if spot is not None and spot <= 0:
        raise ValueError("spot must be > 0.")
    chain = get_chain(symbol, expiry, force=force)
    calls, puts = chain["calls"], chain["puts"]

    call_oi = sum(c.get("openInterest") or 0 for c in calls)
    put_oi = sum(p.get("openInterest") or 0 for p in puts)
    call_vol = sum(c.get("volume") or 0 for c in calls)
    put_vol = sum(p.get("volume") or 0 for p in puts)

    def _iv_by_strike(rows):
        out = {}
        for r in rows:
            if r.get("strike") is not None and r.get("impliedVolatility"):
                out[r["strike"]] = round(r["impliedVolatility"], 4)
        return out

    iv_calls = _iv_by_strike(calls)
    iv_puts = _iv_by_strike(puts)

    # ATM IV: strike closest to spot (use max pain as spot proxy if not given)
    atm_iv = None
    ref = spot
    if ref is None:
        ref = _max_pain(calls, puts)
    if ref is not None:
        all_iv = {**iv_calls, **iv_puts}
        if all_iv:
            nearest = min(all_iv.keys(), key=lambda k: abs(k - ref))
            atm_iv = all_iv[nearest]

    all_ivs = list(iv_calls.values()) + list(iv_puts.values())
    return {
        "symbol": symbol.upper(),
        "expiry": expiry,
        "spot": spot,
        "n_calls": len(calls),
        "n_puts": len(puts),
        "call_open_interest": call_oi,
        "put_open_interest": put_oi,
        "put_call_ratio_oi": round(put_oi / call_oi, 4) if call_oi else None,
        "put_call_ratio_volume": round(put_vol / call_vol, 4) if call_vol else None,
        "max_pain": _max_pain(calls, puts),
        "atm_iv": round(atm_iv, 4) if atm_iv else None,
        "iv_mean": round(sum(all_ivs) / len(all_ivs), 4) if all_ivs else None,
        "iv_min": round(min(all_ivs), 4) if all_ivs else None,
        "iv_max": round(max(all_ivs), 4) if all_ivs else None,
        "iv_by_strike_calls": iv_calls,
        "iv_by_strike_puts": iv_puts,
        "fetched_at": chain.get("fetched_at"),
    }
