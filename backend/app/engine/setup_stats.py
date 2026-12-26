"""Measured setup edge: a deterministic event study per setup (review #2 Q2-4).

A screen score is a ranking device, not a probability. The honest number is what happened after a
signal, simulated with the **same** rules the OMS will place: limit entry at the signal close, the
screen's structural stop, a 2R target, and a time stop at the horizon. This module walks history,
stores the result in `setup_stats` (v26), and lets the funnel mute a setup whose measured
expectancy is negative with enough sample to mean it.

Cost is controlled: the caller passes a symbol list and a bar cap, and the weekly job runs it. The
survivorship caveat is stored on every row — the universe is today's list.

No look-ahead: the signal at bar *t* uses bars ``<= t``; the entry fills at ``t+1``'s open.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any

import pandas as pd

from ..engine.setups import evaluate_symbol

log = logging.getLogger("axiom.engine.setup_stats")

MIN_BARS = 260
MIN_SAMPLE = 30


def _wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = (z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def simulate_signal(
    df: pd.DataFrame,
    *,
    stop: float,
    target: float,
    horizon: int,
    at: int,
    entry_price: float | None = None,
) -> dict | None:
    """Forward-simulate one long signal. Entry at the next open (no look-ahead), exits in R."""
    try:
        if at + 1 >= len(df) or at + horizon + 1 > len(df):
            return None
        nxt = df.iloc[at + 1]
        entry = float(entry_price if entry_price is not None else nxt.get("Open", nxt.get("Close")))
        if not entry or entry <= 0 or stop >= entry or target <= entry:
            return None
        risk = entry - stop
        window = df.iloc[at + 1 : at + 1 + horizon]
        for _, bar in window.iterrows():
            low = float(bar.get("Low", bar.get("Close")))
            high = float(bar.get("High", bar.get("Close")))
            if low <= stop:
                return {"r": -1.0, "outcome": "loss", "mfe_r": (high - entry) / risk, "mae_r": (low - entry) / risk}
            if high >= target:
                return {"r": (target - entry) / risk, "outcome": "win", "mfe_r": (high - entry) / risk, "mae_r": (low - entry) / risk}
        exit_price = float(window.iloc[-1].get("Close"))
        return {
            "r": (exit_price - entry) / risk,
            "outcome": "time",
            "mfe_r": (float(window["High"].max()) - entry) / risk,
            "mae_r": (float(window["Low"].min()) - entry) / risk,
        }
    except Exception:  # noqa: BLE001
        return None


def measure(
    series_map: dict[str, pd.DataFrame],
    *,
    setups: list[str] | None = None,
    horizons: tuple[int, ...] = (5, 10, 20),
    stride: int = 5,
    max_bars: int = 800,
    spy: str = "SPY",
) -> list[dict]:
    """Run the event study and return one row per (setup, horizon)."""
    spy_df = series_map.get(spy) or series_map.get(spy.upper())
    results: list[dict] = []
    names = setups or [
        "pullback_in_uptrend",
        "breakout_base",
        "relative_strength_leader",
        "sector_rotation",
        "mean_reversion_oversold_quality",
        "speculative_momentum",
    ]
    for name in names:
        for horizon in horizons:
            rs: list[float] = []
            mfes: list[float] = []
            maes: list[float] = []
            wins = 0
            for sym, full in (series_map or {}).items():
                if str(sym).upper() == str(spy).upper():
                    continue
                df = full.iloc[-max_bars:] if len(full) > max_bars else full
                if df is None or len(df) < MIN_BARS:
                    continue
                starts = range(MIN_BARS, max(MIN_BARS, len(df) - horizon - 2), max(1, int(stride)))
                for at in starts:
                    prefix = df.iloc[: at + 1]
                    # Slice SPY to the same date. Passing the full frame let the
                    # relative-strength screen read today's benchmark return at every
                    # historical checkpoint — look-ahead that inflates the scorecard.
                    spy_prefix = spy_df
                    if spy_df is not None and len(spy_df):
                        try:
                            spy_prefix = spy_df.loc[: prefix.index[-1]]
                        except Exception:  # noqa: BLE001 - non-date index: align by position
                            spy_prefix = spy_df.iloc[: at + 1]
                    hits = [
                        h
                        for h in evaluate_symbol(str(sym), prefix, spy=spy_prefix, setups=[name])
                        if h.get("setup_type") == name and h.get("stop") and h.get("target")
                    ]
                    if not hits:
                        continue
                    cand = hits[0]
                    sim = simulate_signal(
                        df,
                        stop=float(cand["stop"]),
                        target=float(cand["target"]),
                        horizon=horizon,
                        at=at,
                    )
                    if sim is None:
                        continue
                    rs.append(float(sim["r"]))
                    mfes.append(float(sim["mfe_r"]))
                    maes.append(float(sim["mae_r"]))
                    wins += 1 if sim["r"] > 0 else 0
            n = len(rs)
            if n == 0:
                continue
            avg = sum(rs) / n
            lo, hi = _wilson(wins, n)
            results.append(
                {
                    "setup": name,
                    "regime": "any",
                    "horizon": horizon,
                    "n": n,
                    "win_rate": round(wins / n, 4),
                    "wilson_lo": round(lo, 4),
                    "wilson_hi": round(hi, 4),
                    "avg_r": round(avg, 4),
                    "expectancy_r": round(avg, 4),
                    "mfe_r": round(sum(mfes) / n, 4),
                    "mae_r": round(sum(maes) / n, 4),
                    "as_of": time.time(),
                    "note": "survivorship: simulated on today's universe; same stop/target rules as the OMS",
                }
            )
    return results


def refresh(*, limit: int = 40, watchlist: list[str] | None = None, horizons: tuple[int, ...] = (5, 10, 20)) -> dict:
    """Job entry: measure from the bar cache and upsert `setup_stats`."""
    from ..core import db
    from ..main import cache
    from ..universe import by_tier

    symbols = [str(s).upper() for s in (watchlist or [])] or by_tier("core")[:limit]
    series: dict[str, pd.DataFrame] = {}
    for sym in symbols + ["SPY"]:
        try:
            df = cache.load(sym)
        except Exception:  # noqa: BLE001
            df = None
        if df is not None and len(df):
            series[sym] = df
    rows = measure(series, horizons=horizons)
    with db.connect_ready() as conn:
        for row in rows:
            conn.execute(
                "INSERT INTO setup_stats (setup, regime, horizon, n, win_rate, wilson_lo, wilson_hi, "
                "avg_r, expectancy_r, mfe_r, mae_r, as_of, note) VALUES "
                "(:setup, :regime, :horizon, :n, :wr, :lo, :hi, :avg, :exp, :mfe, :mae, :as_of, :note) "
                "ON CONFLICT(setup, regime, horizon) DO UPDATE SET n = :n, win_rate = :wr, "
                "wilson_lo = :lo, wilson_hi = :hi, avg_r = :avg, expectancy_r = :exp, "
                "mfe_r = :mfe, mae_r = :mae, as_of = :as_of, note = :note",
                row,
            )
    return {"ok": True, "rows": len(rows), "symbols": len(series), "sample": rows[:3]}


def load(*, regime: str = "any") -> dict:
    """Stored stats as `{setup: {horizon: row}}`, plus a `muted` list for the funnel."""
    from ..core import db

    out: dict[str, dict] = {}
    try:
        with db.connect_ready() as conn:
            rows = conn.execute(
                "SELECT * FROM setup_stats WHERE regime = :r", {"r": regime}
            ).fetchall()
    except Exception:  # noqa: BLE001
        return {"by_setup": {}, "muted": []}
    muted: list[str] = []
    for row in rows:
        item = {key: row[key] for key in row.keys()}
        setup = str(item["setup"])
        out.setdefault(setup, {})[int(item["horizon"] or 0)] = item
        if int(item.get("n") or 0) >= MIN_SAMPLE and float(item.get("expectancy_r") or 0.0) < 0:
            muted.append(setup)
    return {"by_setup": out, "muted": sorted(set(muted))}


def digest(stats: dict | None) -> dict:
    """Compact `{setup: expectancy_r}` at the middle horizon, for the planner."""
    out: dict[str, Any] = {}
    for setup, horizons in ((stats or {}).get("by_setup") or {}).items():
        if not horizons:
            continue
        mid = sorted(horizons)[len(horizons) // 2]
        row = horizons[mid]
        out[setup] = {
            "expectancy_r": row.get("expectancy_r"),
            "n": row.get("n"),
            "win_rate": row.get("win_rate"),
            "wilson_lo": row.get("wilson_lo"),
            "wilson_hi": row.get("wilson_hi"),
        }
    return {"by_setup": out, "muted": (stats or {}).get("muted") or []}
