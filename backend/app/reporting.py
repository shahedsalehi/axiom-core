"""Investor / performance reporting pack (feature #16).

One-click performance report — a Carta / Visible-style scorecard for the solo
trader (and future LP conversations): headline returns, CAGR, benchmark vs SPY,
trade stats, max drawdown, realized P&L attribution and a monthly returns table
over monthly / quarterly / YTD / all-time windows.

This module REUSES existing machinery instead of duplicating it:
  - equity curve + drawdown: ``app.drawdown.compute_drawdown`` over the same
    Alpaca ``portfolio_history`` source the Drawdown dashboard uses.
  - realized P&L attribution: ``app.attribution.attribution_overview`` over the
    trade journal + saved plans.
  - SPY benchmark: the local OHLCV cache (best-effort Yahoo auto-fetch when the
    cache is empty — same path as the Market Data page).

The core ``performance_report`` is testable: every data source can be injected
(equity_series / trades / plans / spy_series). It never raises on missing data —
it returns graceful empty structures with a ``note`` instead.
"""

from __future__ import annotations

import calendar
from datetime import date as _date
from datetime import datetime, timezone
from typing import Any

from .attribution import attribution_overview
from .drawdown import compute_drawdown

PERIODS = {"monthly": "Monthly", "quarterly": "Quarterly", "ytd": "YTD", "all": "All time"}
DEFAULT_PERIOD = "monthly"
MONTHLY_ROWS = 12


# ---------------------------------------------------------------------------
# small JSON-safe helpers
# ---------------------------------------------------------------------------


