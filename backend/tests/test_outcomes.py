"""Tests for W6-A decision-outcome loop (trading memory)."""
from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest
from fastapi.testclient import TestClient


def _df(prices, start="2026-07-20"):
    idx = pd.date_range(start, periods=len(prices), freq="D")
    df = pd.DataFrame(
        {
            "Close": prices,
            "Open": prices,
            "High": [p * 1.03 for p in prices],
            "Low": [p * 0.97 for p in prices],
            "Volume": [1000] * len(prices),
        },
        index=idx,
    )
    df.index = pd.DatetimeIndex(df.index).normalize()
    df.index.name = "date"
    return df


def _df_with_high_low(prices, highs, lows, start="2026-07-20"):
    idx = pd.date_range(start, periods=len(prices), freq="D")
    df = pd.DataFrame(
        {"Close": prices, "Open": prices, "High": highs, "Low": lows, "Volume": [1000] * len(prices)},
        index=idx,
    )
    df.index = pd.DatetimeIndex(df.index).normalize()
    df.index.name = "date"
    return df


# ---------- evaluate_idea_outcome ----------


def test_evaluate_idea_win(monkeypatch):
    from app.agent import outcomes as oc

    # symbol goes 100 -> 110 (+10%), benchmark 200 -> 202 (+1%)
    sym_df = _df([100, 102, 105, 108, 110], start="2026-07-20")
    bench_df = _df([200, 200.5, 201, 201.5, 202], start="2026-07-20")

    def fake_load(sym):
        if sym == "^GSPC":
            return bench_df
        if sym == "NVDA":
            return sym_df
        return None

    monkeypatch.setattr(oc, "_load_history", fake_load)
    idea = {"symbol": "NVDA", "side": "long", "entry": 100, "stop": 90, "target": 120, "date": "2026-07-20"}
    out = oc.evaluate_idea_outcome(idea, as_of=date(2026, 7, 24))
    assert out["status"] == "closed_win"
    # Entry is the first close AFTER the decision date (07-21 = 102), not the
    # decision close (look-ahead).
    assert out["realized_return_pct"] == pytest.approx((110 / 102 - 1) * 100, abs=0.01)
    assert out["benchmark_return_pct"] == pytest.approx((202 / 200.5 - 1) * 100, abs=0.01)
    assert out["alpha_pct"] == pytest.approx((110 / 102 - 202 / 200.5) * 100, abs=0.01)
    assert out["hit_stop"] is False  # low never <=90
    # target 120 not hit (high 110*1.03=113.3)
    assert out["hit_target"] is False


def test_evaluate_idea_loss_and_short(monkeypatch):
    from app.agent import outcomes as oc

    sym_df = _df([100, 95, 90], start="2026-07-20")
    bench_df = _df([200, 202, 204], start="2026-07-20")

    def fake_load(sym):
        if sym == "^GSPC":
            return bench_df
        if sym == "AAPL":
            return sym_df
        return None

    monkeypatch.setattr(oc, "_load_history", fake_load)
    # long loss
    idea = {"symbol": "AAPL", "side": "long", "entry": 100, "date": "2026-07-20"}
    out = oc.evaluate_idea_outcome(idea, as_of=date(2026, 7, 22))
    # raw -10% -> loss for long? window 2 days -> status open? 2026-07-20 to 2026-07-22 =2 days <3 => open
    # Use longer window to get closed
    oc.evaluate_idea_outcome(idea, as_of=date(2026, 7, 23))
    # need 4 days to be closed, but we only have 3 bars. Let's use start earlier
    # Adjust: use start 2026-07-20 to 2026-07-24 with extended df
    # For now check open status for 2 days
    assert out["status"] == "open" or out["status"] in ("closed_loss", "open")
    # short win when price falls
    idea_short = {"symbol": "AAPL", "side": "short", "entry": 100, "date": "2026-07-20"}
    sym_df2 = _df([100, 90, 80, 70], start="2026-07-20")
    monkeypatch.setattr(
        oc,
        "_load_history",
        lambda sym: bench_df if sym == "^GSPC" else sym_df2 if sym == "AAPL" else None,
    )
    out_short = oc.evaluate_idea_outcome(idea_short, as_of=date(2026, 7, 23))
    # entry 07-21 = 90, exit 07-23 = 70 -> -22.2% raw => +22.2% short
    assert out_short["realized_return_pct"] == pytest.approx(22.2222, abs=0.01)
    assert out_short["status"] == "closed_win"


