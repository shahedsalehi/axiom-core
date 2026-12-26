"""Correlation & concentration monitor (feature #21).

Hedge-fund-style risk for a solo desk: a correlation heatmap of open
positions, net sector exposure, and single-name % concentration caps. The
pure helpers here are stdlib-only and JSON-safe — they never raise and never
touch the network. Price-series fetching (``price_map``) is the one function
that reaches the data layer, and it degrades gracefully.
"""

from __future__ import annotations

import math
from datetime import date
from statistics import mean, pstdev
from typing import Any

from .risk import SYMBOL_SECTOR

# Default caps (configurable via the endpoint).
DEFAULT_NAME_CAP_PCT = 20.0   # single name > 20% of equity = concentration alert
DEFAULT_SECTOR_CAP_PCT = 30.0  # a sector > 30% of equity = concentration alert
DEFAULT_N_BARS = 60            # price points used for pairwise correlation
DEFAULT_CORR_THRESHOLD = 0.8   # pairs above this are "high correlation"


def _f(v: Any) -> float | None:
    """JSON-safe float coercion (mirrors risk._f / alpaca._f)."""
    try:
        if v is None or v == "":
            return None
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (math.inf, -math.inf):
        return None
    return f


def _sector_for(symbol: str, sector_map: dict[str, str]) -> str:
    """Map a symbol to its sector, falling back to 'Other' for unknowns."""
    sym = str(symbol or "").upper().strip()
    if not sym:
        return "Other"
    return sector_map.get(sym) or "Other"


def position_summary(
    positions: list[dict],
    equity: float | None,
    name_cap_pct: float = DEFAULT_NAME_CAP_PCT,
) -> dict[str, Any]:
    """Per open position exposure plus single-name concentration alerts.

    Each row: ``{symbol, qty, market_value, pct_of_equity, sector}``. Returns
    ``{positions, n_positions, total_invested, name_concentration, alerts}``.
    A single name whose market value exceeds ``name_cap_pct``% of equity is
    flagged as a concentration alert.
    """
    positions = positions or []
    equity = _f(equity)
    rows: list[dict[str, Any]] = []
    total = 0.0
    for p in positions:
        sym = str(p.get("symbol") or "").upper().strip() or "?"
        mv = _f(p.get("market_value")) or 0.0
        qty = _f(p.get("qty"))
        total += mv
        pct = (mv / equity * 100.0) if equity else None
        rows.append(
            {
                "symbol": sym,
                "qty": qty,
                "market_value": round(mv, 2),
                "pct_of_equity": round(pct, 4) if pct is not None else None,
                "sector": _sector_for(sym, SYMBOL_SECTOR),
            }
        )

    alerts = []
    name_concentration = []
    for r in rows:
        pct = r["pct_of_equity"]
        if pct is not None and pct > name_cap_pct:
            alert = {
                "symbol": r["symbol"],
                "pct": round(pct, 2),
                "cap_pct": name_cap_pct,
                "alert": True,
                "message": f"{r['symbol']} is {pct:.1f}% of equity (> {name_cap_pct:g}% single-name cap).",
            }
            name_concentration.append(alert)
            alerts.append(alert)

    return {
        "positions": rows,
        "n_positions": len(rows),
        "total_invested": round(total, 2),
        "name_concentration": name_concentration,
        "alerts": alerts,
    }


def sector_exposure(
    positions: list[dict],
    equity: float | None,
    sector_map: dict[str, str] | None = None,
    sector_cap_pct: float = DEFAULT_SECTOR_CAP_PCT,
) -> dict[str, Any]:
    """Aggregate market value / % of equity per sector.

    Unknown symbols roll into ``Other``. Sectors above ``sector_cap_pct``% of
    equity are flagged as concentration alerts. Returns
    ``{sectors, alerts, n_sectors, top_sector}``.
    """
    positions = positions or []
    equity = _f(equity)
    sector_map = sector_map or SYMBOL_SECTOR

    agg: dict[str, float] = {}
    for p in positions:
        sym = str(p.get("symbol") or "").upper().strip()
        mv = _f(p.get("market_value")) or 0.0
        sec = _sector_for(sym, sector_map)
        agg[sec] = agg.get(sec, 0.0) + mv

    sectors = []
    alerts = []
    total = sum(agg.values())
    for sec, mv in sorted(agg.items(), key=lambda kv: kv[1], reverse=True):
        pct = (mv / equity * 100.0) if equity else (100.0 * mv / total if total else 0.0)
        pct = round(pct, 4)
        row = {"sector": sec, "market_value": round(mv, 2), "pct": pct, "alert": False}
        if pct > sector_cap_pct:
            row["alert"] = True
            alerts.append(
                {
                    "sector": sec,
                    "pct": pct,
                    "cap_pct": sector_cap_pct,
                    "alert": True,
                    "message": f"{sec} sector is {pct:.1f}% of equity (> {sector_cap_pct:g}% sector cap).",
                }
            )
        sectors.append(row)

    return {
        "sectors": sectors,
        "n_sectors": len(sectors),
        "total_market_value": round(total, 2),
        "top_sector": sectors[0]["sector"] if sectors else None,
        "alerts": alerts,
    }


