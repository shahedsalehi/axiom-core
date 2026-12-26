"""Tests for calibrated confidence — calibration_stats / calibration_block."""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest


def _make_plan_with_outcomes(plans, date_str, outcomes):
    """Create a plan and replace its outcomes field (a SQLite row, not a file)."""
    plan = plans.create(title="Calib plan", report="r", trade_plan=[], date=date_str)
    pid = plan["id"]
    # Plans are rows now: the old "hand-edit the JSON file" injection is the
    # store's own transactional field update.
    assert plans.update(pid, outcomes=outcomes) is True
    return pid


# ---------- empty store ----------
def test_calibration_empty_store(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod

    plans = PlanStore(root=tmp_path / "plans_empty")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)

    from app.agent.outcomes import calibration_block, calibration_stats

    stats = calibration_stats()
    assert stats["n"] == 0
    assert stats["hits"] == 0
    assert stats["misses"] == 0
    assert stats["hit_rate"] is None
    assert stats["avg_return_pct"] is None
    assert stats["by_side"] == {}
    assert stats["window_days"] == 120

    block = calibration_block()
    assert block == ""
    assert calibration_block(["NVDA"]) == ""
    assert calibration_block([], days=30) == ""

    # custom window still empty
    stats2 = calibration_stats(days=30)
    assert stats2["window_days"] == 30
    assert stats2["n"] == 0


# ---------- hit-rate math incl. by_side split ----------
def test_calibration_hit_rate_and_by_side(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod

    plans = PlanStore(root=tmp_path / "plans_hit")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)

    from app.agent.outcomes import calibration_stats

    today = date.today().isoformat()
    # 4 outcomes: 2 long (1 hit 1 miss), 2 short (1 hit 1 miss)
    outcomes = [
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 2.0, "start_date": today},
        {"symbol": "NVDA", "side": "long", "realized_return_pct": -1.0, "start_date": today},
        {"symbol": "AAPL", "side": "short", "realized_return_pct": 1.5, "start_date": today},
        {"symbol": "AAPL", "side": "short", "realized_return_pct": -0.5, "start_date": today},
    ]
    _make_plan_with_outcomes(plans, today, outcomes)

    stats = calibration_stats(days=120)
    assert stats["n"] == 4
    assert stats["hits"] == 2
    assert stats["misses"] == 2
    assert stats["hit_rate"] == pytest.approx(0.5)
    # avg = (2 -1 +1.5 -0.5)/4 = 0.5
    assert stats["avg_return_pct"] == pytest.approx(0.5)

    # by_side split
    assert "long" in stats["by_side"]
    assert "short" in stats["by_side"]
    long = stats["by_side"]["long"]
    short = stats["by_side"]["short"]
    assert long["n"] == 2
    assert long["hits"] == 1
    assert long["misses"] == 1
    assert long["hit_rate"] == pytest.approx(0.5)
    assert long["avg_return_pct"] == pytest.approx(0.5)  # (2-1)/2
    assert short["n"] == 2
    assert short["hits"] == 1
    assert short["avg_return_pct"] == pytest.approx(0.5)  # (1.5-0.5)/2

    # only one side case — its own parent directory, which is its own database
    # (an explicit root maps to ``<root>.parent / "axiom.db"``, so two stores in
    # the same tmp_path now share one ``plans`` table)
    plans2 = PlanStore(root=tmp_path / "one_side" / "plans")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans2)
    _make_plan_with_outcomes(plans2, today, [
        {"symbol": "TSLA", "side": "long", "realized_return_pct": 3.0, "start_date": today},
        {"symbol": "TSLA", "side": "long", "realized_return_pct": 1.0, "start_date": today},
    ])
    # need reimport to use new store — function reads store each call
    from app.agent.outcomes import calibration_stats as cs2
    s2 = cs2(days=120)
    assert s2["n"] == 2
    assert "long" in s2["by_side"]
    assert "short" not in s2["by_side"]


# ---------- symbol filter (case-insensitive) ----------
def test_calibration_symbol_filter(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod

    plans = PlanStore(root=tmp_path / "plans_sym")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)

    from app.agent.outcomes import calibration_stats

    today = date.today().isoformat()
    outcomes = [
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 5.0, "start_date": today},
        {"symbol": "NVDA", "side": "long", "realized_return_pct": -2.0, "start_date": today},
        {"symbol": "AAPL", "side": "long", "realized_return_pct": 10.0, "start_date": today},
    ]
    _make_plan_with_outcomes(plans, today, outcomes)

    all_stats = calibration_stats(days=120)
    assert all_stats["n"] == 3

    nvda = calibration_stats(symbol="NVDA", days=120)
    assert nvda["n"] == 2
    assert nvda["hits"] == 1
    assert nvda["avg_return_pct"] == pytest.approx(1.5)

    # case-insensitive
    nvda_low = calibration_stats(symbol="nvda", days=120)
    assert nvda_low["n"] == 2
    nvda_mixed = calibration_stats(symbol="NvDa", days=120)
    assert nvda_mixed["n"] == 2

    aapl = calibration_stats(symbol="AAPL", days=120)
    assert aapl["n"] == 1
    assert aapl["hits"] == 1

    missing = calibration_stats(symbol="TSLA", days=120)
    assert missing["n"] == 0
    assert missing["hit_rate"] is None


