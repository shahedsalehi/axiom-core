"""The evaluation grid: scoring, resuming, and the store.

The numbers here are the point. A grid that reports alpha without entering at the first
close *after* the decision date, or that treats a still-open hold window as a failure, would
quietly flatter or punish every prompt change.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.agent import eval as ev


def _frame(n: int = 80, slope: float = 1.0, start: str = "2024-01-01") -> pd.DataFrame:
    index = pd.date_range(start, periods=n, freq="B")
    close = 100 + np.arange(n) * slope
    return pd.DataFrame(
        {"Open": close, "High": close + 1, "Low": close - 1, "Close": close, "Volume": 1e6},
        index=index,
    )


@pytest.fixture
def fake_bars(monkeypatch):
    """SPY rises ~1%/bar; the benchmark is flat. A long call must beat it."""
    frames = {"SPY": _frame(slope=1.5), "FLAT": _frame(slope=0.0), "DOWN": _frame(slope=-1.5)}

    def _load(symbol, start, end, auto_fetch=True, refresh=False):
        return frames[symbol]

    monkeypatch.setattr("app.agent.tools._base._load", _load)
    return frames


# ------------------------------------------------------------------- the grid


def test_cells_are_business_days_only():
    cells = ev.build_cells(["SPY"], "2024-03-01", "2024-03-08", every_days=1)
    dates = [d for _, d in cells]
    assert "2024-03-02" not in dates  # Saturday
    assert "2024-03-03" not in dates  # Sunday
    assert dates == ["2024-03-01", "2024-03-04", "2024-03-05", "2024-03-06", "2024-03-07", "2024-03-08"]


def test_cells_respect_the_step():
    cells = ev.build_cells(["SPY", "QQQ"], "2024-03-01", "2024-03-15", every_days=7)
    assert len(cells) == 6  # 3 dates x 2 symbols
    assert {s for s, _ in cells} == {"SPY", "QQQ"}


def test_weekend_sample_rolls_to_monday_without_duplicates_or_range_overflow():
    cells = ev.build_cells(["GE"], "2026-11-01", "2026-12-02", every_days=7)
    assert [day for _, day in cells] == ["2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23", "2026-11-30"]
    assert ev.build_cells(["GE"], "2026-11-01", "2026-11-03", every_days=1) == [
        ("GE", "2026-11-02"), ("GE", "2026-11-03"),
    ]
    assert ev.build_cells(["GE"], "2026-11-01", "2026-11-01") == []


def test_an_empty_grid_is_rejected_before_queueing(tmp_path):
    from app.agent.tools.ops import t_run_eval

    config = ev.EvalConfig(symbols=["GE"], start="2026-11-01", end="2026-11-01")
    store = ev.EvalStore(tmp_path / "eval.db")
    with pytest.raises(ValueError, match="grid is empty"):
        ev.start_eval(config, store=store)
    assert store.runs() == []
    assert t_run_eval({"symbol": "GE", "start": config.start, "end": config.end})["ok"] is False
    original = ev.EvalConfig(symbols=["GE"], start="2026-11-01", end="2026-12-02")
    empty_id = store.create_run(original, [])
    with pytest.raises(ValueError, match="saved grid is empty"):
        ev.run_eval(original, store=store, run_id=empty_id)


def test_an_inverted_range_is_refused():
    with pytest.raises(ValueError):
        ev.build_cells(["SPY"], "2024-03-10", "2024-03-01")


# ------------------------------------------------------------------ scoring


def test_a_long_call_on_a_rising_name_beats_a_flat_benchmark(fake_bars):
    out = ev.score_cell("SPY", "2024-02-01", side=1, horizon_days=5, benchmark="FLAT")
    assert out["status"] == "ok"
    assert out["forward_pct"] > 0
    assert out["benchmark_pct"] == pytest.approx(0.0)
    assert out["alpha_pct"] > 0
    assert out["hit"] is True


def test_a_long_call_on_a_falling_name_is_a_miss(fake_bars):
    out = ev.score_cell("SPY", "2024-02-01", side=1, horizon_days=5, benchmark="FLAT")
    assert out["hit"] is True
    missed = ev.score_cell("DOWN", "2024-02-01", side=1, horizon_days=5, benchmark="FLAT")
    assert missed["hit"] is False
    assert missed["alpha_pct"] < 0


def test_a_short_call_scores_inverted(fake_bars):
    out = ev.score_cell("DOWN", "2024-02-01", side=-1, horizon_days=5, benchmark="FLAT")
    assert out["alpha_pct"] > 0
    assert out["hit"] is True


def test_a_symbol_is_never_its_own_benchmark(fake_bars):
    """SPY vs SPY would make every directional call score zero and every mixed one negative."""
    out = ev.score_cell("SPY", "2024-02-01", side=1, horizon_days=5, benchmark="SPY")
    assert out["benchmark"] == "CASH"
    assert out["benchmark_pct"] == 0.0
    assert out["alpha_pct"] > 0
    mixed = ev.score_cell("SPY", "2024-02-01", side=0, horizon_days=5, benchmark="SPY")
    assert mixed["alpha_pct"] == pytest.approx(0.0)


def test_a_mixed_call_has_no_hit_and_zero_alpha(fake_bars):
    out = ev.score_cell("SPY", "2024-02-01", side=0, horizon_days=5, benchmark="FLAT")
    assert out["hit"] is None
    assert out["alpha_pct"] == pytest.approx(0.0)


def test_the_entry_is_the_first_bar_after_the_decision(fake_bars):
    """A run reads that day's news, published after the close."""
    out = ev.score_cell("SPY", "2024-02-01", side=1, horizon_days=5, benchmark="FLAT")
    assert out["entry_date"] > "2024-02-01"
    assert out["exit_date"] > out["entry_date"]