def _pearson(a: list[float], b: list[float]) -> float | None:
    """Pearson correlation of two equal-length numeric lists (JSON-safe).

    Returns None when either series has no variance or fewer than 2 points
    (correlation is undefined there) rather than raising.
    """
    if len(a) < 2 or len(b) < 2 or len(a) != len(b):
        return None
    ma, mb = mean(a), mean(b)
    sa, sb = pstdev(a), pstdev(b)
    if sa == 0 or sb == 0:
        return None
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    denom = sa * sb * len(a)
    if denom == 0:
        return None
    r = cov / denom
    # clamp to [-1, 1] to absorb floating-point drift
    r = max(-1.0, min(1.0, r))
    return round(r, 4)


def correlation_matrix(
    symbols: list[str],
    price_map: dict[str, list[float]],
    n_bars: int = DEFAULT_N_BARS,
) -> dict[str, Any]:
    """Pairwise Pearson correlation over the last ``n_bars`` price points.

    ``price_map`` maps a symbol to its price series (newest-last). Series are
    truncated to the last ``n_bars`` points; each pair uses the overlapping
    tail (the shorter of the two available series) so length mismatches are
    handled gracefully. Symbols with no usable series are included with a
    ``None`` row (never crash). Returns
    ``{symbols, matrix, n_bars, n_usable}``.
    """
    symbols = [str(s or "").upper().strip() for s in (symbols or [])]
    symbols = [s for s in symbols if s]

    series: dict[str, list[float]] = {}
    for sym in symbols:
        raw = price_map.get(sym) or []
        nums = [x for x in (_f(v) for v in raw) if x is not None]
        if n_bars and n_bars > 0:
            nums = nums[-int(n_bars):]
        series[sym] = nums

    n = len(symbols)
    matrix = [[1.0] * n for _ in range(n)]
    usable = 0
    for i, a in enumerate(symbols):
        if len(series.get(a, [])) >= 2:
            usable += 1
        for j in range(i + 1, n):
            b = symbols[j]
            # align the overlapping tail so length mismatches still correlate
            xa = series.get(a, [])
            xb = series.get(b, [])
            if xa and xb:
                m = min(len(xa), len(xb))
                corr = _pearson(xa[-m:], xb[-m:])
            else:
                corr = None
            matrix[i][j] = corr
            matrix[j][i] = corr

    n_bars_used = min(
        (len(series[s]) for s in symbols if len(series.get(s, [])) > 0),
        default=0,
    )
    return {
        "symbols": symbols,
        "matrix": matrix,
        "n_bars": n_bars_used,
        "n_usable": usable,
    }


def high_correlations(
    matrix: dict[str, Any],
    threshold: float = DEFAULT_CORR_THRESHOLD,
) -> list[dict]:
    """Pairs ``{a, b, corr, direction}`` with ``|corr| >= threshold``.

    ``direction`` is ``"same"`` for positive correlation (moves together —
    the correlated-bet risk to watch) and ``"opposite"`` for negative. The
    diagonal and duplicate pairs are skipped.
    """
    threshold = float(threshold)
    symbols = matrix.get("symbols") or []
    mat = matrix.get("matrix") or []
    out = []
    n = min(len(symbols), len(mat))
    for i in range(n):
        row = mat[i]
        for j in range(i + 1, n):
            v = row[j] if j < len(row) else None
            if v is None:
                continue
            c = _f(v)
            if c is None or abs(c) < threshold:
                continue
            out.append(
                {
                    "a": symbols[i],
                    "b": symbols[j],
                    "corr": round(c, 4),
                    "direction": "same" if c > 0 else "opposite",
                }
            )
    out.sort(key=lambda p: -abs(p["corr"]))
    return out


def price_map_for_symbols(
    symbols: list[str],
    days: int = DEFAULT_N_BARS,
) -> dict[str, list[float]]:
    """Fetch close-price series for a list of symbols from the local cache.

    Reuses the data layer (``LocalCache`` with a ``DataFetcher`` fallback) the
    same way the analytics routes do. Returns ``{symbol: [closes]}`` (newest
    last); symbols that fail or have no data are omitted so the caller never
    crashes. This is the only network-touching function here.
    """
    symbols = [str(s or "").upper().strip() for s in (symbols or [])]
    symbols = [s for s in symbols if s]
    out: dict[str, list[float]] = {}
    for sym in symbols:
        try:
            df = _load_close_frame(sym, days)
            if df is None or df.empty:
                continue
            closes = [_f(v) for v in df["Close"].tolist()]
            closes = [c for c in closes if c is not None]
            if closes:
                out[sym] = closes
        except Exception:  # noqa: BLE001
            continue
    return out


def _load_close_frame(symbol: str, days: int) -> Any:
    """Load a daily OHLCV frame for ``symbol`` (cache-first, fetch fallback)."""
    from .data.local_cache import LocalCache

    cache = LocalCache()
    end = date.today().isoformat()
    # Fetch ~3x the window so we always have enough bars for the tail.
    start_days = max(days * 3, days + 30)
    from datetime import timedelta

    start = (date.today() - timedelta(days=start_days)).isoformat()
    df = cache.load(symbol, start=start, end=end)
    if df is None or df.empty:
        from .data.fetcher import DataFetcher

        DataFetcher(cache).fetch(
            symbol,
            start="2000-01-01",
            end=end,
            force=False,
        )
        df = cache.load(symbol, start=start, end=end)
    return df
