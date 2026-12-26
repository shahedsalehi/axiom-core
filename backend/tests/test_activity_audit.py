"""The activity feed must include what the desk actually DID, not just what it made.

``app/activity.py`` aggregates every persistent source into one chronological feed
for the detailed-log page. It originally covered eight sources — sessions, alerts,
experiments, journal, plans, runs, blotter — but nothing from the audit ledger, so
the feed answered "what did the desk produce?" while leaving out "what requests did
it send, what did they cost, and why was this trade decided?". Those are precisely
the questions the audit work exists to answer.

These tests pin the three ledger sources into the feed, and pin the properties that
make the fold safe: bodies are never read, ordering stays chronological, and a broken
or absent ledger degrades to fewer entries rather than an exception.
"""

from __future__ import annotations

import pytest

from app import activity
from app.audit.store import AuditStore


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """A private audit ledger, wired into every binding `activity` can reach."""
    monkeypatch.setenv("AXIOM_AUDIT_RAW_DIR", str(tmp_path / "raw"))
    store = AuditStore(db_path=tmp_path / "audit.db")
    monkeypatch.setattr("app.audit.store.audit_store", lambda *a, **k: store)
    monkeypatch.setattr("app.audit.audit_store", lambda *a, **k: store)
    monkeypatch.setattr("app.audit.store.current_store", lambda *a, **k: store)
    return store


def _call(store, **over):
    args = {
        "provider": "gemini",
        "model": "gemini-2.0-flash",
        "endpoint": "https://example.invalid/v1:generateContent",
        "status": 200,
        "ok": True,
        "role": "brief",
        "session_id": "sess-1",
        "prompt_id": "brief.morning",
        "prompt_version": 2,
        "duration_ms": 1234,
        "request": {"messages": [{"role": "user", "content": "hi"}]},
        "response": {"usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}},
        "started_at": 1_700_000_000.0,
        "tool_names": ["backtest"],
        "finish_reason": "stop",
    }
    args.update(over)
    return store.record_llm_call(**args)


# ------------------------------------------------------------------ the sources --


def test_llm_calls_appear_in_the_feed(ledger):
    _call(ledger)
    entries = [e for e in activity.collect_activity()["entries"] if e["type"] == "llm_call"]
    assert len(entries) == 1
    e = entries[0]
    assert e["category"] == "audit"
    assert e["level"] == "info"
    # the role is what makes it readable ("the brief" vs "an anonymous call")
    assert "brief" in e["title"]
    assert "brief.morning" in e["title"]
    assert "v2" in e["title"]
    assert "gemini-2.0-flash" in e["title"]


def test_a_failed_call_is_an_error_entry(ledger):
    _call(ledger, status=429, ok=False, error="rate limited")
    e = next(e for e in activity.collect_activity()["entries"] if e["type"] == "llm_call")
    assert e["level"] == "error"
    assert "rate limited" in e["detail"]


def test_api_calls_appear_in_the_feed(ledger):
    ledger.record_http(
        method="GET",
        url="https://query1.finance.yahoo.com/v8/finance/chart/SPY?range=1mo",
        status=200,
        ok=True,
        caller="t_quotes",
        duration_ms=210,
        response_bytes=4096,
        started_at=1_700_000_100.0,
    )
    entries = [e for e in activity.collect_activity()["entries"] if e["type"] == "api_call"]
    assert len(entries) == 1
    e = entries[0]
    assert e["level"] == "info"
    assert "yahoo" in e["title"] or "yahoo" in e["detail"]
    assert "t_quotes" in e["detail"]


def test_decisions_carry_the_reason_into_the_feed(ledger):
    ledger.record_decision(
        kind="idea",
        subject="SPY",
        side="long",
        instrument="SPY",
        confidence="0.7",
        sizing="2%",
        reason="Trend intact above the 50-day with breadth improving.",
        outcome="hit",
        outcome_pct=3.2,
        actor="agent",
        started_at=1_700_000_200.0,
    )
    entries = [e for e in activity.collect_activity()["entries"] if e["type"] == "decision"]
    assert len(entries) == 1
    e = entries[0]
    # The whole point of the decision ledger is the "why", so it must survive the fold.
    assert "Trend intact above the 50-day" in e["detail"]
    assert e["level"] == "success"  # a hit
    assert "SPY" in e["title"]


def test_a_no_trade_decision_is_surfaced_as_a_warning(ledger):
    """'We looked and passed' is a result, and should not read as a non-event."""
    ledger.record_decision(
        kind="no_trade",
        subject="SPY",
        reason="No setup met the evidence bar.",
        started_at=1_700_000_300.0,
    )
    e = next(e for e in activity.collect_activity()["entries"] if e["type"] == "decision")
    assert e["level"] == "warning"
    assert "no_trade" in e["title"]


# ------------------------------------------------------------------- properties --


def test_entries_deep_link_into_the_audit_page(ledger):
    call_id = _call(ledger)
    e = next(e for e in activity.collect_activity()["entries"] if e["type"] == "llm_call")
    assert e["link"] == f"/audit?call={call_id}"
    assert e["meta"]["call_id"] == call_id


def test_the_feed_never_reads_a_body(ledger):
    """The feed stays cheap: metadata only. Bodies live behind the /audit inspector."""
    _call(ledger, request={"messages": [{"role": "user", "content": "SECRETPROMPTBODY"}]})
    blob = repr(activity.collect_activity())
    assert "SECRETPROMPTBODY" not in blob


def test_the_feed_is_chronological_across_sources(ledger):
    ledger.record_http(
        method="GET", url="https://example.invalid/a", status=200, ok=True,
        started_at=1_700_000_000.0,
    )
    ledger.record_decision(kind="idea", subject="AAA", started_at=1_700_000_500.0)
    _call(ledger, started_at=1_700_000_250.0)

    audit = [e for e in activity.collect_activity()["entries"] if e["category"] == "audit"]
    stamps = [e["ts"] for e in audit]
    assert stamps == sorted(stamps, reverse=True)


def test_stats_count_the_new_category(ledger):
    _call(ledger)
    ledger.record_decision(kind="idea", subject="SPY", started_at=1_700_000_100.0)
    stats = activity.collect_activity()["stats"]
    assert stats["by_category"].get("audit", 0) >= 2
    assert stats["by_type"].get("llm_call", 0) >= 1
    assert stats["by_type"].get("decision", 0) >= 1


def test_the_feed_stays_json_safe_with_ledger_rows(ledger):
    _call(ledger)
    ledger.record_http(method="GET", url="https://example.invalid/a", status=500, ok=False, error="boom")
    ledger.record_decision(kind="idea", subject="SPY", confidence="0.5", started_at=1_700_000_100.0)
    import json

    json.dumps(activity.collect_activity())


def test_an_unavailable_ledger_degrades_to_fewer_entries(monkeypatch):
    """A broken or disabled ledger must never break the log page."""
    def boom(*_a, **_k):
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr("app.audit.store.current_store", boom)
    out = activity.collect_activity()
    assert isinstance(out["entries"], list)
    assert out["stats"]["total"] >= 1  # the synthetic "generated" entry


def test_the_generated_summary_states_the_real_source_count(ledger):
    """The count is user-visible prose, so it must match reality when sources change."""
    _call(ledger)
    gen = next(
        e for e in activity.collect_activity()["entries"] if e["type"] == "activity_feed"
    )
    assert "11 sources" in gen["detail"]
