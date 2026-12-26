"""Plan grading coverage: grade_plan (win/loss/open/unresolved, R-multiple math,
MAE/MFE) + strategy_curves grouping + the /api/grading endpoints (handlers
called directly with mocked stores — TestClient needs httpx, not installed)."""

from __future__ import annotations

import pytest

import app.main as main
from app.grading import grade_plan, strategy_curves

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _idea(**overrides):
    idea = {
        "plan_id": "plan1",
        "symbol": "SPY",
        "side": "long",
        "entry": 100.0,
        "stop": 90.0,
        "target": 120.0,
        "strategy": "momentum",
        "date": "2026-01-05",
    }
    idea.update(overrides)
    return idea


def _trade(**overrides):
    trade = {
        "symbol": "SPY",
        "side": "long",
        "entry": 100.0,
        "exit": 125.0,
        "qty": 1,
        "pnl": 25.0,
        "date": "2026-01-20",
    }
    trade.update(overrides)
    return trade


# ---------------------------------------------------------------------------
# grade_plan — resolved from real trades
# ---------------------------------------------------------------------------


def test_grade_win_via_trade():
    g = grade_plan(_idea(), trades=[_trade()])
    assert g["outcome"] == "win"
    assert g["status"] == "resolved"
    assert g["hit"] is True
    assert g["r_multiple"] == 2.5  # 25 pnl / (100-90) risk
    assert g["plan_id"] == "plan1"
    assert g["symbol"] == "SPY"
    assert g["strategy"] == "momentum"


def test_grade_loss_via_trade():
    t = _trade(exit=85.0, pnl=-15.0)
    g = grade_plan(_idea(), trades=[t])
    assert g["outcome"] == "loss"
    assert g["hit"] is False
    assert g["r_multiple"] == -1.5


def test_r_multiple_honors_trade_r_multiple():
    t = _trade(pnl=20.0, r_multiple=2.0)
    g = grade_plan(_idea(), trades=[t])
    assert g["r_multiple"] == 2.0


def test_r_multiple_with_qty():
    # dollar risk = |100-90| * 2 = 20; pnl = +40 -> R = 2.0
    t = _trade(qty=2, pnl=40.0, r_multiple=None)
    g = grade_plan(_idea(qty=2), trades=[t])
    assert g["r_multiple"] == 2.0


def test_grade_open_trade_without_exit():
    t = _trade(exit=None, pnl=None)
    g = grade_plan(_idea(), trades=[t])
    assert g["outcome"] == "open"
    assert g["status"] == "open"
    assert g["r_multiple"] is None


def test_grade_unresolved_no_trade_no_bars():
    g = grade_plan(_idea(), trades=None, bars=None)
    assert g["outcome"] == "unresolved"
    assert g["status"] == "unresolved"
    assert g["r_multiple"] is None


def test_grade_unresolved_no_risk_defined():
    # no stop -> cannot compute an R-multiple
    g = grade_plan(_idea(stop=None), trades=[_trade()], bars=None)
    assert g["outcome"] == "unresolved"
    assert g["r_multiple"] is None


# ---------------------------------------------------------------------------
# grade_plan — inferred from later bars
# ---------------------------------------------------------------------------


def test_bar_inferred_win_long():
    bars = [
        {"date": "2026-01-06", "high": 105.0, "low": 101.0, "close": 103.0},
        {"date": "2026-01-07", "high": 125.0, "low": 102.0, "close": 124.0},
        {"date": "2026-01-08", "high": 126.0, "low": 123.0, "close": 125.0},
    ]
    g = grade_plan(_idea(), trades=None, bars=bars)
    assert g["outcome"] == "win"
    assert g["hit"] is True
    assert g["r_multiple"] == 2.0  # (120-100)/10
    assert g["exit_date"] == "2026-01-07"


def test_bar_inferred_loss_long():
    bars = [
        {"date": "2026-01-06", "high": 103.0, "low": 88.0, "close": 90.0},
        {"date": "2026-01-07", "high": 95.0, "low": 87.0, "close": 91.0},
    ]
    g = grade_plan(_idea(), trades=None, bars=bars)
    assert g["outcome"] == "loss"
    assert g["hit"] is False
    assert g["r_multiple"] == -1.0  # stop fill -> risk exactly -1R


def test_bar_inferred_stop_wins_on_same_bar_as_target():
    # both stop (90) and target (120) touched on 01-06 -> conservative stop
    bars = [{"date": "2026-01-06", "high": 121.0, "low": 89.0, "close": 100.0}]
    g = grade_plan(_idea(), trades=None, bars=bars)
    assert g["outcome"] == "loss"
    assert g["r_multiple"] == -1.0


def test_bar_inferred_loss_short():
    idea = _idea(side="short", entry=100.0, stop=110.0, target=80.0)
    bars = [{"date": "2026-01-06", "high": 112.0, "low": 99.0, "close": 111.0}]
    g = grade_plan(idea, trades=None, bars=bars)
    assert g["outcome"] == "loss"
    assert g["r_multiple"] == -1.0


