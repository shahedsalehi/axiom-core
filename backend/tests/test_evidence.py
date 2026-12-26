"""P0-5 Evidence-Trail Hardening tests."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.agent.morning import evidence_coverage, extract_evidence_trails, extract_trade_plan, flag_missing_evidence


_REPORT_TWO = """\
# Brief

**Evidence Trail for SPY:**
- News sources: https://cnbc.com/spy
- Sentiment: 0.5 (bullish) from test
- Backtest: sma_cross over 15y, Sharpe=1.2, maxDD=10
- Walk-forward: out-of-sample Sharpe=0.8
- Regimes: 10% bull, -2% bear
- Confidence: HIGH

**Evidence Trail for QQQ:**
- News sources: https://cnbc.com/qqq
- Sentiment: 0.2 (neutral) from test
- Backtest: ema_cross over 10y, Sharpe=0.9, maxDD=12
- Walk-forward: out-of-sample Sharpe=0.6
- Regimes: 5% bull, -1% bear
- Confidence: MED

## TRADE PLAN
```json
{"ideas": [
  {"symbol": "SPY", "side": "long", "entry": 500, "stop": 490, "target": 520, "size": "", "risk_pct": 1.0, "rationale": "", "confidence": "high"},
  {"symbol": "QQQ", "side": "long", "entry": 400, "stop": 390, "target": 420, "size": "", "risk_pct": 1.0, "rationale": "", "confidence": "medium"}
]}
```
"""


def test_extract_trails_plus_coverage_pass():
    plan = extract_trade_plan(_REPORT_TWO)
    trails = extract_evidence_trails(_REPORT_TWO)
    cov = evidence_coverage(plan, trails, _REPORT_TWO)
    assert len(plan) == 2
    assert len(trails) == 2
    assert cov["check"] == "pass"
    assert cov["missing"] == []
    assert cov["coverage_pct"] == pytest.approx(1.0)
    assert sorted(cov["trailed"]) == ["QQQ", "SPY"]


def test_flag_missing_evidence_still_warns():
    report = (
        "# Brief\n\n## TRADE PLAN\n```json\n"
        '{"ideas": [{"symbol": "GLD", "side": "long", "entry": 10, "stop": 9, "target": 12, "size": "", "risk_pct": 1.0, "rationale": "", "confidence": "low"}]}\n```\n'
    )
    plan = extract_trade_plan(report)
    trails = extract_evidence_trails(report)
    cov = evidence_coverage(plan, trails, report)
    assert cov["check"] == "warn"
    assert cov["missing"] == ["GLD"]
    assert cov["coverage_pct"] == pytest.approx(0.0)
    warned = flag_missing_evidence(report, plan, trails)
    assert "Evidence check (auto)" in warned
    assert "GLD" in warned
    assert warned.startswith(report.rstrip())


def test_coverage_with_inline_ref_counts_as_trailed():
    _ideas_json = '{"ideas": [{"symbol": "SPY", "side": "long", "entry": 1, "stop": 0, "target": 2, "size": "", "risk_pct": 1.0, "rationale": "", "confidence": "high"}, {"symbol": "GLD", "side": "long", "entry": 1, "stop": 0, "target": 2, "size": "", "risk_pct": 1.0, "rationale": "", "confidence": "low"}]}'
    report = "# Brief\n[backtest:SPY@15y]\n\n## TRADE PLAN\n```json\n" + _ideas_json + "\n```\n"
    report2 = report.replace("[backtest:SPY@15y]", "[backtest:GLD@15y]")
    plan = extract_trade_plan(report2)
    trails = extract_evidence_trails(report2)
    assert trails == []
    cov = evidence_coverage(plan, trails, report2)
    assert "SPY" in cov["missing"]
    assert "GLD" not in cov["missing"]
    assert cov["coverage_pct"] == pytest.approx(0.5)
    assert cov["check"] == "warn"
    assert "GLD" in cov["trailed"]
    report3 = "# Brief\n[backtest:SPY@15y] [sweep:GLD@10y]\n\n## TRADE PLAN\n```json\n" + _ideas_json + "\n```\n"
    plan3 = extract_trade_plan(report3)
    cov3 = evidence_coverage(plan3, [], report3)
    assert cov3["missing"] == []
    assert cov3["coverage_pct"] == pytest.approx(1.0)
    assert cov3["check"] == "pass"


def test_an_evidence_block_with_a_qualifier_still_counts():
    """A desk run writes "GLD (held position)" when the idea is an exit verdict.

    The colon was required immediately after the ticker, so a perfectly good trail was reported
    as missing and the auto-check warned on every exit verdict.
    """
    report = """\