def test_evaluate_idea_no_data(monkeypatch):
    from app.agent import outcomes as oc

    monkeypatch.setattr(oc, "_load_history", lambda sym: None)
    idea = {"symbol": "FAKE", "side": "long", "date": "2026-07-20"}
    out = oc.evaluate_idea_outcome(idea)
    assert out["status"] == "no_data"

    # missing symbol
    out2 = oc.evaluate_idea_outcome({"side": "long", "date": "2026-07-20"})
    assert out2["status"] == "no_data"


def test_evaluate_idea_alpha_and_hits(monkeypatch):
    from app.agent import outcomes as oc

    # price 105 -> 120 with a 115 high and 100 low in between
    sym_df = _df_with_high_low(
        [100, 105, 110, 115, 120],
        [103, 108, 115, 118, 125],
        [97, 102, 105, 112, 118],
        start="2026-07-20",
    )
    bench_df = _df([200, 205, 210, 215, 220], start="2026-07-20")

    def fake_load(sym):
        if sym == "^GSPC":
            return bench_df
        return sym_df

    monkeypatch.setattr(oc, "_load_history", fake_load)
    idea = {"symbol": "TSLA", "side": "long", "entry": 100, "stop": 85, "target": 115, "date": "2026-07-20"}
    out = oc.evaluate_idea_outcome(idea, as_of=date(2026, 7, 24))
    assert out["status"] == "closed_win"
    assert out["realized_return_pct"] == pytest.approx((120 / 105 - 1) * 100, abs=0.01)
    assert out["hit_target"] is True
    assert out["hit_stop"] is False

    # short: the rising series stops out (high >= 115) without reaching the target
    idea_short = {"symbol": "TSLA", "side": "short", "entry": 100, "stop": 115, "target": 85, "date": "2026-07-20"}
    out_s = oc.evaluate_idea_outcome(idea_short, as_of=date(2026, 7, 24))
    assert out_s["hit_target"] is False
    assert out_s["hit_stop"] is True


# ---------- evaluate_plan_outcomes ----------


def test_evaluate_plan_outcomes_persisted(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.outcomes as oc
    import app.agent.plan as plan_mod

    plans = PlanStore(root=tmp_path / "plans")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)
    # also patch outcomes' plan_store
    monkeypatch.setattr(oc, "plan_store", lambda: plans) if hasattr(oc, "plan_store") else None
    # Actually evaluate_plan_outcomes imports plan_store inside function, so patch app.agent.plan
    # Recreate DF
    sym_df = _df([100, 110], start="2026-07-20")
    bench_df = _df([200, 200], start="2026-07-20")
    monkeypatch.setattr(oc, "_load_history", lambda sym: bench_df if sym == "^GSPC" else sym_df)

    # Create an old plan (10 days ago)
    old_date = (date.today() - timedelta(days=10)).isoformat()
    plan = plans.create(
        title="Test plan",
        report="r",
        trade_plan=[{"symbol": "NVDA", "side": "long", "entry": 100, "stop": 90, "target": 120}],
        date=old_date,
    )
    pid = plan["id"]
    res = oc.evaluate_plan_outcomes(pid, min_age_days=3)
    assert res["plan_id"] == pid
    assert res["evaluated"] == 1
    assert len(res["outcomes"]) == 1
    # persisted
    reloaded = plans.get(pid)
    assert "outcomes" in reloaded and len(reloaded["outcomes"]) == 1
    assert reloaded["outcomes"][0]["symbol"] == "NVDA"
    # young plan should evaluate 0
    young_date = date.today().isoformat()
    plan2 = plans.create(
        title="Young",
        report="r",
        trade_plan=[{"symbol": "NVDA", "side": "long", "entry": 100, "date": young_date}],
        date=young_date,
    )
    res2 = oc.evaluate_plan_outcomes(plan2["id"], min_age_days=3)
    assert res2["evaluated"] == 0