def test_bar_inferred_still_open_with_bars_after_entry():
    bars = [{"date": "2026-01-06", "high": 101.0, "low": 98.0, "close": 100.0}]
    g = grade_plan(_idea(), trades=None, bars=bars)
    assert g["outcome"] == "open"
    assert g["status"] == "open"


def test_compact_bar_shape_supported():
    # the shape produced by LocalCache.to_records: {t,o,h,l,c}
    bars = [{"t": "2026-01-06", "o": 100.0, "h": 121.0, "l": 89.0, "c": 100.0}]
    g = grade_plan(_idea(), trades=None, bars=bars)
    assert g["outcome"] == "loss"


# ---------------------------------------------------------------------------
# MAE / MFE
# ---------------------------------------------------------------------------


def test_mae_mfe_long_in_r_units():
    bars = [
        {"date": "2026-01-06", "high": 108.0, "low": 92.0, "close": 106.0},
        {"date": "2026-01-07", "high": 130.0, "low": 104.0, "close": 128.0},
    ]
    g = grade_plan(_idea(), trades=None, bars=bars)
    # MAE = (100 - 92)/10 = 0.8R ; MFE = (130 - 100)/10 = 3R
    assert g["mae_r"] == 0.8
    assert g["mfe_r"] == 3.0


def test_mae_mfe_short():
    idea = _idea(side="short", entry=100.0, stop=110.0, target=80.0)
    bars = [
        {"date": "2026-01-06", "high": 106.0, "low": 93.0, "close": 95.0},
        {"date": "2026-01-07", "high": 103.0, "low": 82.0, "close": 83.0},
    ]
    g = grade_plan(idea, trades=None, bars=bars)
    # MAE = (106 - 100)/10 = 0.6R ; MFE = (100 - 82)/10 = 1.8R
    assert g["mae_r"] == 0.6
    assert g["mfe_r"] == 1.8


def test_mae_mfe_none_without_bars():
    g = grade_plan(_idea(), trades=[_trade()], bars=None)
    assert g["mae_r"] is None
    assert g["mfe_r"] is None


# ---------------------------------------------------------------------------
# strategy_curves
# ---------------------------------------------------------------------------


def _curves_fixture():
    plans = [
        {
            "id": "p1",
            "date": "2026-01-05",
            "kind": "morning",
            "trade_plan": [
                {"symbol": "SPY", "side": "long", "entry": 100.0, "stop": 90.0, "target": 120.0, "strategy": "momentum"},
                {"symbol": "QQQ", "side": "long", "entry": 100.0, "stop": 90.0, "target": 120.0, "strategy": "momentum"},
                {"symbol": "GLD", "side": "long", "entry": 200.0, "stop": 195.0, "target": 210.0, "strategy": "mean_rev"},
            ],
        },
        {
            "id": "p2",
            "date": "2026-01-12",
            "kind": "morning",
            "trade_plan": [
                # DIA has no matching trade and no bars -> unresolved -> skipped
                {"symbol": "DIA", "side": "long", "entry": 100.0, "stop": 90.0, "target": 120.0, "strategy": "momentum"},
            ],
        },
    ]
    trades = [
        _trade(symbol="SPY", pnl=25.0, r_multiple=2.5, date="2026-01-20"),   # win +2.5R
        _trade(symbol="QQQ", pnl=-15.0, r_multiple=-1.5, date="2026-01-21"),  # loss -1.5R
        _trade(symbol="GLD", pnl=-10.0, r_multiple=-2.0, date="2026-01-22"),  # loss -2R
    ]
    return plans, trades


def test_strategy_curves_grouping_and_skip_open():
    plans, trades = _curves_fixture()
    result = strategy_curves(plans, trades)
    names = {s["name"]: s for s in result["strategies"]}

    mom = names["momentum"]
    assert mom["count"] == 2
    assert mom["win_rate"] == 0.5
    assert mom["total_r"] == 1.0          # 2.5 - 1.5
    assert mom["avg_r"] == 0.5
    assert mom["expectancy_r"] == 0.5     # 0.5*2.5 - 0.5*1.5

    mr = names["mean_rev"]
    assert mr["count"] == 1
    assert mr["win_rate"] == 0.0
    assert mr["total_r"] == -2.0

    # cumulative curve rises then falls for momentum (p2 idea skipped)
    curve = mom["curve"]
    assert [p["cumulative_r"] for p in curve] == [2.5, 1.0]
    assert all(p["date"] == "2026-01-05" for p in curve)


def test_strategy_curves_overall():
    plans, trades = _curves_fixture()
    result = strategy_curves(plans, trades)
    o = result["overall"]
    assert o["n_plans"] == 1          # only p1 has closed ideas
    assert o["n_ideas"] == 3
    assert o["wins"] == 1
    assert o["losses"] == 2
    assert o["total_r"] == -1.0       # 2.5 - 1.5 - 2.0
    assert o["win_rate"] == round(1 / 3, 4)


