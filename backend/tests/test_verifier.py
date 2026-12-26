"""Tests for the nightly verifier daemon (P0-3).

Pure mock sessions, no LLM: verify_session / scan_recent / write_daily_report
/ run_once (report + knowledge dedup + counters) / flag-off gate.
"""

from __future__ import annotations

import json
import time

import pytest

from app.agent.knowledge import KnowledgeStore
from app.agent.store import SessionStore
from app.agent import verifier as V


def _grounded_session(sid: str = "sess-clean") -> dict:
    steps = [{"summary": {"sharpe": 1.5, "win_rate": 0.55}}]
    tool_calls = [
        {
            "tool_name": "backtest",
            "arguments": {"symbol": "SPY"},
            "result_summary": '{"sharpe": 1.5, "win_rate": 0.55}',
            "timestamp": 100.0,
        }
    ]
    return {
        "id": sid,
        "status": "done",
        "provider": "mock",
        "report": "Strategy Sharpe 1.5 with win rate 55.0%.",
        "steps": steps,
        "tool_calls": tool_calls,
        "trade_plan": [],
        "updated_at": time.time(),
        "created_at": time.time(),
    }


def _seed_store(store: SessionStore, session: dict) -> str:
    sid = store.create({"title": "t", "objective": "o"})
    # rewrite the doc with our mock fields (keeps the store format real)
    doc = store.get(sid)
    doc.update(session)
    doc["id"] = sid
    store.update(sid, **{k: v for k, v in doc.items() if k != "id"})
    store.set_status(sid, session.get("status", "done"))
    return sid


# 1. clean session passes ----------------------------------------------------


def test_verify_clean_session_passes():
    res = V.verify_session(_grounded_session())
    assert res["failed"] is False
    assert res["failed_checks"] == []
    assert res["lint"]["metric_ungrounded_count"] == 0
    assert res["lint"]["grounded_share"] == 1.0
    assert res["evidence"]["covered"] is True
    assert res["verdict"].startswith("PASS")


# 2. ungrounded metric claim fails -------------------------------------------


def test_verify_ungrounded_metric_fails():
    s = _grounded_session("sess-bad")
    s["report"] = "Strategy Sharpe 9.99 with win rate 55.0%."
    res = V.verify_session(s)
    assert res["failed"] is True
    assert "lint" in res["failed_checks"]
    assert res["lint"]["metric_ungrounded_count"] == 1
    assert res["verdict"].startswith("FAIL")


# 3. low grounded_share fails (no ungrounded metric, just weak grounding) ----


def test_verify_low_grounded_share_fails():
    s = _grounded_session("sess-share")
    filler = ("market notes on breadth and flows " * 12).strip()
    s["report"] = "Sharpe 1.5 confirmed. " + filler + " Readings 2.71 and 3.14 noted."
    res = V.verify_session(s)
    assert res["lint"]["metric_ungrounded_count"] == 0
    assert res["lint"]["grounded_share"] is not None
    assert res["lint"]["grounded_share"] < 0.85
    assert res["failed"] is True
    assert "grounded_share" in res["failed_checks"]


# 4. missing evidence fails --------------------------------------------------


def test_verify_missing_evidence_fails():
    s = _grounded_session("sess-ev")
    s["trade_plan"] = [{"symbol": "SPY", "side": "long"}]
    res = V.verify_session(s)
    assert res["lint"]["metric_ungrounded_count"] == 0
    assert res["evidence"]["covered"] is False
    assert res["evidence"]["missing"] == ["SPY"]
    assert res["failed"] is True
    assert "evidence" in res["failed_checks"]


# 5. scan_recent filters status + window -------------------------------------


def test_scan_recent_filters_status_and_window(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    good = _grounded_session()
    sid_good = _seed_store(store, good)
    bad_status = _grounded_session()
    bad_status["status"] = "error"
    _seed_store(store, bad_status)
    old = _grounded_session()
    sid_old = _seed_store(store, old)
    # Backdate the old session 48h. The store used to keep one JSON doc per
    # session, so a test could rewrite the file; sessions are SQLite rows now, and
    # ``store.update()`` deliberately always stamps ``updated_at`` to now (right for
    # live use), so an artificially old timestamp has to be written directly.
    old_ts = time.time() - 48 * 3600
    with store._open() as conn:
        conn.execute(
            "UPDATE agent_sessions SET updated_at = :ts, created_at = :ts WHERE id = :id",
            {"ts": old_ts, "id": sid_old},
        )

    found = V.scan_recent(hours=24, store=store)
    ids = {s["id"] for s in found}
    assert sid_good in ids
    assert len(found) == 1


# 6. daily report + learnings + dedup + counters ------------------------------


def test_daily_report_learnings_dedup_and_counters(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    knowledge = KnowledgeStore(path=tmp_path / "learnings.json")
    root = tmp_path / "verifier"
    s = _grounded_session()
    s["report"] = "Strategy Sharpe 9.99 with win rate 55.0%."
    sid = _seed_store(store, s)

    first = V.run_once(hours=24, store=store, knowledge=knowledge, root=root)
    assert first["scanned"] == 1
    assert first["failed"] == 1
    assert first["learnings_added"] == 1
    day_files = list(root.glob("????-??-??.json"))
    assert len(day_files) == 1
    payload = json.loads(day_files[0].read_text(encoding="utf-8"))
    assert payload["scanned"] == 1 and payload["failed"] == 1
    assert payload["results"][0]["session_id"] == sid

    items = knowledge.list(limit=50, kind="verifier")
    assert len(items) == 1
    assert items[0]["source_session"] == sid
    assert items[0]["origin"] == "verifier"
    assert "lint" in items[0]["tags"]
    assert items[0]["metric_ungrounded_count"] == 1

    counters = V.load_counters(root)
    assert counters["runs_total"] == 1
    assert counters["sessions_scanned"] == 1
    assert counters["failed_total"].get("lint") == 1

    # rerun dedups: same session + same count within 24h adds nothing
    second = V.run_once(hours=24, store=store, knowledge=knowledge, root=root)
    assert second["learnings_added"] == 0
    assert len(knowledge.list(limit=50, kind="verifier")) == 1
    assert V.load_counters(root)["runs_total"] == 2


# 7. flag-off spawns nothing --------------------------------------------------


def test_flag_off_spawns_nothing(monkeypatch):
    monkeypatch.setenv("AXIOM_VERIFY_ENABLED", "0")
    from app.core.config import reset_settings

    reset_settings()
    try:
        import app.main as main_mod

        assert main_mod._verifier_enabled() is False
        assert main_mod._start_verifier_daemon() is None
    finally:
        reset_settings()
    V.stop_verifier_daemon()


def test_knowledge_rejects_unknown_kind(tmp_path):
    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    with pytest.raises(ValueError):
        ks.add("x", kind="bogus")
    item = ks.add("y", kind="verifier", tags=["lint"], origin="verifier")
    assert item["kind"] == "verifier"