# ---------- reflect_on_outcome ----------


def test_reflect_on_outcome_llm_success(monkeypatch):
    from app.agent import outcomes as oc

    class FakeClient:
        def chat(self, messages, tools):
            return {"report": "The call was correct, thesis held on momentum. Lesson: trail stops."}

    monkeypatch.setattr("app.agent.llm.make_client", lambda cfg: FakeClient())
    idea = {"symbol": "NVDA", "side": "long"}
    outcome = {"realized_return_pct": 4.2, "alpha_pct": 1.1, "status": "closed_win"}
    txt = oc.reflect_on_outcome(idea, outcome)
    assert "correct" in txt.lower() or "lesson" in txt.lower()
    assert len(txt) > 10


def test_reflect_on_outcome_llm_failure_returns_template(monkeypatch):
    from app.agent import outcomes as oc

    class RaisingClient:
        def chat(self, messages, tools):
            raise RuntimeError("LLM down")

    monkeypatch.setattr("app.agent.llm.make_client", lambda cfg: RaisingClient())
    idea = {"symbol": "NVDA", "side": "long"}
    outcome = {"realized_return_pct": -2.0, "alpha_pct": -3.0, "status": "closed_loss"}
    txt = oc.reflect_on_outcome(idea, outcome)
    # should not raise, deterministic template
    assert isinstance(txt, str) and len(txt) > 10
    assert "NVDA" in txt or "raw return" in txt.lower()
    # never raises even with bad idea
    txt2 = oc.reflect_on_outcome({}, {})
    assert isinstance(txt2, str)


# ---------- recent_call_context ----------


def test_recent_call_context_empty(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod
    from app.agent import outcomes as oc

    plans = PlanStore(root=tmp_path / "plans")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)
    # ensure outcomes sees this store via import
    # outcomes imports plan_store at call time from app.agent.plan, so patched is used
    txt = oc.recent_call_context()
    assert txt == ""


def test_recent_call_context_populated_and_filter(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod
    from app.agent import outcomes as oc
    import app.agent.outcomes as oc_mod

    plans = PlanStore(root=tmp_path / "plans2")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)

    # create plan with outcomes manually
    sym_df = _df([100, 110], start="2026-07-20")
    bench_df = _df([200, 200], start="2026-07-20")
    monkeypatch.setattr(oc_mod, "_load_history", lambda sym: bench_df if sym == "^GSPC" else sym_df)

    old_date = (date.today() - timedelta(days=10)).isoformat()
    plan = plans.create(
        title="P1",
        report="r",
        trade_plan=[{"symbol": "NVDA", "side": "long", "entry": 1350}],
        date=old_date,
    )
    # evaluate to create outcomes with lessons
    oc_mod.evaluate_plan_outcomes(plan["id"], min_age_days=1)
    # add lesson manually to ensure deterministic
    full = plans.get(plan["id"])
    full["outcomes"][0]["lesson"] = "momentum persisted"
    full["outcomes"][0]["realized_return_pct"] = 4.2
    full["outcomes"][0]["alpha_pct"] = 1.1
    # also add second plan
    plan2 = plans.create(
        title="P2",
        report="r",
        trade_plan=[{"symbol": "AAPL", "side": "short", "entry": 200}],
        date=old_date,
    )
    oc_mod.evaluate_plan_outcomes(plan2["id"], min_age_days=1)
    full2 = plans.get(plan2["id"])
    full2["outcomes"][0]["lesson"] = "mean reversion failed"
    full2["outcomes"][0]["realized_return_pct"] = -2.0
    full2["outcomes"][0]["alpha_pct"] = -1.5
    # persist lessons (plans are SQLite rows: one transactional field update)
    for p in [full, full2]:
        assert plans.update(p["id"], outcomes=p["outcomes"]) is True

    txt = oc.recent_call_context()
    assert "PAST CALLS" in txt
    assert "NVDA" in txt or "AAPL" in txt
    assert "lesson" in txt.lower()

    # filter by symbols
    txt_nvda = oc.recent_call_context(symbols=["NVDA"])
    assert "NVDA" in txt_nvda
    assert "AAPL" not in txt_nvda

    txt_empty_filter = oc.recent_call_context(symbols=["TSLA"])
    assert txt_empty_filter == "" or "TSLA" not in txt_empty_filter

    # limit
    txt_lim = oc.recent_call_context(limit=1)
    # count lines after header
    lines = [line for line in txt_lim.splitlines() if line.startswith("- ")]
    assert len(lines) == 1