def test_benchmark_uses_identical_entry_and_exit_sessions(fake_bars):
    before = ev.score_cell("SPY", "2024-02-01", side=1, horizon_days=5, benchmark="DOWN")
    assert before["benchmark_pct"] is not None
    middle = pd.Timestamp(before["entry_date"]) + pd.offsets.BDay(2)
    fake_bars["DOWN"] = fake_bars["DOWN"].drop(middle)
    after = ev.score_cell("SPY", "2024-02-01", side=1, horizon_days=5, benchmark="DOWN")
    assert after["benchmark_pct"] == before["benchmark_pct"]
    fake_bars["DOWN"] = fake_bars["DOWN"].drop(pd.Timestamp(before["exit_date"]))
    missing = ev.score_cell("SPY", "2024-02-01", side=1, horizon_days=5, benchmark="DOWN")
    assert missing["status"] == "ok" and missing["forward_pct"] == before["forward_pct"]
    assert missing["alpha_pct"] is None and missing["hit"] is None


def test_a_hold_window_that_has_not_traded_is_pending_not_failed(fake_bars):
    out = ev.score_cell("SPY", "2024-04-18", side=1, horizon_days=5, benchmark="FLAT")
    assert out["status"] == "pending_future"


# -------------------------------------------------------------------- store


def test_a_run_round_trips(tmp_path):
    store = ev.EvalStore(db_path=tmp_path / "eval.db")
    config = ev.EvalConfig(symbols=["SPY"], start="2024-03-01", end="2024-03-08", every_days=1)
    cells = ev.build_cells(config.symbols, config.start, config.end, config.every_days)
    run_id = store.create_run(config, cells)
    assert store.run(run_id)["config"]["symbols"] == ["SPY"]
    assert len(store.pending_cells(run_id)) == len(cells)
    store.save_cell(run_id, 0, status="scored", stance="bullish", side=1, alpha_pct=1.2)
    assert store.cells(run_id)[0]["alpha_pct"] == 1.2
    assert len(store.pending_cells(run_id)) == len(cells) - 1


def test_unknown_run_is_a_clean_none(tmp_path):
    assert ev.EvalStore(db_path=tmp_path / "eval.db").run("ev-nope") is None


# -------------------------------------------------------------------- runner


def test_run_eval_scores_every_cell_and_summarises(tmp_path, fake_bars):
    store = ev.EvalStore(db_path=tmp_path / "eval.db")
    config = ev.EvalConfig(symbols=["SPY"], start="2024-02-01", end="2024-02-05", every_days=1,
                           horizon_days=5, benchmark="FLAT")

    def decide(evidence, client):
        assert "SPY" in evidence
        return {"stance": "bullish", "side": 1, "confidence": 0.4}

    run = ev.run_eval(config, decide=decide, store=store)
    assert run["status"] == "done"
    summary = run["summary"]
    assert summary["cells"] == 3  # 1 Feb 2024 is a Thursday: the weekend is not a decision day
    assert summary["scored"] == 3
    assert summary["hit_rate_pct"] == 100.0
    assert summary["by_stance"]["bullish"]["n"] == 3


def test_run_eval_resumes_without_redeciding(tmp_path, fake_bars):
    store = ev.EvalStore(db_path=tmp_path / "eval.db")
    config = ev.EvalConfig(symbols=["SPY"], start="2024-02-01", end="2024-02-02", every_days=1,
                           horizon_days=5, benchmark="FLAT")
    calls = {"n": 0}

    def decide(evidence, client):
        calls["n"] += 1
        return {"stance": "bullish", "side": 1, "confidence": 0.4}

    first = ev.run_eval(config, decide=decide, store=store)
    assert calls["n"] == 2
    second = ev.run_eval(config, decide=decide, store=store, run_id=first["run_id"])
    assert calls["n"] == 2, "a resumed run must not re-decide scored cells"
    assert second["summary"]["scored"] == 2