# ---------- day-window filtering ----------
def test_calibration_window_filtering(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod

    plans = PlanStore(root=tmp_path / "plans_window")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)

    from app.agent.outcomes import calibration_stats

    today = date.today()
    recent_date = today.isoformat()
    old_date = (today - timedelta(days=200)).isoformat()
    # recent plan with 2 hits
    _make_plan_with_outcomes(plans, recent_date, [
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 1.0, "start_date": recent_date},
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 2.0, "start_date": recent_date},
    ])
    # old plan with 2 hits — should be excluded for 120-day window
    _make_plan_with_outcomes(plans, old_date, [
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 10.0, "start_date": old_date},
        {"symbol": "AAPL", "side": "long", "realized_return_pct": 10.0, "start_date": old_date},
    ])

    # default 120 days excludes old
    stats_120 = calibration_stats(days=120)
    assert stats_120["n"] == 2
    # large window includes both
    stats_300 = calibration_stats(days=300)
    assert stats_300["n"] == 4
    # small window 10 days still includes recent (today within 10)
    stats_10 = calibration_stats(days=10)
    assert stats_10["n"] == 2
    # window 0? edge — should not crash
    stats_0 = calibration_stats(days=0)
    # days=0 => cutoff today, recent is today so included (parsed == cutoff not <)
    assert isinstance(stats_0["n"], int)


# ---------- calibration_block threshold & formatting ----------
def test_calibration_block_threshold_and_format(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod

    plans = PlanStore(root=tmp_path / "plans_block")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)

    from app.agent.outcomes import calibration_block

    today = date.today().isoformat()
    # NVDA: 2 evaluated (<3), AAPL: 4 evaluated (>=3)
    _make_plan_with_outcomes(plans, today, [
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 1.0, "start_date": today},
        {"symbol": "NVDA", "side": "long", "realized_return_pct": -1.0, "start_date": today},
    ])
    # second plan to add more AAPL
    p2 = plans.create(title="P2", report="r", trade_plan=[], date=today)
    plans.update(p2["id"], outcomes=[
        {"symbol": "AAPL", "side": "long", "realized_return_pct": 2.0, "start_date": today},
        {"symbol": "AAPL", "side": "short", "realized_return_pct": 3.0, "start_date": today},
        {"symbol": "AAPL", "side": "long", "realized_return_pct": -1.0, "start_date": today},
        {"symbol": "AAPL", "side": "long", "realized_return_pct": 1.0, "start_date": today},
    ])

    # overall block without per-symbol should contain header + all ideas
    block_all = calibration_block(days=120)
    assert "Calibration" in block_all
    assert "All ideas" in block_all
    # should contain by_side lines
    assert "Long ideas" in block_all or "Short ideas" in block_all

    # per-symbol block
    block = calibration_block(["NVDA", "AAPL", "TSLA"], days=120)
    assert "Calibration" in block
    # NVDA has 2 -> too few
    assert "NVDA" in block
    assert "too few to calibrate" in block.lower()
    # AAPL has 4 -> should show hit rate, not too few
    # find AAPL line
    assert "AAPL" in block
    # AAPL hit rate 3 hits /1 miss =75%
    # block should contain hit rate substring
    assert "hit rate" in block.lower()
    # TSLA has 0 -> omitted
    # Ensure TSLA not in block (zero data omitted)
    # It might appear if we incorrectly include, but spec says omit zero
    assert "TSLA" not in block

    # symbols with exactly 3 should calibrate (not too few)
    plans3 = PlanStore(root=tmp_path / "plans_block3")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans3)
    _make_plan_with_outcomes(plans3, today, [
        {"symbol": "MSFT", "side": "long", "realized_return_pct": 1.0, "start_date": today},
        {"symbol": "MSFT", "side": "long", "realized_return_pct": 1.0, "start_date": today},
        {"symbol": "MSFT", "side": "long", "realized_return_pct": -1.0, "start_date": today},
    ])
    block3 = calibration_block(["MSFT"], days=120)
    assert "MSFT" in block3
    assert "too few" not in block3.lower()
    assert "hit rate" in block3.lower()

    # empty symbols list -> no per-symbol lines
    block_empty_sym = calibration_block([], days=120)
    # should still have All ideas but no symbol-specific
    assert "MSFT" not in block_empty_sym

    # verify symbol filter case-insensitivity in block (pass lower)
    block_lower = calibration_block(["msft"], days=120)
    assert "MSFT" in block_lower or "msft" in block_lower.lower()