def test_strategy_curves_empty():
    result = strategy_curves([], trades=None, bars_by_symbol=None)
    assert result["strategies"] == []
    assert result["overall"]["n_ideas"] == 0


def test_strategy_curves_skips_plans_with_no_outcome():
    plans = [
        {"id": "p1", "date": "2026-01-05", "trade_plan": [
            {"symbol": "SPY", "side": "long", "entry": 100.0, "stop": 90.0, "target": 120.0, "strategy": "x"},
        ]}
    ]
    result = strategy_curves(plans, trades=None, bars_by_symbol=None)
    assert result["strategies"] == []
    assert result["overall"]["n_ideas"] == 0


def test_strategy_fallback_to_plan_kind():
    plans = [
        {"id": "p1", "date": "2026-01-05", "kind": "morning", "trade_plan": [
            {"symbol": "SPY", "side": "long", "entry": 100.0, "stop": 90.0, "target": 120.0},
        ]}
    ]
    result = strategy_curves(plans, trades=[_trade(symbol="SPY", pnl=25.0, r_multiple=2.5)])
    assert result["strategies"][0]["name"] == "morning"
    assert result["strategies"][0]["count"] == 1


# ---------------------------------------------------------------------------
# endpoints (handlers called directly, stores mocked)
# ---------------------------------------------------------------------------


class _FakePlanStore:
    def __init__(self, plans):
        self._plans = plans

    def list(self, limit=200):
        return [{"id": p["id"], "date": p.get("date")} for p in self._plans[:limit]]

    def get(self, pid):
        return next((p for p in self._plans if p["id"] == pid), None)


class _FakeJournal:
    def __init__(self, trades):
        self._trades = trades

    def list(self):
        return self._trades


class _FakeCache:
    def load(self, *a, **k):
        return None


@pytest.fixture
def grading_env(monkeypatch):
    import app.agent.plan as plan_mod
    import app.agent.journal as journal_mod

    plans, trades = _curves_fixture()
    monkeypatch.setattr(plan_mod, "plan_store", lambda: _FakePlanStore(plans))
    monkeypatch.setattr(journal_mod, "trade_journal", lambda: _FakeJournal(trades))
    monkeypatch.setattr(main, "cache", _FakeCache())


def test_overview_endpoint(grading_env):
    body = main.api_grading_overview()
    assert body.get("error") is None
    assert "generated_at" in body
    names = {s["name"] for s in body["strategies"]}
    assert names == {"momentum", "mean_rev"}
    assert body["overall"]["n_ideas"] == 3
    # per-plan rollup
    assert body["plans"][0]["plan_id"] == "p1"
    assert body["plans"][0]["n_ideas"] == 3


def test_overview_endpoint_never_500s(grading_env, monkeypatch):
    import app.agent.plan as plan_mod

    def _boom():
        raise RuntimeError("store down")

    monkeypatch.setattr(plan_mod, "plan_store", _boom)
    body = main.api_grading_overview()
    assert body["strategies"] == []
    assert body["overall"] == {}
    assert "error" in body


def test_plan_endpoint(grading_env):
    body = main.api_grading_plan("p1")
    assert body["plan_id"] == "p1"
    assert body["summary"]["n_ideas"] == 3
    assert body["summary"]["resolved"] == 3
    assert body["summary"]["wins"] == 1
    assert body["summary"]["losses"] == 2
    assert body["summary"]["total_r"] == -1.0
    assert {i["symbol"] for i in body["ideas"]} == {"SPY", "QQQ", "GLD"}


def test_plan_endpoint_open_idea():
    import app.agent.plan as plan_mod
    import app.agent.journal as journal_mod
    import pytest as _pt

    plans = [
        {
            "id": "pX",
            "date": "2026-01-05",
            "title": "Open plan",
            "trade_plan": [
                {"symbol": "SPY", "side": "long", "entry": 100.0, "stop": 90.0, "target": 120.0, "strategy": "x"},
            ],
        }
    ]
    trades = [_trade(symbol="SPY", exit=None, pnl=None)]
    with _pt.MonkeyPatch.context() as mp:
        mp.setattr(plan_mod, "plan_store", lambda: _FakePlanStore(plans))
        mp.setattr(journal_mod, "trade_journal", lambda: _FakeJournal(trades))
        mp.setattr(main, "cache", _FakeCache())
        body = main.api_grading_plan("pX")
    assert body["ideas"][0]["outcome"] == "open"
    assert body["summary"]["resolved"] == 0
    assert body["summary"]["open"] == 1


def test_plan_endpoint_404(grading_env):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as excinfo:
        main.api_grading_plan("does-not-exist")
    assert excinfo.value.status_code == 404
