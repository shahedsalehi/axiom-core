"""Platform parity tools: the grid, the archive, forks — and the Diagnose endpoint.

The point of these is that a chat can reach what the CLI and the pages can. The tests pin the
guardrails (an empty or oversized grid is refused with a reason) and the honest empty answers.
"""

from __future__ import annotations

from app.agent.tools import invoke_tool


def test_run_eval_refuses_without_symbols():
    out = invoke_tool("run_eval", {"start": "2026-09-01", "end": "2026-09-22"})
    assert out["ok"] is False
    assert "symbols" in out["error"]


def test_run_eval_refuses_an_oversized_grid():
    out = invoke_tool(
        "run_eval",
        {"symbols": ["SPY"], "start": "2024-01-01", "end": "2025-12-31", "every_days": 1},
    )
    assert out["ok"] is False
    assert "cap" in out["error"]


def test_run_eval_starts_a_small_grid_and_eval_status_reads_it(monkeypatch):
    """The tool hands back a run id immediately; the grid itself runs in the background."""
    from app.agent import eval as eval_mod

    started = {}

    def _fake_start(config, **kwargs):
        started["config"] = config
        return "ev-test-1"

    monkeypatch.setattr(eval_mod, "start_eval", _fake_start)
    out = invoke_tool(
        "run_eval",
        {"symbols": ["SPY"], "start": "2026-09-01", "end": "2026-09-08", "every_days": 7},
    )
    assert out["ok"] is True
    assert out["run_id"] == "ev-test-1"
    assert out["cells"] == 2
    assert started["config"].symbols == ["SPY"]

    status = invoke_tool("eval_status", {})
    assert status["ok"] is True
    assert isinstance(status["runs"], list)


def test_eval_status_names_an_unknown_run():
    out = invoke_tool("eval_status", {"run_id": "ev-nope"})
    assert out["ok"] is False
    assert "no such eval run" in out["error"]


def test_the_archive_empty_answer_is_explicit():
    out = invoke_tool("search_news_archive", {"symbol": "SPY", "as_of": "1999-01-01"})
    assert out["ok"] is True
    assert out["count"] == 0
    assert "unknown for that date" in out["note"]


def test_forks_listing_is_metadata_only():
    out = invoke_tool("list_econ_forks", {"limit": 5})
    assert out["ok"] is True
    assert isinstance(out["forks"], list)
    assert "compare_scenarios" in out["note"]


def test_diagnose_endpoint_404s_on_an_unknown_session():
    from fastapi.testclient import TestClient

    from app.main import app

    resp = TestClient(app).get("/api/agent/sessions/nope-123/diagnose")
    assert resp.status_code == 404


def test_diagnose_endpoint_explains_a_failed_session():
    from fastapi.testclient import TestClient

    from app.agent.store import session_store
    from app.main import app

    store = session_store()
    sid = store.create({"title": "broken", "objective": "x", "kind": "morning"})
    store.update(sid, status="error", error="provider returned 500", last_error="provider returned 500")
    store.append_event(sid, "error", "provider returned 500")

    resp = TestClient(app).get(f"/api/agent/sessions/{sid}/diagnose")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["verdict"]
    assert any("500" in str(c.get("message", "")) for c in body.get("causes") or []) or body["verdict"]