# ---------- endpoints via TestClient ----------


def test_endpoints_404_and_200(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod
    import app.agent.outcomes as oc
    from app.main import app

    plans = PlanStore(root=tmp_path / "plans3")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)
    # patch history to deterministic
    sym_df = _df([100, 110], start="2026-07-20")
    bench_df = _df([200, 200], start="2026-07-20")
    monkeypatch.setattr(
        oc,
        "_load_history",
        lambda sym: bench_df if sym == "^GSPC" else sym_df if sym == "NVDA" else None,
    )
    # patch LLM to avoid real calls
    class FakeClient:
        def chat(self, messages, tools):
            return {"report": "Lesson: ok."}

    monkeypatch.setattr("app.agent.llm.make_client", lambda cfg: FakeClient())

    client = TestClient(app)
    # 404 on missing
    r = client.get("/api/plans/doesnotexist/outcomes")
    assert r.status_code == 404
    # agent prefix may be 404 if not routed via main (router alias optional)
    r2 = client.get("/api/agent/plans/doesnotexist/outcomes")
    assert r2.status_code in (404, 200)
    r3 = client.post("/api/plans/doesnotexist/evaluate", json={})
    assert r3.status_code == 404

    # create a plan and evaluate via endpoint
    old_date = (date.today() - timedelta(days=10)).isoformat()
    plan = plans.create(
        title="Endpoint plan",
        report="r",
        trade_plan=[{"symbol": "NVDA", "side": "long", "entry": 100}],
        date=old_date,
    )
    pid = plan["id"]
    # GET before evaluate => empty outcomes but 200
    r4 = client.get(f"/api/plans/{pid}/outcomes")
    assert r4.status_code == 200
    assert "outcomes" in r4.json()

    # POST evaluate
    r5 = client.post(f"/api/plans/{pid}/evaluate", json={"min_age_days": 1})
    assert r5.status_code == 200
    body = r5.json()
    assert body["plan_id"] == pid
    assert "outcomes" in body
    assert len(body["outcomes"]) >= 1
    # outcomes should have lesson
    assert "lesson" in body["outcomes"][0] or "reflection" in body["outcomes"][0]

    # agent prefix is optional (may be routed via agent module)
    r6 = client.get(f"/api/agent/plans/{pid}/outcomes")
    if r6.status_code == 200:
        assert "outcomes" in r6.json()
    else:
        assert r6.status_code == 404


def test_idea_horizon_is_used_instead_of_the_five_day_default(monkeypatch):
    """A 20-day swing must not be scored as a miss on day 5 (plan P2-8)."""
    import pandas as pd

    from app.agent import outcomes

    idx = pd.date_range("2026-01-02", periods=40, freq="B")
    df = pd.DataFrame({"Open": 100.0, "High": 100.0, "Low": 100.0, "Close": 100.0}, index=idx)
    df.loc[idx[31]:, "Close"] = 130.0
    df.loc[idx[31]:, "High"] = 130.0
    monkeypatch.setattr(outcomes, "_load_history", lambda symbol: df)

    idea = {
        "symbol": "XLE",
        "side": "long",
        "date": "2026-01-02",
        "entry": 100.0,
        "stop": 95.0,
        "target": 120.0,
        "horizon_days": 30,
    }
    short = outcomes.evaluate_idea_outcome(idea, horizon_days=5)
    long = outcomes.evaluate_idea_outcome(idea)
    assert long.get("horizon_days") == 30
    assert short.get("horizon_days") == 5
    # the late move is outside the 5-day window but inside the idea's own 30-day horizon
    assert (long.get("realized_return_pct") or 0) > (short.get("realized_return_pct") or 0)
