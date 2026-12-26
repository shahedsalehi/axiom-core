"""The candidate funnel (plan §3.5, P2-2).

Universe → regime → screens → exclusions → a bounded, scored candidate list. The brief then
chooses from *this* list instead of naming symbols from memory, which is what makes the
research comparable day to day and keeps the LLM inside a tool budget.

Deterministic and cached: a nightly `command` job writes today's funnel, and the Desk Run
reads it. Regime is a gate, not a forecast: in risk-off the speculative screens are muted and
the caller is told why.
"""

from __future__ import annotations

import logging
import time

import pandas as pd

from .setups import SCREENS, evaluate_symbol

log = logging.getLogger("axiom.engine.funnel")

MAX_CANDIDATES = 15


def load_tradable() -> dict[str, bool]:
    """The `tradable_assets` map, or {} when the sync has not run (unknown is not "no")."""
    try:
        from ..core import db

        with db.connect_ready() as conn:
            rows = conn.execute("SELECT symbol, tradable FROM tradable_assets").fetchall()
        return {str(r["symbol"]).upper(): bool(r["tradable"]) for r in rows}
    except Exception:  # noqa: BLE001
        return {}


def _f(value) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _close_of(df: pd.DataFrame) -> pd.Series | None:
    for name in ("Close", "close"):
        if name in df.columns:
            return pd.to_numeric(df[name], errors="coerce")
    return None


def regime(spy: pd.DataFrame | None, vix: pd.DataFrame | None = None) -> dict:
    """A small, explicit regime label an idea can be measured against."""
    label = "unknown"
    above_200 = None
    vix_level = None
    if spy is not None and len(spy) >= 200:
        close = _close_of(spy)
        if close is not None:
            last = float(close.iloc[-1])
            sma = float(close.rolling(200, min_periods=200).mean().iloc[-1])
            above_200 = last > sma
            label = "risk_on" if above_200 else "risk_off"
    if vix is not None and len(vix) > 0:
        close = _close_of(vix)
        if close is not None and not pd.isna(close.iloc[-1]):
            vix_level = float(close.iloc[-1])
            if vix_level >= 28:
                label = "risk_off" if label != "risk_on" else "volatile"
    return {
        "label": label,
        "spy_above_200d": above_200,
        "vix": round(vix_level, 2) if vix_level is not None else None,
        "note": {
            "risk_on": "index above its 200-day: trend and momentum screens are enabled",
            "risk_off": "index below its 200-day: speculative candidates muted, inverse ETFs enabled",
            "volatile": "VIX is elevated: sizes are unchanged but expect wider stops",
            "unknown": "no index history available — treat the regime as unknown",
        }.get(label, ""),
        "speculative_enabled": label != "risk_off",
    }


