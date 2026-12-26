"""Series priors validator (P0-4).

A small, dependency-light sanity layer over cached OHLCV series: for each
known symbol a *prior* records the expected quote currency, bar frequency,
plausible price range, and whether the cached bars are split/dividend
adjusted. Callers compare a live frame (and optionally a live quote) against
the prior and surface **warnings only — never failures**.

Files, in search order (both directories are checked; the first hit wins)::

    backend/data_cache/config/series_priors.json   live overrides (gitignored)
    data_cache/config/series_priors.json           live overrides (gitignored)
    data_cache/config/series_priors.example.json   shipped defaults (tracked)

**The shipped example lives at the repo root only.** A second copy used to sit in
``backend/data_cache/config/``, and because the backend directory is searched first
that stale copy shadowed the current one — it predated the ``freq`` label changing
from ``daily`` to the ``1D`` that :func:`_infer_freq` actually returns, so a fresh
clone (where the live file is absent) silently warned ``freq_mismatch`` for every
symbol. Keep exactly one example file, and make sure its ``freq`` matches
``_infer_freq``.

``load_priors`` is cached in-process and reloads when the underlying file's
mtime changes; a missing (or unreadable) file degrades gracefully to ``{}``.
The whole validator is dormant unless ``AXIOM_PRIORS_ENABLED`` is truthy
(default off); :func:`check_symbol` itself is pure and flag-independent so it
stays unit-testable.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger("axiom.data.priors")

ENV_PRIORS_ENABLED = "AXIOM_PRIORS_ENABLED"

#: Fractional slack applied to both ends of a prior price_range.
RANGE_SLACK = 0.20

_HERE = Path(__file__).resolve()
_BACKEND_DIR = _HERE.parent.parent.parent  # backend/
_CONFIG_DIRS = [
    _BACKEND_DIR / "data_cache" / "config",
    _BACKEND_DIR.parent / "data_cache" / "config",
]

LIVE_NAME = "series_priors.json"
EXAMPLE_NAME = "series_priors.example.json"

_CACHE: dict[str, Any] = {"key": None, "mtimes": {}, "data": {}}


def priors_enabled() -> bool:
    """True when the priors validator is switched on via the environment.

    Default off (``AXIOM_PRIORS_ENABLED`` unset/blank/``0``). Reads the env
    fresh on every call so tests and ops can flip it without a restart.
    """
    try:
        from ..core.config import parse_boolish
    except ImportError:  # pragma: no cover - standalone use
        v = (os.getenv(ENV_PRIORS_ENABLED) or "").strip().lower()
        return v in {"1", "true", "yes", "on"}
    return parse_boolish(os.getenv(ENV_PRIORS_ENABLED)) is True


def _candidate_files() -> list[Path]:
    out: list[Path] = []
    for d in _CONFIG_DIRS:
        out.append(d / LIVE_NAME)
        out.append(d / EXAMPLE_NAME)
    return out


def _read_json(path: Path) -> dict | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001 - corrupt file must not break callers
        log.warning("Could not read series priors at %s: %s", path, exc)
        return None
    return raw if isinstance(raw, dict) else None


def _symbol_priors(data: dict | None) -> dict:
    """Drop the ``_meta``-style header keys, leaving only symbol -> prior."""
    if not data:
        return {}
    return {k: v for k, v in data.items() if not str(k).startswith("_")}


def load_priors(path: str | Path | None = None) -> dict:
    """Load the symbol priors map, cached, reloaded when the file mtime moves.

    Lookup order: explicit ``path`` first, else the live
    ``series_priors.json`` in each config dir, then the shipped
    ``series_priors.example.json``. A missing (or unreadable) file returns
    ``{}`` gracefully — callers treat "no priors" as "no warnings".

    Keys beginning with ``_`` are dropped: the shipped example carries a ``_meta``
    block documenting the schema, and that is a header, not a symbol. Nothing
    iterates this map today (callers look a symbol up by name), but leaving a
    pseudo-symbol in it invites a future fan-out loop to validate ``_meta`` as a
    ticker.
    """
    global _CACHE
    if path is not None:
        data = _read_json(Path(path))
        return _symbol_priors(data)

    for cand in _candidate_files():
        if not cand.exists():
            continue
        try:
            mtime = cand.stat().st_mtime
        except OSError:
            continue
        if _CACHE.get("key") == str(cand) and _CACHE.get("mtimes", {}).get(str(cand)) == mtime:
            return dict(_CACHE["data"])
        data = _read_json(cand)
        if data is None:
            continue
        clean = _symbol_priors(data)
        _CACHE = {"key": str(cand), "mtimes": {str(cand): mtime}, "data": dict(clean)}
        return dict(clean)
    return {}


def reload_priors(path: str | Path | None = None) -> dict:
    """Drop the cache and re-run :func:`load_priors` (tests / ops)."""
    global _CACHE
    _CACHE = {"key": None, "mtimes": {}, "data": {}}
    return load_priors(path)


def _lookup_prior(symbol: str, priors: dict) -> dict | None:
    if not isinstance(priors, dict):
        return None
    key = str(symbol or "").strip()
    if key in priors and isinstance(priors[key], dict):
        return priors[key]
    upper = key.upper()
    for k, v in priors.items():
        if isinstance(v, dict) and str(k).strip().upper() == upper:
            return v
    return None


def _quote_currency(quote: Any) -> str | None:
    if quote is None:
        return None
    if isinstance(quote, str):
        return quote.strip().upper() or None
    if isinstance(quote, dict):
        for k in ("currency", "ccy", "quote_currency"):
            v = quote.get(k)
            if v:
                return str(v).strip().upper()
        return None
    return None


def _infer_freq(df: Any) -> str | None:
    """Infer a coarse bar frequency label from a daily-style frame index."""
    try:
        idx = df.index
        if idx is None or len(idx) < 2:
            return None
        import pandas as pd

        ts = pd.to_datetime(idx)
        diffs = ts.to_series().diff().dt.total_seconds().dropna() / 86400.0
        if diffs.empty:
            return None
        med = float(diffs.median())
        if med <= 3.5:
            return "1D"
        if med <= 10.0:
            return "1W"
        return "1M"
    except Exception:  # noqa: BLE001 - inference is best-effort
        return None


def _last_close(df: Any) -> float | None:
    try:
        if df is None or len(df) == 0 or "Close" not in getattr(df, "columns", ()):
            return None
        closes = df["Close"].dropna()
        if closes.empty:
            return None
        v = float(closes.iloc[-1])
        return v if v == v else None
    except Exception:  # noqa: BLE001
        return None


def check_symbol(symbol: str, df: Any, quote: Any = None, priors: dict | None = None) -> dict:
    """Check one cached frame (and optional quote) against its prior.

    Returns exactly ``{currency_ok, freq_ok, in_range, range_notes, overall}``
    where each check is ``True``/``False``/``None`` (unknown — not enough
    info) and ``overall`` is True unless a *known* check failed. Unknown
    symbols (no prior) yield ``overall=True`` with a ``range_notes`` hint.
    Price bounds get ±20% slack (``RANGE_SLACK``).
    """
    table = priors if priors is not None else load_priors()
    prior = _lookup_prior(symbol, table)
    if prior is None:
        return {
            "currency_ok": None,
            "freq_ok": None,
            "in_range": None,
            "range_notes": f"no prior for {symbol}",
            "overall": True,
        }

    # --- currency ---
    want_ccy = str(prior.get("currency") or "").strip().upper() or None
    got_ccy = _quote_currency(quote)
    if want_ccy is None or got_ccy is None:
        currency_ok: bool | None = None
    else:
        currency_ok = got_ccy == want_ccy

    # --- frequency ---
    want_freq = str(prior.get("freq") or "").strip() or None
    got_freq = _infer_freq(df)
    if want_freq is None or got_freq is None:
        freq_ok: bool | None = None
    else:
        freq_ok = got_freq == want_freq

    # --- price range (±20% slack) ---
    in_range: bool | None = None
    price = _last_close(df)
    pr = prior.get("price_range")
    lo = hi = None
    if isinstance(pr, (list, tuple)) and len(pr) == 2:
        try:
            lo, hi = float(pr[0]), float(pr[1])
        except (TypeError, ValueError):
            lo = hi = None
    if price is None or lo is None or hi is None:
        range_notes = "range not checked (missing price or prior range)"
    else:
        lo_b = lo * (1.0 - RANGE_SLACK)
        hi_b = hi * (1.0 + RANGE_SLACK)
        in_range = bool(lo_b <= price <= hi_b)
        if in_range:
            range_notes = f"last {price:.4g} within prior [{lo:.4g}, {hi:.4g}] (±20%)"
        else:
            range_notes = (
                f"last {price:.4g} outside prior [{lo:.4g}, {hi:.4g}] "
                f"(±20% bounds [{lo_b:.4g}, {hi_b:.4g}])"
            )

    known = [v for v in (currency_ok, freq_ok, in_range) if v is not None]
    overall = all(known) if known else True
    return {
        "currency_ok": currency_ok,
        "freq_ok": freq_ok,
        "in_range": in_range,
        "range_notes": range_notes,
        "overall": bool(overall),
    }


def prior_warnings_for(
    symbol: str, df: Any, quote: Any = None, priors: dict | None = None
) -> list[dict]:
    """Advisory warning rows for one symbol: ``[{symbol, issue, severity}]``.

    Only *failed* checks produce rows (unknowns and passes are silent), so an
    empty list means "nothing to flag". Never raises — errors degrade to ``[]``.
    """
    try:
        res = check_symbol(symbol, df, quote, priors)
    except Exception:  # noqa: BLE001 - warnings must never break callers
        return []
    out: list[dict] = []
    if res.get("currency_ok") is False:
        out.append({"symbol": symbol, "issue": "currency_mismatch", "severity": "warning"})
    if res.get("freq_ok") is False:
        out.append({"symbol": symbol, "issue": "freq_mismatch", "severity": "warning"})
    if res.get("in_range") is False:
        out.append({"symbol": symbol, "issue": "price_out_of_range", "severity": "warning"})
    return out