def _num(v: Any) -> float | None:
    """Coerce to a finite float or None (never NaN/Inf)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _r(v: float | None, n: int = 4) -> float | None:
    """Round a float to ``n`` decimals (or pass None through unchanged)."""
    return round(v, n) if v is not None else None


def _to_date(v: Any) -> _date | None:
    """Best-effort 'YYYY-MM-DD' (str or date) -> date, or None."""
    if isinstance(v, _date):
        return v
    if v is None:
        return None
    s = str(v)[:10]
    try:
        return _date.fromisoformat(s)
    except ValueError:
        return None


def _utc_date(ts: Any) -> _date | None:
    """Epoch seconds -> UTC date, or None."""
    f = _num(ts)
    if f is None:
        return None
    try:
        return datetime.fromtimestamp(f, tz=timezone.utc).date()
    except (OverflowError, OSError, ValueError):
        return None


def _epoch(d: _date) -> float:
    """UTC epoch seconds for a naive date (UTC midnight)."""
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()


# ---------------------------------------------------------------------------
# period helpers
# ---------------------------------------------------------------------------


def _normalize_period(period: str) -> str:
    p = str(period or "").strip().lower()
    return p if p in PERIODS else DEFAULT_PERIOD


def _month_shift(y: int, m: int, delta: int) -> tuple[int, int]:
    """(year, month) `delta` months before (y, m)."""
    idx = y * 12 + (m - 1) - delta
    return idx // 12, idx % 12 + 1


def _months_back(day: _date, n: int) -> _date:
    y, m = _month_shift(day.year, day.month, n)
    d = min(day.day, calendar.monthrange(y, m)[1])
    return _date(y, m, d)


def _period_range(period: str, today: _date) -> tuple[_date | None, _date]:
    """(start, end) dates for a period. ``all`` -> start is None (full history)."""
    if period == "monthly":
        start = _months_back(today, 1)
    elif period == "quarterly":
        # CALENDAR quarter, not a trailing 3-month window: quarters begin on
        # Jan 1, Apr 1, Jul 1 and Oct 1 (F17).
        start = _date(today.year, ((today.month - 1) // 3) * 3 + 1, 1)
    elif period == "ytd":
        start = _date(today.year, 1, 1)
    else:  # all
        start = None
    return start, today


# ---------------------------------------------------------------------------
# data loading (all lazy + defensive — never raises)
# ---------------------------------------------------------------------------


def _load_equity_series(period: str, paper: bool | None, client: Any) -> list[dict]:
    """Alpaca portfolio_history (daily) — one fetch long enough to also feed the
    monthly returns table. Returns [{equity, timestamp}]; [] when unavailable."""
    hist_period = {"monthly": "1Y", "quarterly": "1Y", "ytd": "1Y", "all": "5Y"}.get(period, "1Y")
    try:
        if client is None:
            from .data.alpaca import make_client

            client = make_client(paper=paper)
        if not client.configured:
            return []
        try:
            hist = client.portfolio_history(period=hist_period, timeframe="1D")
        except Exception:  # noqa: BLE001
            if hist_period == "1Y":
                return []
            hist = client.portfolio_history(period="1Y", timeframe="1D")
    except Exception:  # noqa: BLE001
        return []
    out = []
    for p in hist.get("points") or []:
        eq = _num(p.get("equity"))
        t = p.get("t")
        if eq is None or t is None:
            continue
        out.append({"equity": eq, "timestamp": t})
    return out


def _load_trades() -> list[dict]:
    try:
        from .agent.journal import trade_journal

        return trade_journal().list() or []
    except Exception:  # noqa: BLE001
        return []


def _load_plans() -> list[dict]:
    try:
        from .agent.plan import plan_store

        store = plan_store()
        plans = []
        for p in store.list(limit=200):
            full = store.get(p["id"])
            if full is not None:
                plans.append(full)
        return plans
    except Exception:  # noqa: BLE001
        return []


def _load_spy(start: _date | str | None, end: _date | str | None) -> list[dict]:
    """SPY close series [{date, close}] from the local cache, best-effort Yahoo
    auto-fetch when the cache is empty. Returns [] on any failure."""
    try:
        from .data.fetcher import DataFetcher
        from .data.local_cache import LocalCache

        cache = LocalCache()
        df = cache.load("SPY", start=start, end=end)
        if df is None or df.empty:
            try:
                DataFetcher(cache).fetch(
                    "SPY",
                    start=str(start or "2000-01-01"),
                    end=str(end or _date.today().isoformat()),
                    force=False,
                )
                df = cache.load("SPY", start=start, end=end)
            except Exception:  # noqa: BLE001
                df = None
        if df is None or df.empty:
            return []
        import pandas as pd

        out = []
        for i, row in df.iterrows():
            close = _num(row.get("Close"))
            if close is None:
                continue
            try:
                ts = pd.Timestamp(i)
                d = ts.date()
            except Exception:  # noqa: BLE001
                continue
            out.append({"date": d, "close": close})
        return out
    except Exception:  # noqa: BLE001
        return []


# ---------------------------------------------------------------------------
# normalization / metrics (pure, injectable)
# ---------------------------------------------------------------------------


def _equity_points(equity_series: list[dict]) -> list[dict]:
    """Normalize [{equity, timestamp|t}] -> deduped, date-sorted
    [{date, equity, ts}] (NaN/Inf/missing dropped)."""
    by_date: dict[_date, dict] = {}
    for rec in equity_series or []:
        if not isinstance(rec, dict):
            continue
        eq = _num(rec.get("equity"))
        if eq is None:
            continue
        ts = rec.get("timestamp")
        if ts is None:
            ts = rec.get("t")
        f = _num(ts)
        d = _utc_date(f) if f is not None else None
        if d is None:
            d = _to_date(rec.get("date"))
        if d is None:
            continue
        by_date[d] = {"date": d, "equity": eq, "ts": f if f is not None else _epoch(d)}
    return [by_date[d] for d in sorted(by_date)]


def _equity_metrics(pts: list[dict], start_date: _date | None, end_date: _date | None) -> dict | None:
    """Headline equity metrics over the window. None when <2 usable points."""
    window = pts
    if start_date is not None:
        window = [p for p in window if p["date"] >= start_date]
    if end_date is not None:
        window = [p for p in window if p["date"] <= end_date]
    if len(window) < 2:
        return None
    start_eq = window[0]["equity"]
    end_eq = window[-1]["equity"]
    days = max((window[-1]["date"] - window[0]["date"]).days, 0)
    # total_return is meaningless with a non-positive starting equity (e.g.
    # margin debt) — return None with a note instead of a bogus "-50%" (F13).
    total_return = (end_eq / start_eq - 1.0) if start_eq > 0 else None
    cagr = None
    # CAGR = fractional power of (end/start); guard both endpoints > 0 so a
    # negative ratio can never raise ValueError (F4).
    if total_return is not None and days >= 1 and start_eq > 0 and end_eq > 0:
        cagr = (end_eq / start_eq) ** (365.25 / days) - 1.0
    return {
        "start_date": str(window[0]["date"]),
        "end_date": str(window[-1]["date"]),
        "start_equity": _r(start_eq, 2),
        "end_equity": _r(end_eq, 2),
        "days": days,
        "n_points": len(window),
        "total_return": _r(total_return, 6),
        "cagr": _r(cagr, 6),
        "note": "Non-positive starting equity — returns and CAGR unavailable." if start_eq <= 0 else "",
    }


def _normalize_spy(spy_series: list[dict]) -> list[dict]:
    """Normalize [{date, close}] -> date-sorted [{date, close}]."""
    out = []
    for p in spy_series or []:
        if not isinstance(p, dict):
            continue
        close = _num(p.get("close"))
        if close is None:
            continue
        d = _to_date(p.get("date"))
        if d is None:
            continue
        out.append({"date": d, "close": close})
    return sorted(out, key=lambda p: p["date"])


def _benchmark(spy_series: list[dict], start_date: _date | str | None, end_date: _date | str | None) -> dict:
    """SPY return over the window. Graceful note when the cache is empty."""
    start = _to_date(start_date)
    end = _to_date(end_date)
    pts = _normalize_spy(spy_series)
    if start is not None:
        pts = [p for p in pts if p["date"] >= start]
    if end is not None:
        pts = [p for p in pts if p["date"] <= end]
    if len(pts) < 2:
        return {
            "symbol": "SPY",
            "spy_return": None,
            "excess_return": None,
            "start_date": str(start) if start else None,
            "end_date": str(end) if end else None,
            "note": "No SPY benchmark data covers this period (cached SPY history is empty).",
        }
    ret = (pts[-1]["close"] / pts[0]["close"] - 1.0) if pts[0]["close"] else None
    return {
        "symbol": "SPY",
        "spy_return": _r(ret, 6),
        "excess_return": None,
        "start_date": str(pts[0]["date"]),
        "end_date": str(pts[-1]["date"]),
        "note": "",
    }


def _trade_date(t: dict) -> _date | None:
    raw = t.get("date")
    if raw is not None:
        d = _to_date(raw)
        if d is not None:
            return d
    ts = t.get("ts")
    return _utc_date(ts) if ts is not None else None


def _filter_trades(trades: list[dict], start_date: _date | None, end_date: _date | None) -> tuple[list[dict], int]:
    """Trades inside [start_date, end_date]; (filtered, n_undated_excluded).

    A trade with no usable date (neither ``date`` nor ``ts``) cannot be placed
    in any window: it is kept only for the "all" period (start_date is None)
    and excluded from windowed periods so it never leaks into monthly /
    quarterly / YTD stats (F12).
    """
    out: list[dict] = []
    excluded = 0
    for t in trades or []:
        if not isinstance(t, dict):
            continue
        d = _trade_date(t)
        if d is None:
            if start_date is None:  # "all" — undated trades still count
                out.append(t)
            else:
                excluded += 1
            continue
        if start_date is not None and d < start_date:
            continue
        if end_date is not None and d > end_date:
            continue
        out.append(t)
    return out, excluded


def _trade_stats(trades: list[dict]) -> dict:
    """Trade stats over ONE population: trades with a numeric ``pnl``.

    A trade whose pnl is missing / non-numeric is counted in neither
    ``n_trades`` nor the ``win_rate`` denominator, so the two always agree
    (F11). ``trades_with_pnl`` / ``trades_skipped_no_pnl`` make that visible.
    """
    with_pnl: list[tuple[dict, float]] = []
    skipped = 0
    for t in trades or []:
        p = _num(t.get("pnl"))
        if p is None:
            skipped += 1
            continue
        with_pnl.append((t, p))
    pnls = [p for _, p in with_pnl]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses)) or 0.0
    r_vals = [_num(t.get("r_multiple")) for t, _ in with_pnl]
    r_vals = [r for r in r_vals if r is not None]
    profit_factor = (gross_win / gross_loss) if (gross_win and gross_loss) else None
    return {
        "n_trades": len(with_pnl),
        "trades_with_pnl": len(with_pnl),
        "trades_skipped_no_pnl": skipped,
        "win_rate": _r(len(wins) / len(pnls), 4) if pnls else None,
        "avg_r": _r(sum(r_vals) / len(r_vals), 4) if r_vals else None,
        "profit_factor": _r(profit_factor, 4),
        "net_pnl": _r(sum(pnls), 2),
        "max_drawdown": None,
    }


def _drawdown_metrics(pts: list[dict], start_date: _date | None, end_date: _date | None) -> dict | None:
    """Max drawdown over the window (reuses drawdown.compute_drawdown)."""
    window = pts
    if start_date is not None:
        window = [p for p in window if p["date"] >= start_date]
    if end_date is not None:
        window = [p for p in window if p["date"] <= end_date]
    series = [{"equity": p["equity"], "timestamp": p["ts"]} for p in window]
    return compute_drawdown(series)


def _monthly_table(eq_pts: list[dict], spy_series: list[dict], end_date: _date | None) -> list[dict]:
    """Last 12 calendar months of portfolio vs SPY returns + cumulative.

    A return is reported only when the previous data point comes from the
    immediately preceding calendar month. A multi-month gap (e.g. Sep -> Nov
    with nothing in Oct) is surfaced as a span-labeled row with
    ``return_pct: None`` instead of attributing a multi-month move to a single
    month label, and ``cumulative`` compounds clean single-month returns only
    (F5).
    """
    if not eq_pts:
        return []
    end_d = end_date or eq_pts[-1]["date"]
    eq_map = {p["date"]: p["equity"] for p in eq_pts}
    spy_map = {p["date"]: p["close"] for p in _normalize_spy(spy_series)}

    def _month_end_val(mapping: dict, month_start: _date) -> float | None:
        y, m = month_start.year, month_start.month
        last = calendar.monthrange(y, m)[1]
        candidates = [d for d in mapping if _date(y, m, 1) <= d <= _date(y, m, last)]
        if not candidates:
            return None
        return mapping[max(candidates)]

    data_months = sorted({(p["date"].year, p["date"].month) for p in eq_pts})
    end_month = _date(end_d.year, end_d.month, 1)
    rows: list[dict] = []
    cum = 1.0
    prev_eq: float | None = None
    prev_spy: float | None = None
    prev_spy_month: tuple[int, int] | None = None
    for k in range(MONTHLY_ROWS - 1, -1, -1):
        y, m = _month_shift(end_month.year, end_month.month, k)
        month_start = _date(y, m, 1)
        prev_month = _month_shift(y, m, 1)
        eq_cur = _month_end_val(eq_map, month_start)
        spy_cur = _month_end_val(spy_map, month_start)
        # last calendar month with equity data strictly BEFORE this one
        prev_data = max([dm for dm in data_months if dm < (y, m)], default=None)

        if eq_cur is not None and prev_data == prev_month:
            # clean single-month return
            ret = (eq_cur / prev_eq - 1.0) if prev_eq else None
            label = f"{y:04d}-{m:02d}"
        elif eq_cur is not None:
            # data exists but the previous data month is not the immediately
            # preceding one -> a multi-month move. Surface it as a span, never
            # as a single-month label (F5).
            if prev_data is None:
                label = f"{y:04d}-{m:02d}"
            else:
                py, pm = prev_data
                label = f"{py:04d}-{pm:02d}\u2013{y:04d}-{m:02d}"
            ret = None
        else:
            # no equity data this calendar month
            next_data = min([dm for dm in data_months if dm >= (y, m)], default=None)
            if prev_data is not None and next_data is not None and next_data != prev_data:
                py, pm = prev_data
                ny, nm = next_data
                label = f"{py:04d}-{pm:02d}\u2013{ny:04d}-{nm:02d}"
            else:
                label = f"{y:04d}-{m:02d}"
            ret = None

        if ret is not None:
            cum *= 1.0 + ret

        if (
            ret is not None
            and spy_cur is not None
            and prev_spy is not None
            and prev_spy > 0
            and prev_spy_month == prev_month
        ):
            spy_ret = spy_cur / prev_spy - 1.0
        else:
            spy_ret = None

        rows.append(
            {
                "month": label,
                "return_pct": _r(ret, 6),
                "spy_pct": _r(spy_ret, 6),
                "cumulative": _r(cum - 1.0, 6) if ret is not None else None,
            }
        )
        if eq_cur is not None:
            prev_eq = eq_cur
        if spy_cur is not None:
            prev_spy = spy_cur
            prev_spy_month = (y, m)
    return rows


# ---------------------------------------------------------------------------
# public entry point
# ---------------------------------------------------------------------------


def performance_report(
    period: str = DEFAULT_PERIOD,
    *,
    equity_series: list[dict] | None = None,
    trades: list[dict] | None = None,
    plans: list[dict] | None = None,
    spy_series: list[dict] | None = None,
    paper: bool | None = None,
    client: Any = None,
    now: _date | None = None,
) -> dict:
    """Build the investor performance report for a period.

    Args:
        period: ``monthly`` (default), ``quarterly``, ``ytd`` or ``all``.
        equity_series: injectable ``[{equity, timestamp|t}]`` (defaults to the
            Alpaca portfolio-history source, same as the Drawdown dashboard).
        trades / plans / spy_series: injectable data sources for tests; when
            None they are loaded from the journal, plan store and SPY cache.

    Returns a JSON-safe dict::
        {
          period, period_label, date_range, generated_at,
          total_return, cagr, start_equity, end_equity,
          benchmark: {symbol, spy_return, excess_return, note},
          stats: {n_trades, win_rate, avg_r, profit_factor, max_drawdown, net_pnl},
          attribution: {top_symbols, top_plans, plan_vs_adhoc, totals},
          monthly_returns: [{month, return_pct, spy_pct, cumulative}],
          note,
        }

    Never raises on missing data — graceful empties + a ``note`` instead.
    """
    period = _normalize_period(period)
    label = PERIODS[period]
    today = now or datetime.now(timezone.utc).date()
    start_date, end_date = _period_range(period, today)
    generated_at = datetime.now(timezone.utc).isoformat()

    # --- equity curve + headline return -------------------------------------
    if equity_series is None:
        equity_series = _load_equity_series(period, paper, client)
    eq_pts = _equity_points(equity_series)
    headline = _equity_metrics(eq_pts, start_date, end_date)

    # --- trades / plans / stats ---------------------------------------------
    if trades is None:
        trades = _load_trades()
    if plans is None:
        plans = _load_plans()
    period_trades, undated_excluded = _filter_trades(trades, start_date, end_date)
    stats = _trade_stats(period_trades)

    dd = _drawdown_metrics(eq_pts, start_date, end_date)
    stats["max_drawdown"] = _r(dd.get("max_drawdown_pct"), 6) if dd else None

    # --- benchmark vs SPY ----------------------------------------------------
    table_start = _months_back(end_date, MONTHLY_ROWS - 1)
    ref_start = table_start
    if headline and headline.get("start_date"):
        hs = _to_date(headline["start_date"])
        if hs is not None and (ref_start is None or hs < ref_start):
            ref_start = hs
    if spy_series is None:
        spy_series = _load_spy(ref_start, end_date)
    bench_start = (headline or {}).get("start_date") if headline else start_date
    bench_end = (headline or {}).get("end_date") if headline else end_date
    bench = _benchmark(spy_series, bench_start, bench_end)
    if (
        headline
        and headline.get("total_return") is not None
        and bench.get("spy_return") is not None
    ):
        bench["excess_return"] = _r(headline["total_return"] - bench["spy_return"], 6)

    # --- attribution (reuses attribution_overview) ---------------------------
    attrib = attribution_overview(period_trades, plans, period_days=100000)
    attribution = {
        "top_symbols": attrib.get("by_symbol", [])[:5],
        "top_plans": attrib.get("by_plan", [])[:5],
        "plan_vs_adhoc": attrib.get("plan_vs_adhoc"),
        "totals": attrib.get("totals"),
    }

    # --- monthly returns table ------------------------------------------------
    months = _monthly_table(eq_pts, spy_series, end_date)

    if headline:
        date_range = {"start": headline["start_date"], "end": headline["end_date"]}
    else:
        date_range = {
            "start": str(start_date) if start_date else None,
            "end": str(end_date),
        }

    note = ""
    if not headline:
        note = (
            "No equity history available for this period — returns and drawdown are "
            "unavailable (Alpaca portfolio history empty or unconfigured). Trade "
            "stats and attribution are still computed from the journal."
        )
    elif not bench.get("spy_return"):
        note = "SPY benchmark history is empty for this period — benchmark comparison unavailable."
    if undated_excluded:
        note = (note + " " if note else "") + (
            f"{undated_excluded} trade(s) had no usable date and were excluded from this "
            "windowed period (undated trades only count in the 'all' report)."
        )
    stats["trades_undated_excluded"] = undated_excluded

    return {
        "period": period,
        "period_label": label,
        "date_range": date_range,
        "generated_at": generated_at,
        "total_return": (headline or {}).get("total_return"),
        "cagr": (headline or {}).get("cagr"),
        "start_equity": (headline or {}).get("start_equity"),
        "end_equity": (headline or {}).get("end_equity"),
        "benchmark": bench,
        "stats": stats,
        "attribution": attribution,
        "monthly_returns": months,
        "note": note,
    }