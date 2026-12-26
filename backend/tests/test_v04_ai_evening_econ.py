"""Tests for Axiom v0.4 — Evening Brief, Verify-Before-Publish, Prompt Registry, LLM Router, Semantic Linter & US/CA Econ Calibration."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.agent import claimlinter, plan as plan_mod, reports, router_llm, runner as runner_mod
from app.agent.config import AgentConfig
from app.agent.prompts import PromptRegistry
from app.agent.store import SessionStore
from app.econ.calibrate import calibrate, fetch_boc_macro
from app.jobs import defaults as job_defaults, schemas as job_schemas


class _FakeChat:
    api = "mock"

    def chat(self, messages, tools):
        return {
            "report": (
                "# Morning Tape\n\nSPY rose 1.25%.\n\n"
                "## TRADE PLAN\n```json\n"
                '{"ideas": [{"symbol": "SPY", "instrument": "etf", "side": "long", '
                '"entry": 500, "stop": 490, "target": 525}]}\n```\n'
            )
        }


def test_evening_reference_uses_same_owner_and_session_date():
    from datetime import datetime, timedelta

    from app.agent.store import session_store
    from app.data.market_hours import EASTERN
    from app.modules.agent.router import _morning_reference

    evening = datetime(2026, 11, 30, 16, 30, tzinfo=EASTERN)
    morning = evening.replace(hour=9)
    store = session_store()
    for owner, when in (("editor", morning - timedelta(days=1)), ("other", morning), ("editor", morning)):
        sid = store.create({"title": "Morning", "kind": "morning"}, owner=owner)
        store.update(sid, status="done", created_at=when.timestamp(),
                     report="Scenario: breadth improves.\n\n## TRADE PLAN\nPrivate execution details.")
    assert _morning_reference(store, "editor", evening) == (sid, "Scenario: breadth improves.")
    assert _morning_reference(store, "no-session", evening) == ("", "")




def test_evening_brief_registered_in_reports_jobs_and_runner():
    assert "evening" in reports.REPORT_KINDS
    assert reports.normalise_kind("closing_tape") == "evening"
    assert reports.normalise_kind("evening_brief") == "evening"
    assert "evening" in job_schemas.REPORT_KINDS
    assert "evening" in runner_mod.PUBLISH_BRIEF_KINDS
    assert "evening" in runner_mod.DEBATE_BRIEF_KINDS
    evening_jobs = [j for j in job_defaults.DEFAULT_JOBS if (j.get("payload") or {}).get("kind") == "evening"]
    assert len(evening_jobs) == 1
    assert evening_jobs[0]["schedule_kind"] == "market_close"
    assert evening_jobs[0]["schedule_expr"] == "earlier_sessions+30m"


def test_verify_before_publish_ordering_in_runner(tmp_path: Path, monkeypatch):
    events: list[str] = []

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Evening", "objective": "Close recap", "kind": "evening", "symbols": ["SPY"]})
    r = runner_mod.AgentRunner(cfg, store, sid)
    r.client = _FakeChat()

    orig_critic = r._run_critic
    orig_lint = claimlinter.lint_report
    plans = plan_mod.plan_store()
    orig_create = plans.create

    def _spy_critic(report):
        events.append("critic")
        return orig_critic(report)

    def _spy_lint(report, steps, **kw):
        events.append("lint")
        return orig_lint(report, steps, **kw)

    def _spy_create(*args, **kwargs):
        events.append("publish")
        return orig_create(*args, **kwargs)

    monkeypatch.setattr(r, "_run_critic", _spy_critic)
    monkeypatch.setattr(r, "_run_debate", lambda report: {"synthesis": "Private synthesis quotes 380bp."})
    monkeypatch.setattr(claimlinter, "lint_report", _spy_lint)
    monkeypatch.setattr(plans, "create", _spy_create)
    monkeypatch.setattr("app.notify.configured", lambda: True)
    monkeypatch.setattr(
        "app.modules.notify.router.api_notify_plan",
        lambda pid, payload=None: events.append("notify") or {"ok": True},
    )

    out = r.run()
    assert out["status"] == "done"
    assert events.index("critic") < events.index("publish")
    assert events.index("lint") < events.index("publish")
    assert events.index("publish") < events.index("notify")
    finished = store.get(sid)
    assert "Private synthesis quotes 380bp." in finished["report"]
    assert "Private synthesis" not in finished["report_core"]
    saved_plan = plans.get(finished["plan_id"])
    assert saved_plan["report_core"] == finished["report_core"]


def test_prompt_registry_includes_evening_desk_and_stock():
    reg = PromptRegistry()
    ids = {p["id"] for p in reg.list()}
    assert {"brief.evening", "brief.desk", "brief.stock"}.issubset(ids)


def test_router_llm_tiers_budget_and_failover():
    class _Cfg:
        def as_dict(self):
            return {
                "provider": "anthropic",
                "model": "claude-sonnet",
                "local_provider": "ollama",
                "local_model": "qwen3",
                "local_base_url": "http://127.0.0.1:11434/v1",
            }

        def quick_config(self):
            return {"provider": "gemini", "model": "gemini-flash", "base_url": ""}

        def llm_monthly_budget_usd(self):
            return 100.0

    cfg = _Cfg()
    fast = router_llm.route_model("parse_brief", cfg=cfg, monthly_spend_usd=10.0)
    assert fast["tier"] == "tier1_fast" and fast["provider"] == "gemini"
    assert fast["budget_status"] == "ok"

    warn = router_llm.route_model("editorial_prose", cfg=cfg, monthly_spend_usd=85.0)
    assert warn["tier"] == "tier3_frontier" and warn["provider"] == "anthropic"
    assert warn["budget_status"] == "soft_warning"

    capped = router_llm.route_model("editorial_prose", cfg=cfg, monthly_spend_usd=105.0)
    assert capped["budget_status"] == "hard_capped"
    assert capped["provider"] == "ollama"

    attempts: list[str] = []

    def _call(cand):
        attempts.append(cand["provider"])
        if cand["provider"] == "anthropic":
            raise TimeoutError("429 rate limit")
        return "ok-fallback"

    res, used = router_llm.with_failover(_call, warn["failover_chain"])
    assert res == "ok-fallback"
    assert attempts == ["anthropic", "gemini"]
    assert used["provider"] == "gemini"


def test_semantic_claim_linter_and_evidence_invocations():
    steps = [
        {
            "tool": "technicals_snapshot",
            "args": {"symbol": "NVDA"},
            "summary": "NVDA close 135.0 rsi 62.5 atr 4.2",
        },
        {
            "tool": "backtest",
            "args": {"symbol": "SPY"},
            "summary": "SPY sharpe 1.85 cagr 14.2%",
        },
    ]
    inv = claimlinter.verify_evidence_invocations(
        [
            {"symbol": "NVDA", "action": "open"},
            {"symbol": "SPY", "action": "open"},
        ],
        steps,
    )
    assert inv["ok"] is False
    assert inv["per_symbol"]["NVDA"]["missing"] == ["backtest"]
    assert inv["per_symbol"]["SPY"]["missing"] == ["technicals_snapshot"]

    # Cross-ticker check: attributing SPY's 1.85 Sharpe to NVDA is flagged even though 1.85 appears in steps.
    report = "NVDA shows a Sharpe of 1.85 on recent momentum."
    sem = claimlinter.lint_report_semantic(report, steps)
    assert sem["semantic_ok"] is False
    assert len(sem["cross_ticker_mismatches"]) == 1
    assert sem["cross_ticker_mismatches"][0]["ticker"] == "NVDA"


def test_metric_checks_use_successful_outputs_and_preserve_signed_exponents():
    from app.agent import claimlinter

    steps = [
        {"tool": "backtest", "ok": False, "args": {"symbol": "SPY"}, "summary": "Sharpe 87.34"},
        {"tool": "technicals_snapshot", "ok": True, "args": {"symbol": "SPY", "period": 63.7},
         "summary": "slope -0.46, force -1.80e8"},
    ]
    report = "SPY momentum slope −0.46, force −1.80e8. SPY Sharpe 87.34 and return 63.7."
    lint = claimlinter.lint_report_semantic(report, steps)
    assert lint["grounded"] == 2
    assert {row["token"] for row in lint["cross_ticker_mismatches"]} == {"87.34", "63.7"}
    assert not claimlinter.verify_evidence_invocations([{"symbol": "SPY"}], steps)["ok"]


def test_full_evidence_requires_digest_and_recovers_truncated_metric():
    import hashlib
    from app.agent.claimlinter import lint_report_semantic

    payload = '{"symbol":"SPY","sharpe":4.31,"atr":16.2,"atr_pct":2.4,"indicators":[{"name":"rsi_14","value":45.06}]}'
    step = {"ok": True, "args": {"symbol": "SPY"}, "summary": '{"symbol":"SPY"',
            "evidence_result": payload, "evidence": {"result_sha256": hashlib.sha256(payload.encode()).hexdigest()}}
    assert lint_report_semantic("SPY Sharpe 4.31.", [step])["semantic_ok"]
    assert not lint_report_semantic("SPY Sharpe 16.2.", [step])["semantic_ok"]
    assert lint_report_semantic("SPY ATR was 2.4%. RSI (14) was 45.06.", [step])["semantic_ok"]
    assert not lint_report_semantic("SPY RSI was 45.06%.", [step])["semantic_ok"]
    step["evidence_result"] = payload.replace("4.31", "9.99")
    assert not lint_report_semantic("SPY Sharpe 9.99.", [step])["semantic_ok"]


def test_econ_calibration_us_spreads_and_boc_valet(monkeypatch):
    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    def _fake_get(url, **kw):
        if "V39079" in url:
            return _Resp({"observations": [{"V39079": {"v": "3.25"}}]})
        if "BD.CDN.10YR.DQ.YLD" in url:
            return _Resp({"observations": [{"BD.CDN.10YR.DQ.YLD": {"v": "3.10"}}]})
        if "V41690973" in url:
            return _Resp({"observations": [{"V41690973": {"v": "2.1"}}]})
        raise AssertionError(url)

    monkeypatch.setattr("app.data.http_client.get", _fake_get)
    boc = fetch_boc_macro()
    assert boc["policy_rate"] == pytest.approx(3.25)

    blocs, _, prov = calibrate(
        allow_network=False,
        macro={
            "_as_of": "2026-11-28",
            "FEDFUNDS": {"latest": 4.25},
            "BAMLH0A0HYM2": {"latest": 3.45},
            "BAMLC0A0CM": {"latest": 1.10},
            "UMCSENT": {"latest": 74.0},
            "FYFSGDA188S": {"latest": -6.4},
        },
        boc=boc,
    )
    assert blocs["US"]["hy_credit_spread_bps"] == pytest.approx(345.0)
    assert blocs["US"]["ig_credit_spread_bps"] == pytest.approx(110.0)
    assert blocs["US"]["consumer_sentiment_index"] == pytest.approx(74.0)
    assert blocs["US"]["primary_deficit_pct_gdp"] == pytest.approx(6.4)
    assert blocs["CA"]["policy_rate"] == pytest.approx(3.25)
    assert blocs["CA"]["cpi_headline_yoy"] == pytest.approx(2.1)
    assert "boc-valet" in prov.sources