def test_grid_uses_the_published_prompts_from_creation_for_every_cell(tmp_path, fake_bars, monkeypatch):
    from hashlib import sha256
    from types import SimpleNamespace

    from app.agent import debate, prompts

    version = 1

    def render(prompt_id):
        return SimpleNamespace(text=f"{prompt_id} version {version}", prompt_id=prompt_id, version=version)

    monkeypatch.setattr(prompts, "prompt_registry", lambda: SimpleNamespace(render=render))
    seen = []

    def chat(client, system, user, *, role, round_no):
        seen.append(system)
        if role == "debate:manager":
            return '{"summary":"fixture", "stance":"mixed", "continue":false}'
        return '{"arguments":["fixture"]}'

    monkeypatch.setattr(debate, "_chat_text", chat)
    store = ev.EvalStore(tmp_path / "frozen.db")
    config = ev.EvalConfig(symbols=["SPY"], start="2024-02-01", end="2024-02-02", every_days=1, benchmark="FLAT")
    run_id = store.create_run(config, ev.build_cells(config.symbols, config.start, config.end, config.every_days))
    version = 2

    def publish_later_edit(index, total):
        nonlocal version
        version = 3

    run = ev.run_eval(config, client=object(), store=store, run_id=run_id, progress=publish_later_edit)
    assert run["summary"]["scored"] == 2
    assert seen == [f"debate.{role} version 1" for role in ("bull", "bear", "manager")] * 2
    assert run["prompts"]["bull"] == {
        "prompt_id": "debate.bull", "version": 1, "sha256": sha256(seen[0].encode()).hexdigest(),
    }
    assert store.runs()[0]["prompts"] == run["prompts"]


@pytest.mark.parametrize("side, stance", [(1, "bullish"), (0, "mixed")])
def test_pending_outcome_reuses_the_original_decision(tmp_path, fake_bars, monkeypatch, side, stance):
    store = ev.EvalStore(db_path=tmp_path / "eval.db")
    config = ev.EvalConfig(symbols=["SPY"], start="2024-04-18", end="2024-04-18", benchmark="FLAT")
    monkeypatch.setattr(ev, "evidence_pack", lambda *_: ("Original evidence", "original-digest"))
    decision = {"stance": stance, "side": side, "confidence": 0.4}
    first = ev.run_eval(config, decide=lambda evidence, client: decision, store=store)
    assert first["cells"][0]["status"] == "pending_future"

    def forbidden(*_):
        pytest.fail("A settled outcome must use the original evidence and model decision.")

    monkeypatch.setattr(ev, "evidence_pack", forbidden)
    monkeypatch.setattr("app.agent.llm.make_client", forbidden)
    fake_bars["SPY"] = _frame(n=90, slope=1.5)
    fake_bars["FLAT"] = _frame(n=90, slope=0.0)
    second = ev.run_eval(config, store=store, run_id=first["run_id"])
    settled = second["cells"][0]
    assert settled["status"] == "scored"
    assert {key: settled[key] for key in decision} == decision
    assert settled["evidence_sha"] == "original-digest"


def test_a_failing_cell_does_not_kill_the_grid(tmp_path, fake_bars):
    store = ev.EvalStore(db_path=tmp_path / "eval.db")
    config = ev.EvalConfig(symbols=["SPY"], start="2024-02-01", end="2024-02-02", every_days=1,
                           horizon_days=5, benchmark="FLAT")

    def decide(evidence, client):
        return {"stance": "mixed", "side": 0, "error": "model said no"}

    run = ev.run_eval(config, decide=decide, store=store)
    assert run["summary"]["errors"] == 2
    assert run["status"] == "done"


def test_the_cell_cap_is_enforced(tmp_path, fake_bars):
    config = ev.EvalConfig(
        symbols=["SPY"] * 1, start="2024-01-01", end="2025-12-31", every_days=1, horizon_days=5
    )
    with pytest.raises(ValueError, match="cap"):
        ev.run_eval(config, decide=lambda e, c: {"side": 0}, store=ev.EvalStore(db_path=tmp_path / "e.db"))


# ---------------------------------------------------------------------- API


def test_the_endpoint_refuses_an_empty_grid():
    from fastapi.testclient import TestClient

    from app.main import app

    resp = TestClient(app).post("/api/agent/eval", json={"symbols": [], "start": "2024-01-01", "end": "2024-02-01"})
    assert resp.status_code == 400