# Brief

**Evidence Trail for GLD (held position):**
- News sources: https://example.com/gold
- Sentiment: 0.2 (bullish) from test
- Backtest: trend over 5y, Sharpe=0.4
- Walk-forward: out-of-sample Sharpe=0.3
- Monte Carlo: 5th percentile -3.2R
- Macro/economy: hawkish scenario, model output

**Evidence Trail for AAPL:**
- News sources: https://example.com/aapl
- Sentiment: 0.4 (bullish) from test
- Backtest: trend over 5y, Sharpe=0.8
- Walk-forward: out-of-sample Sharpe=0.6

## TRADE PLAN
```json
{"ideas": [
  {"symbol": "GLD", "action": "trim", "ledger_id": "L1", "fraction": 0.5},
  {"symbol": "AAPL", "action": "trim", "ledger_id": "L2", "fraction": 0.5}
]}
```
"""
    plan = extract_trade_plan(report)
    trails = extract_evidence_trails(report)
    assert sorted(t["ticker"] for t in trails) == ["AAPL", "GLD"]
    gld = next(t for t in trails if t["ticker"] == "GLD")
    assert gld["details"]["monte carlo"] == "5th percentile -3.2R"
    assert "hawkish" in gld["details"]["macro/economy"]
    cov = evidence_coverage(plan, trails, report)
    assert cov["missing"] == []
    assert cov["check"] == "pass"
    assert flag_missing_evidence(report, plan, trails) == report


def test_get_session_evidence_shape(monkeypatch, tmp_path):
    from app.agent.plan import PlanStore
    from app.agent.store import SessionStore
    from app.main import app

    # Isolate stores to tmp_path so we don't pollute data_cache
    sess_root = tmp_path / "sessions"
    plan_root = tmp_path / "plans"
    monkeypatch.setattr("app.agent.store.DEFAULT_ROOT", sess_root)
    monkeypatch.setattr("app.agent.plan.DEFAULT_ROOT", plan_root)
    # Rebind singletons
    import app.agent.store as store_mod
    import app.agent.plan as plan_mod
    store_mod._session_store = None
    plan_mod._plans = None
    monkeypatch.setattr("app.main.agent_store", SessionStore(root=sess_root))
    # Also patch plan_store import path used inside runner/main
    monkeypatch.setattr("app.agent.plan.plan_store", lambda: PlanStore(root=plan_root))
    monkeypatch.setattr("app.agent.store.session_store", lambda: SessionStore(root=sess_root))

    client = TestClient(app)
    # Create a session via the store directly (no LLM) and simulate runner coverage logic
    store = SessionStore(root=sess_root)
    sid = store.create({"title": "Morning Brief", "objective": "o", "kind": "morning", "symbols": ["SPY"], "strategies": []})
    report = _REPORT_TWO
    plan = extract_trade_plan(report)
    trails = extract_evidence_trails(report)
    cov = evidence_coverage(plan, trails, report)
    store.update(sid, report=report, trade_plan=plan, evidence_trails=trails, evidence_coverage=cov)
    store.append_event(sid, "evidence", f"Evidence: {len(cov['trailed'])}/{len(plan)} ideas trailed ({int(cov['coverage_pct']*100)}%). Missing: none")

    r = client.get(f"/api/agent/sessions/{sid}/evidence")
    assert r.status_code == 200
    data = r.json()
    assert data["session_id"] == sid
    assert "trade_plan" in data
    assert "trails" in data
    assert "coverage" in data
    assert "check" in data
    assert "generated_at" in data
    assert data["coverage"]["coverage_pct"] == pytest.approx(1.0)
    assert data["coverage"]["check"] == "pass"
    assert data["check"] == "pass"
    # coverage_pct == len(trailed)/len(plan)
    assert data["coverage"]["coverage_pct"] == pytest.approx(len(data["coverage"]["trailed"]) / len(data["trade_plan"]))


def test_get_plan_evidence_mirrors_session(monkeypatch, tmp_path):
    from app.agent.plan import PlanStore
    from app.agent.store import SessionStore
    from app.main import app

    sess_root = tmp_path / "sessions2"
    plan_root = tmp_path / "plans2"
    import app.agent.store as store_mod
    import app.agent.plan as plan_mod

    store_mod._session_store = None
    plan_mod._plans = None
    monkeypatch.setattr("app.agent.store.DEFAULT_ROOT", sess_root)
    monkeypatch.setattr("app.agent.plan.DEFAULT_ROOT", plan_root)
    s_store = SessionStore(root=sess_root)
    p_store = PlanStore(root=plan_root)
    monkeypatch.setattr("app.main.agent_store", s_store)
    monkeypatch.setattr("app.agent.plan.plan_store", lambda: p_store)
    monkeypatch.setattr("app.agent.store.session_store", lambda: s_store)

    client = TestClient(app)
    # Create session and plan via PlanStore.create which should copy coverage
    store = s_store
    sid = store.create({"title": "Weekly", "objective": "o", "kind": "weekly", "symbols": ["SPY", "GLD"], "strategies": []})
    _ij = '{"ideas": [{"symbol": "SPY", "side": "long", "entry": 1, "stop": 0, "target": 2, "size": "", "risk_pct": 1.0, "rationale": "", "confidence": "high"}, {"symbol": "GLD", "side": "long", "entry": 1, "stop": 0, "target": 2, "size": "", "risk_pct": 1.0, "rationale": "", "confidence": "low"}]}'
    report = "# Brief\n**Evidence Trail for SPY:**\n- News sources: https://example.com\n- Sentiment: 0.3 (bullish)\n- Backtest: sma_cross over 15y, Sharpe=1.0\n- Walk-forward: out-of-sample Sharpe=0.5\n- Regimes: 10% bull\n- Confidence: HIGH\n\n[backtest:GLD@15y]\n\n## TRADE PLAN\n```json\n" + _ij + "\n```\n"
    plan_ideas = extract_trade_plan(report)
    trails = extract_evidence_trails(report)
    cov = evidence_coverage(plan_ideas, trails, report)
    store.update(sid, report=report, trade_plan=plan_ideas, evidence_trails=trails, evidence_coverage=cov)

    created = p_store.create(title="Weekly Plan", report=report, trade_plan=plan_ideas, session_id=sid)
    pid = created["id"]

    r_sess = client.get(f"/api/agent/sessions/{sid}/evidence")
    r_plan = client.get(f"/api/plans/{pid}/evidence")
    assert r_sess.status_code == 200
    assert r_plan.status_code == 200
    sess_cov = r_sess.json()["coverage"]
    plan_cov = r_plan.json()["coverage"]
    assert sess_cov == plan_cov
    assert plan_cov["coverage_pct"] == pytest.approx(1.0)
    assert plan_cov["check"] == "pass"
    # Plan GET should also have coverage without re-parse
    plan_doc = p_store.get(pid)
    assert plan_doc.get("evidence_coverage") == plan_cov