def test_calibration_block_empty_returns_blank(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod

    plans = PlanStore(root=tmp_path / "plans_empty2")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)
    from app.agent.outcomes import calibration_block
    assert calibration_block(days=120) == ""
    assert calibration_block(["NVDA"], days=120) == ""


# ---------- never-raises on corrupt plan docs ----------
def test_calibration_never_raises_corrupt(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod

    plans = PlanStore(root=tmp_path / "plans_corrupt")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)

    from app.agent.outcomes import calibration_block, calibration_stats

    today = date.today().isoformat()
    # create a valid plan
    _make_plan_with_outcomes(plans, today, [
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 1.0, "start_date": today},
    ])
    # corrupt outcomes in that plan (still a valid row: the store's own update)
    pid = plans.list(limit=1)[0]["id"]
    # inject garbage entries into outcomes
    plans.update(pid, outcomes=[
        None,
        "bad string",
        123,
        {"symbol": "NVDA", "realized_return_pct": None},  # null should be skipped
        {"symbol": "NVDA", "realized_return_pct": "not_a_number"},
        {"symbol": "NVDA", "realized_return_pct": float("nan")},
        {"symbol": "NVDA", "realized_return_pct": float("inf")},
        {"not_a_dict": True},
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 2.0, "start_date": "not-a-date"},
    ])
    # Also a row whose ``doc`` blob is not JSON at all, and one whose outcomes
    # field is structurally wrong — the SQLite form of the old "invalid.json" /
    # "corrupt2.json" files dropped next to the good ones.
    from app.core import db as _db

    with _db.connect(plans.db_path) as conn:
        conn.execute(
            "INSERT INTO plans (id, seq, updated_at, ts, date, doc) "
            "VALUES (:id, :seq, :updated_at, :ts, :date, :doc)",
            {"id": "invalid", "seq": 900, "updated_at": 1.0, "ts": 1.0,
             "date": "bad-date", "doc": "not json"},
        )
        conn.execute(
            "INSERT INTO plans (id, seq, updated_at, ts, date, doc) "
            "VALUES (:id, :seq, :updated_at, :ts, :date, :doc)",
            {"id": "corrupt2", "seq": 901, "updated_at": 1.0, "ts": 1.0, "date": "bad-date",
             "doc": json.dumps({"outcomes": "not_a_list"})},
        )

    # should not raise
    stats = calibration_stats(days=120)
    assert isinstance(stats, dict)
    assert "n" in stats
    # block should not raise
    block = calibration_block(["NVDA"], days=120)
    assert isinstance(block, str)
    # also test with garbage symbols
    block2 = calibration_block([""], days=120)
    assert isinstance(block2, str)
    # test with None
    block3 = calibration_block(None, days=120)
    assert isinstance(block3, str)
    # symbol filter with None
    stats_none = calibration_stats(symbol=None, days=120)
    assert isinstance(stats_none, dict)

    # also test store failure simulation via monkeypatch
    monkeypatch.setattr(plans, "list", lambda limit=100: (_ for _ in ()).throw(RuntimeError("store down")))
    # need to patch plan_store to return this broken store
    # already patched
    stats_fail = calibration_stats(days=120)
    assert stats_fail["n"] == 0
    block_fail = calibration_block(days=120)
    assert block_fail == ""

    # restore list for other tests
    monkeypatch.setattr(plans, "list", lambda limit=100: [])


def test_calibration_morning_extra_context_injection(tmp_path, monkeypatch):
    """morning_extra_context should include calibration block when data exists."""
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod

    plans = PlanStore(root=tmp_path / "plans_morning")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)

    today = date.today().isoformat()
    _make_plan_with_outcomes(plans, today, [
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 1.0, "start_date": today},
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 1.0, "start_date": today},
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 1.0, "start_date": today},
    ])

    from app.agent.morning import morning_extra_context

    # with symbols that have calibration, block should appear
    ctx = morning_extra_context(symbols=["NVDA"])
    assert "Calibration" in ctx
    # without symbols, still shows overall calibration if data exists
    ctx2 = morning_extra_context(symbols=[])
    assert "Calibration" in ctx2
    # empty store -> no calibration (its own database, so it really is empty)
    plans2 = PlanStore(root=tmp_path / "morning_empty" / "plans")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans2)
    ctx_empty = morning_extra_context(symbols=["NVDA"])
    # calibration part should be absent, but function should not crash
    assert isinstance(ctx_empty, str)