def test_the_endpoint_refuses_an_oversized_grid():
    from fastapi.testclient import TestClient

    from app.main import app

    resp = TestClient(app).post(
        "/api/agent/eval",
        json={"symbols": ["SPY"], "start": "2024-01-01", "end": "2025-12-31", "every_days": 1},
    )
    assert resp.status_code == 400
    assert "cap" in resp.json()["detail"]


def test_settlement_endpoint_uses_completed_cached_outcomes_only(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.data.local_cache import LocalCache
    from app.main import app

    store = ev.EvalStore(tmp_path / "settle.db")
    cache = LocalCache(tmp_path / "bars", intraday_root=tmp_path / "intraday")
    cache.save("SPY", _frame())
    monkeypatch.setattr(ev, "EvalStore", lambda: store)
    monkeypatch.setattr("app.data.local_cache.LocalCache", lambda: cache)
    monkeypatch.setattr("app.modules.agent.router._dag_scope", lambda request: "alice")
    cutoff = pd.Timestamp("2024-02-05").date()
    monkeypatch.setattr("app.data.market_hours.latest_completed_session_date", lambda: cutoff)
    config = ev.EvalConfig(symbols=["SPY"], start="2024-02-01", end="2024-02-01", benchmark="FLAT")
    cells = ev.build_cells(config.symbols, config.start, config.end)
    run_id = store.create_run(config, cells, owner="alice")
    other = store.create_run(config, cells, owner="bob")
    client = TestClient(app)
    route = f"/api/agent/eval/runs/{run_id}/settle"
    assert client.post(f"/api/agent/eval/runs/{other}/settle").status_code == 404
    assert client.post(route).status_code == 409
    store.save_cell(run_id, 0, status="pending_future", side=0, stance="mixed", confidence=0.4, evidence_sha="frozen")
    store.set_status(run_id, "done", ev.summarise(store.cells(run_id)))

    def forbidden(*args, **kwargs):
        pytest.fail("Settlement cannot contact model or market-data providers.")

    monkeypatch.setattr(ev, "_bars", forbidden)
    monkeypatch.setattr(ev, "evidence_pack", forbidden)
    assert client.post(route).json()["settled"] == 0
    cutoff = pd.Timestamp("2024-02-12").date()
    assert client.post(route).json()["settled"] == 0
    cache.save("FLAT", _frame(slope=0))
    result = client.post(route).json()
    assert result["settled"] == 1 and result["run"]["summary"]["scored"] == 1
    assert result["run"]["cells"][0]["evidence_sha"] == "frozen"
    assert result["run"]["cells"][0]["side"] == 0
    assert client.post(route).json()["settled"] == 0
    comparison = "/api/agent/eval/compare"
    assert client.get(comparison, params={"baseline": run_id, "candidate": other}).status_code == 404
    assert client.get(comparison, params={"baseline": run_id, "candidate": run_id}).status_code == 400
    mirror_id = store.create_run(config, cells, owner="alice")
    store.save_cell(mirror_id, 0, **{key: value for key, value in result["run"]["cells"][0].items()
                                    if key not in {"run_id", "seq"}})
    assert client.get(comparison, params={"baseline": run_id, "candidate": mirror_id}).json()["matched"] == 1


def test_comparison_requires_identical_inputs_and_scoring_windows():
    template = {
        "symbol": "SPY", "decision_date": "2024-02-01", "status": "scored", "alpha_pct": 1.0,
        "evidence_sha": "receipt", "entry_date": "2024-02-02", "exit_date": "2024-02-09",
        "entry_price": 101.0, "exit_price": 104.0, "forward_pct": 2.9, "benchmark": "CASH", "benchmark_pct": 0.0,
    }
    baseline = [template, {**template, "symbol": "WMT"}, {**template, "symbol": "QQQ"},
                {**template, "symbol": "VTI"}, {**template, "symbol": "DIA"},
                {**template, "symbol": "XRT"}, {**template, "symbol": "XRT"}]
    candidate = [{**template, "alpha_pct": 1.5}, {**template, "symbol": "WMT", "status": "pending_future"},
                 {**template, "symbol": "QQQ", "evidence_sha": "other-receipt"},
                 {**template, "symbol": "VTI", "exit_date": "2024-02-12"},
                 {**template, "symbol": "XRT"}]
    comparison = ev.compare_outcomes(baseline, candidate)
    assert comparison["matched"] == 1
    assert comparison["mean_delta_pp"] == 0.5
    assert comparison["baseline_mean_alpha"] == 1.0 and comparison["candidate_mean_alpha"] == 1.5
    assert comparison["exclusions"] == {
        "unpaired": 1, "different_evidence": 1, "different_outcome": 1, "unscored": 1, "duplicate": 1,
    }
