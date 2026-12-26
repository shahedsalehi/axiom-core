"""Investor / performance reporting tests (feature #16).

Covers performance_report over empty/mock data: graceful empty-state, headline
returns + CAGR, benchmark vs SPY + excess, trade stats, max drawdown, monthly
returns table, attribution, period windows and JSON-safety.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.reporting import performance_report

NOW = date(2026, 8, 17)


def _epoch(d: date) -> float:
    """UTC-midnight epoch for a date (deterministic across timezones)."""
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()


def _eq(pairs):
    """Equity series from [(date, equity)] pairs."""
    return [{"equity": v, "timestamp": _epoch(d)} for d, v in pairs]


def _trade(symbol, pnl, day="2026-08-01", r=None):
    t = {"symbol": symbol, "pnl": float(pnl), "date": day, "ts": _epoch(date.fromisoformat(day))}
    if r is not None:
        t["r_multiple"] = r
    return t


def test_empty_input_is_graceful():
    r = performance_report(now=NOW, equity_series=[], trades=[], plans=[], spy_series=[])
    assert r["period"] == "monthly"
    assert r["period_label"] == "Monthly"
    assert r["total_return"] is None
    assert r["cagr"] is None
    assert r["start_equity"] is None
    assert r["end_equity"] is None
    assert r["benchmark"]["spy_return"] is None
    assert r["benchmark"]["excess_return"] is None
    assert r["stats"]["n_trades"] == 0
    assert r["stats"]["max_drawdown"] is None
    assert r["attribution"]["top_symbols"] == []
    assert r["monthly_returns"] == []
    assert "No equity history" in (r["note"] or "")


def test_unknown_period_falls_back_to_monthly():
    r = performance_report("yearly", now=NOW, equity_series=[], trades=[], plans=[], spy_series=[])
    assert r["period"] == "monthly"
    assert r["period_label"] == "Monthly"


def test_total_return_and_cagr():
    eq = _eq([(date(2026, 7, 17), 100.0), (date(2026, 8, 15), 110.0)])
    r = performance_report("monthly", now=NOW, equity_series=eq, trades=[], plans=[], spy_series=[])
    assert round(r["total_return"], 4) == 0.1
    assert r["cagr"] is not None and r["cagr"] > 0.1
    assert r["start_equity"] == 100.0
    assert r["end_equity"] == 110.0
    assert r["date_range"]["start"] == "2026-07-17"
    assert r["date_range"]["end"] == "2026-08-15"


def test_benchmark_and_excess_return():
    eq = _eq([(date(2026, 7, 17), 100.0), (date(2026, 8, 15), 110.0)])
    spy = [{"date": "2026-07-17", "close": 400.0}, {"date": "2026-08-15", "close": 420.0}]
    r = performance_report("monthly", now=NOW, equity_series=eq, trades=[], plans=[], spy_series=spy)
    assert r["benchmark"]["symbol"] == "SPY"
    assert round(r["benchmark"]["spy_return"], 4) == 0.05
    assert round(r["benchmark"]["excess_return"], 4) == 0.05
    assert r["benchmark"]["note"] == ""


def test_empty_benchmark_returns_graceful_note():
    eq = _eq([(date(2026, 7, 17), 100.0), (date(2026, 8, 15), 105.0)])
    r = performance_report("monthly", now=NOW, equity_series=eq, trades=[], plans=[], spy_series=[])
    assert r["benchmark"]["spy_return"] is None
    assert r["benchmark"]["excess_return"] is None
    assert "SPY" in (r["benchmark"]["note"] or "")
    assert "SPY benchmark" in (r["note"] or "")


def test_trade_stats():
    trades = [
        _trade("AAPL", 300, "2026-07-20", r=3.0),
        _trade("AAPL", -100, "2026-07-21", r=-1.0),
        _trade("MSFT", 100, "2026-08-01", r=1.0),
        _trade("NVDA", -200, "2026-05-01", r=-2.0),  # outside the monthly window
    ]
    r = performance_report("monthly", now=NOW, equity_series=[], trades=trades, plans=[], spy_series=[])
    s = r["stats"]
    assert s["n_trades"] == 3
    assert round(s["win_rate"], 4) == round(2 / 3, 4)
    assert round(s["avg_r"], 4) == 1.0  # (3 - 1 + 1) / 3
    assert round(s["profit_factor"], 4) == 4.0  # 400 gross win / 100 gross loss


def test_max_drawdown_from_equity():
    days = [date(2026, 7, 17 + i) for i in range(6)]
    eq = _eq(list(zip(days, [100, 120, 110, 96, 100, 125])))
    r = performance_report("monthly", now=NOW, equity_series=eq, trades=[], plans=[], spy_series=[])
    assert r["stats"]["max_drawdown"] is not None
    assert round(r["stats"]["max_drawdown"], 4) == 0.2  # (120 - 96) / 120


def test_quarterly_window_is_calendar_quarter():
    # "quarterly" is the CALENDAR quarter (Jul 1 -> today), not a trailing
    # 3-month window (F17): a June trade is outside Q3, a July trade is in.
    trades = [
        _trade("OLD", 999, "2026-06-15"),
        _trade("NEW", 10, "2026-07-15"),
    ]
    r = performance_report("quarterly", now=NOW, equity_series=[], trades=trades, plans=[], spy_series=[])
    assert r["stats"]["n_trades"] == 1
    assert r["stats"]["net_pnl"] == 10.0


def test_quarterly_period_range_starts_on_calendar_quarter_boundary():
    from app.reporting import _period_range

    # today = 2026-08-15 -> Q3 starts 2026-07-01 (F17)
    start, end = _period_range("quarterly", date(2026, 8, 15))
    assert start == date(2026, 7, 1)
    assert end == date(2026, 8, 15)
    start, _ = _period_range("quarterly", date(2026, 1, 30))
    assert start == date(2026, 1, 1)
    start, _ = _period_range("quarterly", date(2026, 12, 31))
    assert start == date(2026, 10, 1)


def test_monthly_returns_table_shape_and_cumulative():
    eq = []
    d = date(2026, 1, 1)
    i = 0
    while d <= date(2026, 8, 15):
        eq.append({"equity": 100.0 + i * 0.25, "timestamp": _epoch(d)})
        i += 1
        d = date.fromordinal(d.toordinal() + 1)
    r = performance_report("all", now=NOW, equity_series=eq, trades=[], plans=[], spy_series=[])
    rows = r["monthly_returns"]
    assert len(rows) == 12
    assert rows[0]["month"] < rows[-1]["month"]
    assert rows[0]["return_pct"] is None  # Sep-Dec 2025 have no equity data
    assert rows[-1]["month"] == "2026-08"
    assert rows[-1]["return_pct"] is not None
    assert rows[-1]["cumulative"] is not None
    assert rows[-1]["cumulative"] > 0
    for row in rows:
        assert set(row) == {"month", "return_pct", "spy_pct", "cumulative"}


def test_monthly_returns_table_gap_is_span_labeled():
    # Data in Jan/Feb, a gap over Mar, data resumes Apr/May. The empty March
    # row AND the post-gap April row must be span-labeled "2026-02–2026-04"
    # with return_pct None — the Feb->Apr move is never attributed to a single
    # month label, and cumulative only compounds clean single-month returns (F5).
    eq = _eq(
        [
            (date(2026, 1, 15), 100.0),
            (date(2026, 2, 14), 110.0),
            (date(2026, 4, 15), 121.0),
            (date(2026, 5, 15), 133.1),
        ]
    )
    r = performance_report("all", now=NOW, equity_series=eq, trades=[], plans=[], spy_series=[])
    rows = r["monthly_returns"]
    assert len(rows) == 12

    feb = next(row for row in rows if row["month"] == "2026-02")
    assert feb["return_pct"] == pytest.approx(0.1)
    assert feb["cumulative"] == pytest.approx(0.1)

    span = [row for row in rows if "\u2013" in row["month"]]
    assert len(span) == 2  # the empty March + the post-gap April
    for row in span:
        assert row["month"] == "2026-02\u20132026-04"
        assert row["return_pct"] is None
        assert row["cumulative"] is None
    # neither "2026-03" nor "2026-04" carries the Feb->Apr multi-month move
    assert not any(row["month"] in ("2026-03", "2026-04") for row in rows)

    may = next(row for row in rows if row["month"] == "2026-05")
    assert may["return_pct"] == pytest.approx(0.1)
    assert may["cumulative"] == pytest.approx(0.21)


def test_trade_stats_denominators_agree_with_non_numeric_pnl():
    # One trade has a non-numeric pnl: it must be excluded from BOTH n_trades
    # and the win_rate denominator, so the two always agree (F11).
    trades = [
        _trade("AAPL", 100, "2026-08-01"),
        _trade("MSFT", -50, "2026-08-02"),
        {"symbol": "NVDA", "pnl": "not-a-number", "date": "2026-08-03"},  # no numeric pnl
    ]
    r = performance_report("monthly", now=NOW, equity_series=[], trades=trades, plans=[], spy_series=[])
    s = r["stats"]
    assert s["n_trades"] == 2
    assert s["trades_with_pnl"] == 2
    assert s["trades_skipped_no_pnl"] == 1
    assert s["win_rate"] == pytest.approx(0.5)  # 1 win / 2 with-pnl trades
    assert s["net_pnl"] == 50.0


def test_undated_trades_excluded_from_windowed_but_kept_in_all():
    # A trade with neither date nor ts cannot be placed in any window (F12):
    # windowed periods drop it (with a note), "all" keeps it.
    dated = _trade("AAPL", 100, "2026-08-01")
    undated = {"symbol": "NVDA", "pnl": 50.0}

    r = performance_report("monthly", now=NOW, equity_series=[], trades=[dated, undated], plans=[], spy_series=[])
    assert r["stats"]["n_trades"] == 1
    assert r["stats"]["net_pnl"] == 100.0
    assert r["stats"]["trades_undated_excluded"] == 1
    assert "excluded" in (r["note"] or "")

    r_all = performance_report("all", now=NOW, equity_series=[], trades=[dated, undated], plans=[], spy_series=[])
    assert r_all["stats"]["n_trades"] == 2
    assert r_all["stats"]["net_pnl"] == 150.0
    assert r_all["stats"]["trades_undated_excluded"] == 0


def test_attribution_top_symbols_and_plans():
    trades = [
        _trade("AAPL", 500, "2026-08-01"),
        _trade("NVDA", 200, "2026-08-02"),
        _trade("MSFT", -100, "2026-08-03"),
    ]
    plans = [
        {
            "id": "p1",
            "title": "Tech swing",
            "date": "2026-07-25",
            "kind": "weekly",
            "strategy": "breakout",
            "trade_plan": [{"symbol": "AAPL", "side": "long"}],
        }
    ]
    r = performance_report("monthly", now=NOW, equity_series=[], trades=trades, plans=plans, spy_series=[])
    top = r["attribution"]["top_symbols"]
    assert [t["symbol"] for t in top] == ["AAPL", "NVDA", "MSFT"]
    assert top[0]["pnl"] == 500.0
    plans_out = r["attribution"]["top_plans"]
    assert plans_out and plans_out[0]["plan_id"] == "p1"
    assert plans_out[0]["pnl"] == 500.0
    assert r["attribution"]["totals"]["total_pnl"] == 600.0


def test_output_is_json_safe():
    eq = [
        {"equity": float("nan"), "timestamp": _epoch(date(2026, 7, 17))},
        {"equity": 110.0, "timestamp": _epoch(date(2026, 8, 15))},
    ]
    trades = [_trade("AAPL", float("inf"), "2026-08-01", r=float("nan"))]
    spy = [{"date": "2026-07-17", "close": float("nan")}, {"date": "2026-08-15", "close": 420.0}]
    r = performance_report("monthly", now=NOW, equity_series=eq, trades=trades, plans=[], spy_series=spy)

    def _walk(o):
        if isinstance(o, dict):
            for v in o.values():
                _walk(v)
        elif isinstance(o, list):
            for v in o:
                _walk(v)
        elif isinstance(o, float):
            assert o == o and o not in (float("inf"), float("-inf")), o

    _walk(r)
    assert r["stats"]["win_rate"] is None
    assert r["stats"]["avg_r"] is None