def build(
    series_map: dict[str, pd.DataFrame],
    *,
    spy: str = "SPY",
    policy: dict | None = None,
    held: set[str] | None = None,
    max_candidates: int = MAX_CANDIDATES,
    min_bars: int = 220,
    setup_stats: dict | None = None,
    fresh_after: str | None = None,
    earnings_in_days: dict | None = None,
    min_adv_usd: float | None = None,
    min_price: float | None = None,
    allowed: set[str] | None = None,
    held_rows: list[dict] | None = None,
    bucket_pct: dict | None = None,
    max_correlation: float | None = None,
    tradable: dict[str, bool] | None = None,
) -> dict:
    """Score every symbol in ``series_map`` and return the bounded candidate list.

    ``setup_stats`` is the measured scorecard (`engine/setup_stats.py`) plus the realised one
    (`portfolio/setups.py`). A setup either source has demoted (negative expectancy with enough
    sample) is **not screened at all**.

    ``fresh_after`` (YYYY-MM-DD, the last completed session) excludes a symbol whose newest bar is
    older: a level computed on week-old bars is not a level. Earnings inside the policy window and
    a thin/penny name are excluded with a reason rather than silently dropped.
    """
    started = time.time()
    held = {str(s).upper() for s in (held or set())}
    spy_df = series_map.get(spy)
    if spy_df is None:
        spy_df = series_map.get(spy.upper())
    reg = regime(spy_df, series_map.get("^VIX"))
    try:
        from ..portfolio.policy import normalize as _normalize_policy

        pol = _normalize_policy(policy)
    except Exception:  # noqa: BLE001
        pol = policy or {}
    funnel_cfg = pol.get("funnel") or {}
    adv_floor = float(min_adv_usd if min_adv_usd is not None else funnel_cfg.get("min_adv_usd", 20_000_000))
    price_floor = float(min_price if min_price is not None else funnel_cfg.get("min_price", 5.0))
    avoid_earnings = int(((pol.get("risk") or {}).get("avoid_earnings_within_days", 5)) or 0)

    demoted = {str(d) for d in ((setup_stats or {}).get("demoted") or [])}
    demoted |= {str(d) for d in ((setup_stats or {}).get("muted") or [])}
    setups = [s for s in SCREENS if s != "bearish_expression" and s not in demoted]
    if not reg["speculative_enabled"]:
        setups = [s for s in setups if s != "speculative_momentum"]

    held_rows = held_rows or []
    held_by_symbol = {str(r.get("symbol") or "").upper(): r for r in held_rows}
    corr_cap = float(
        max_correlation
        if max_correlation is not None
        else ((pol.get("risk") or {}).get("max_correlation", 0.7))
    )
    bands = pol.get("buckets") or {}
    bucket_pct = bucket_pct or {}

    def _too_correlated(sym: str, df) -> str | None:
        try:
            base = df["Close"].pct_change().dropna().tail(60)
            if len(base) < 30:
                return None
            for other_sym, other_df in (series_map or {}).items():
                osym = str(other_sym).upper()
                if osym not in held_by_symbol or osym == sym:
                    continue
                other = other_df["Close"].pct_change().dropna().tail(60)
                joined = base.align(other, join="inner")[0]
                if len(joined) < 30:
                    continue
                corr = joined.corr(other.loc[joined.index])
                if corr is not None and corr == corr and corr > corr_cap:
                    return f"correlated {corr:.2f} with held {osym}"
        except Exception:  # noqa: BLE001
            return None
        return None

    candidates: list[dict] = []
    skipped: dict[str, str] = {}
    earnings_in_days = earnings_in_days or {}
    try:
        from ..portfolio.policy import INVERSE_ETFS
        from ..universe import build_universe as _build_universe

        catalog = _build_universe()
    except Exception:  # noqa: BLE001
        INVERSE_ETFS = frozenset()
        catalog = {}
    for symbol, df in (series_map or {}).items():
        sym = str(symbol).upper()
        if sym in (spy.upper(), "^VIX"):
            continue
        if allowed is not None and sym not in {str(a).upper() for a in allowed}:
            skipped[sym] = "not in the swing universe"
            continue
        if tradable is not None and tradable.get(sym) is False:
            skipped[sym] = "Alpaca reports this symbol as not tradable"
            continue
        if df is None or len(df) < min_bars:
            skipped[sym] = "not enough history"
            continue
        if sym in held:
            skipped[sym] = "already held"
            continue
        if fresh_after:
            try:
                last_bar = str(df.index.max())[:10]
                if last_bar < str(fresh_after)[:10]:
                    skipped[sym] = f"stale bars (last {last_bar}, need {fresh_after})"
                    continue
            except Exception:  # noqa: BLE001
                pass
        try:
            close = float(df["Close"].iloc[-1]) if "Close" in df else None
            volume = float(df["Volume"].iloc[-20:].mean()) if "Volume" in df else None
        except Exception:  # noqa: BLE001
            close, volume = None, None
        if close is not None and close < price_floor:
            skipped[sym] = f"price ${close:.2f} below ${price_floor:g}"
            continue
        if close and volume and close * volume < adv_floor:
            skipped[sym] = f"20-day dollar volume ${close * volume / 1e6:.1f}M below ${adv_floor / 1e6:.0f}M"
            continue
        days = earnings_in_days.get(sym)
        if days is not None and 0 <= int(days) <= avoid_earnings:
            skipped[sym] = f"earnings in {int(days)} day(s) — inside the {avoid_earnings}-day window"
            continue
        reason = _too_correlated(sym, df)
        if reason:
            skipped[sym] = reason
            continue
        for hit in evaluate_symbol(sym, df, spy=spy_df, setups=setups):
            row = catalog.get(sym) or {}
            hit["bar_date"] = str(df.index[-1])[:10]
            hit["dollar_volume_20d_estimate"] = _f(close * volume) if close and volume else None
            hit["earnings_in_days"] = int(days) if days is not None else None
            if sym in INVERSE_ETFS:
                hit["instrument"] = "inverse_etf"
                hit["horizon_days"] = min(int(hit.get("horizon_days") or 15), 10)
            elif str(row.get("asset_class") or "").lower() == "etf":
                hit["instrument"] = "etf"
            else:
                hit["instrument"] = "stock"
            bucket = "speculative" if hit.get("setup_type") == "speculative_momentum" else "satellite"
            band = (bands.get(bucket) or {})
            max_pct = _f(band.get("max"))
            current_pct = _f(bucket_pct.get(bucket))
            if max_pct is not None and current_pct is not None and current_pct >= max_pct * 100.0 - 0.01:
                skipped[sym] = f"{bucket} is at its {max_pct:.0%} band — no headroom"
                break
            hit["bucket"] = bucket
            candidates.append(hit)

    # One candidate per symbol: keep its best-scoring setup.
    best: dict[str, dict] = {}
    for cand in candidates:
        sym = cand["symbol"]
        if sym not in best or cand["score"] > best[sym]["score"]:
            best[sym] = cand
    ranked = sorted(best.values(), key=lambda c: c["score"], reverse=True)[: max(1, int(max_candidates))]

    for cand in ranked:
        cand["rank"] = ranked.index(cand) + 1
        if cand["setup_type"] == "bearish_expression":
            cand["bucket"] = "satellite"
        elif cand["setup_type"] == "speculative_momentum":
            cand["bucket"] = "speculative"
        else:
            cand["bucket"] = "satellite"

    counts: dict[str, int] = {}
    for cand in ranked:
        counts[cand["setup_type"]] = counts.get(cand["setup_type"], 0) + 1

    # Breadth: the share of screened symbols above their own 50-day. A regime label from one index
    # is a thin read; breadth is what distinguishes a narrow melt-up from a broad one.
    above = 0
    measured = 0
    for sym, df in (series_map or {}).items():
        try:
            close = df["Close"]
            if len(close) >= 50:
                sma = close.rolling(50).mean().iloc[-1]
                if sma == sma:
                    measured += 1
                    above += 1 if float(close.iloc[-1]) > float(sma) else 0
        except Exception:  # noqa: BLE001
            continue
    reg["breadth_above_50d"] = round(above / measured, 3) if measured else None

    return {
        "generated_at": time.time(),
        "elapsed_ms": round((time.time() - started) * 1000, 1),
        "regime": reg,
        "universe_size": len(series_map or {}),
        "screened": len(series_map or {}) - len(skipped),
        "candidates": ranked,
        "count": len(ranked),
        "by_setup": counts,
        "skipped": dict(list(skipped.items())[:50]),
        "demoted": sorted(demoted),
        "note": (
            "candidates are ranked by screen score, not probability; the win rate comes from setup_stats"
            if ranked
            else "no symbol passed a screen today — that is a valid outcome"
        ),
    }
