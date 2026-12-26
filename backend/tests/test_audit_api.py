"""The `/api/audit` read surface (features #91, #92, #94).

Exercised through `TestClient`, so the mounted router, the response shapes and the
JSON-safety of every payload are all covered together. The ledger is a real
per-test SQLite database (see conftest) and is seeded directly, so these tests say
nothing about the *capture* layer — that is `test_audit_llm_capture.py` /
`test_audit_http.py` / `test_audit_run_integration.py`.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.agent.store import SessionStore
from app.audit.store import AuditStore, sha16


def seeded_sha(text: str) -> str:
    """The prompt hash the capture layer would have stamped for ``text``."""
    return sha16(text)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    store = AuditStore(db_path=tmp_path / "axiom.db")
    # Patch the DEFINING module's singleton. pp.audit re-exports it, but both
    # pp.audit.record_* and the /api/audit router call pp.audit.store.
    # audit_store() at request time, so that is the binding to replace. Also
    # drop the cached instance so nothing built before the patch survives.
    from app.audit import store as store_mod
    from app import audit as audit_pkg

    monkeypatch.setattr(store_mod, "audit_store", lambda: store)
    monkeypatch.setattr(audit_pkg, "audit_store", lambda: store)
    store_mod.reset_store()
    return store


@pytest.fixture
def client(ledger, monkeypatch):
    # Import INSIDE the fixture: `conftest`'s autouse isolation sets
    # AXIOM_AUTH_ENABLED=0, and a module-level import of app.main would build the
    # middleware before that var exists — every request would then 401.
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "0")
    from app.main import app

    return TestClient(app)


@pytest.fixture
def seeded(ledger):
    """Two sessions' worth of ledger rows, one failure, one decision."""
    ledger.record_llm_call(
        session_id="ses-a", role="brief", round=1, provider="openai",
        model="gpt-4o-mini", status=200, ts=1000.0, duration_ms=120,
        request={"messages": [{"role": "system", "content": "SYS-PROMPT"},
                              {"role": "user", "content": "research SPY"}]},
        response={"choices": [{"message": {"content": '{"tool": {"name": "backtest"}}'},
                               "finish_reason": "tool_calls"}],
                  "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050}},
        system_text="SYS-PROMPT",
        api_key="sk-secretsecretsecret1234",
    )
    ledger.record_llm_call(
        session_id="ses-a", role="critic", round=0, provider="anthropic",
        model="claude-sonnet-4", status=500, ok=False, ts=1001.0, duration_ms=300,
        error="overloaded_error", request={"messages": []},
        response={"type": "error", "error": {"message": "overloaded"}},
    )
    ledger.record_llm_call(
        session_id="ses-b", role="brief", round=1, provider="openai",
        model="gpt-4o-mini", status=200, ts=1002.0, duration_ms=90,
        request={"messages": [{"role": "user", "content": "research QQQ"}]},
        response={"choices": [{"message": {"content": "done"}}],
                  "usage": {"prompt_tokens": 200, "completion_tokens": 10, "total_tokens": 210}},
    )
    ledger.record_http(
        session_id="ses-a", method="GET", url="https://finnhub.io/api/v1/news",
        status=200, provider="finnhub", kind="news", ts=1000.5, duration_ms=80,
        response_preview='{"headlines": []}',
    )
    ledger.record_decision(
        session_id="ses-a", subject="GLD", side="long", reason="gold momentum intact",
        confidence="high", sizing="half", risk_score=4.5, ts=1001.5,
        evidence_refs=[{"step_id": "R-a-1", "tool": "backtest"}],
    )
    return ledger


# --------------------------------------------------------------------- stats --


def test_stats_aggregates(client, seeded):
    r = client.get("/api/audit/stats")
    assert r.status_code == 200
    body = r.json()
    assert body["calls"] == 3
    assert body["ok_calls"] == 2
    assert body["failed_calls"] == 1
    assert body["error_rate"] == pytest.approx(1 / 3, abs=1e-3)
    assert body["tokens_total"] == 1050 + 210
    assert body["cost_usd"] > 0
    assert body["p50_ms"] > 0 and body["p95_ms"] >= body["p50_ms"]
    assert {row["key"] for row in body["by_model"]} == {"gpt-4o-mini", "claude-sonnet-4"}
    assert {row["key"] for row in body["by_role"]} == {"brief", "critic"}
    assert body["http"]["calls"] == 1
    assert body["decisions"]["total"] == 1
    assert body["counts"]["audit_llm_calls"] == 3


def test_stats_respects_the_time_window(client, seeded):
    # fixture call timestamps: 1000.0, 1001.0, 1002.0 (plus http 1000.5, decision 1001.5)
    assert client.get("/api/audit/stats?since=1001.6").json()["calls"] == 1
    assert client.get("/api/audit/stats?until=1000.9").json()["calls"] == 1
    assert client.get("/api/audit/stats?since=999.5&until=1001.9").json()["calls"] == 2
    # an unrecognizable bound is ignored rather than silently excluding everything
    assert client.get("/api/audit/stats?since=not-a-time").json()["calls"] == 3


def test_stats_accepts_an_iso_window(client, seeded):
    """A hand-written link should work, not only an epoch number."""
    body = client.get("/api/audit/stats?since=1970-01-01T00:00:00").json()
    assert body["calls"] == 3


def test_stats_is_json_safe(client, seeded):
    text = client.get("/api/audit/stats").text
    assert "NaN" not in text and "Infinity" not in text
    json.loads(text)


def test_models_endpoint(client, seeded):
    body = client.get("/api/audit/models").json()
    assert body["calls"] == 3
    assert body["tokens_total"] == 1260
    keys = {m["key"] for m in body["models"]}
    assert keys == {"gpt-4o-mini", "claude-sonnet-4"}


# --------------------------------------------------------------------- calls --


def test_calls_list_is_newest_first_and_body_free(client, seeded):
    body = client.get("/api/audit/calls").json()
    assert body["count"] == 3
    assert body["total"] == 3
    ts = [c["ts"] for c in body["calls"]]
    assert ts == sorted(ts, reverse=True)
    # the load-bearing property: a list never carries a body
    blob = json.dumps(body)
    assert "research SPY" not in blob
    assert "SYS-PROMPT" not in blob
    assert "request_json" not in blob and "response_json" not in blob


def test_calls_filters(client, seeded):
    assert client.get("/api/audit/calls?session_id=ses-a").json()["count"] == 2
    assert client.get("/api/audit/calls?role=critic").json()["count"] == 1
    assert client.get("/api/audit/calls?provider=anthropic").json()["count"] == 1
    assert client.get("/api/audit/calls?model=gpt-4o-mini").json()["count"] == 2
    assert client.get("/api/audit/calls?ok=false").json()["count"] == 1
    assert client.get("/api/audit/calls?q=overloaded").json()["count"] == 1
    assert client.get("/api/audit/calls?min_tokens=1000").json()["count"] == 1


def test_calls_pagination(client, seeded):
    page = client.get("/api/audit/calls?limit=2&offset=0").json()
    assert page["count"] == 2 and page["total"] == 3
    page2 = client.get("/api/audit/calls?limit=2&offset=2").json()
    assert page2["count"] == 1
    assert {c["id"] for c in page["calls"]}.isdisjoint({c["id"] for c in page2["calls"]})


def test_one_call_carries_the_exact_request_and_response(client, seeded):
    call_id = client.get("/api/audit/calls?role=brief&session_id=ses-a").json()["calls"][0]["id"]
    row = client.get(f"/api/audit/calls/{call_id}").json()
    assert row["request"]["messages"][0]["content"] == "SYS-PROMPT"
    assert row["response"]["choices"][0]["finish_reason"] == "tool_calls"
    assert row["tokens_total"] == 1050
    # The wrapper fingerprints the key (the store never sees it, so the fixture
    # cannot exercise that here — test_audit_llm_capture owns key_id).
    assert row["key_id"] == ""
    assert row["system_sha"] == seeded_sha("SYS-PROMPT")


def test_one_call_never_contains_the_key(client, seeded):
    call_id = client.get("/api/audit/calls?session_id=ses-a").json()["calls"][0]["id"]
    text = client.get(f"/api/audit/calls/{call_id}").text
    assert "sk-secretsecretsecret1234" not in text


def test_bodies_can_be_omitted(client, seeded):
    call_id = client.get("/api/audit/calls").json()["calls"][0]["id"]
    row = client.get(f"/api/audit/calls/{call_id}?body=false").json()
    assert "request" not in row and "response" not in row
    assert row["model"]  # metadata still present


def test_call_404(client):
    assert client.get("/api/audit/calls/nope").status_code == 404
    assert client.get("/api/audit/calls/nope/raw").status_code == 404


def test_raw_endpoint_returns_text(client, seeded):
    call_id = client.get("/api/audit/calls?session_id=ses-a").json()["calls"][0]["id"]
    r = client.get(f"/api/audit/calls/{call_id}/raw")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "## REQUEST" in r.text and "## RESPONSE" in r.text


# ---------------------------------------------------------------------- http --


def test_http_list_and_detail(client, seeded):
    body = client.get("/api/audit/http").json()
    assert body["count"] == 1
    row = body["requests"][0]
    assert row["provider"] == "finnhub"
    assert row["kind"] == "news"
    assert row["status"] == 200
    assert row["host"] == "finnhub.io"
    detail = client.get(f"/api/audit/http/{row['id']}").json()
    assert detail["response_preview"] == '{"headlines": []}'


def test_http_filters(client, seeded):
    assert client.get("/api/audit/http?provider=finnhub").json()["count"] == 1
    assert client.get("/api/audit/http?provider=brave").json()["count"] == 0
    assert client.get("/api/audit/http?kind=news").json()["count"] == 1
    assert client.get("/api/audit/http?session_id=ses-a").json()["count"] == 1
    assert client.get("/api/audit/http?session_id=ses-b").json()["count"] == 0


def test_http_404(client):
    assert client.get("/api/audit/http/nope").status_code == 404


# ----------------------------------------------------------------- decisions --


def test_decisions_list_and_detail(client, seeded):
    body = client.get("/api/audit/decisions").json()
    assert body["count"] == 1
    row = body["decisions"][0]
    assert row["subject"] == "GLD"
    assert row["side"] == "long"
    assert row["reason"] == "gold momentum intact"
    assert row["risk_score"] == 4.5
    assert row["sizing"] == "half"
    assert row["evidence_refs"][0]["step_id"] == "R-a-1"

    detail = client.get(f"/api/audit/decisions/{row['id']}").json()
    assert detail["subject"] == "GLD"
    assert detail["calls"] == []  # no call ids were linked in the fixture


def test_decision_detail_resolves_linked_calls(client, seeded):
    call_id = seeded.list_calls(session_id="ses-a")[0]["id"]
    did = seeded.record_decision(subject="SPY", reason="linked", call_ids=[call_id])
    detail = client.get(f"/api/audit/decisions/{did}").json()
    assert [c["id"] for c in detail["calls"]] == [call_id]


def test_decisions_filters_and_404(client, seeded):
    assert client.get("/api/audit/decisions?subject=GLD").json()["count"] == 1
    assert client.get("/api/audit/decisions?subject=SPY").json()["count"] == 0
    assert client.get("/api/audit/decisions?outcome=hit").json()["count"] == 0
    assert client.get("/api/audit/decisions/nope").status_code == 404


# ------------------------------------------------------------------ timeline --


def test_timeline_merges_records_for_one_session(client, seeded):
    body = client.get("/api/audit/timeline?session_id=ses-a").json()
    kinds = [e["kind"] for e in body["entries"]]
    assert kinds == ["llm", "http", "llm", "decision"]
    assert all("ses-b" not in json.dumps(e) for e in body["entries"])


def test_timeline_requires_a_session(client):
    assert client.get("/api/audit/timeline").status_code == 422
    assert client.get("/api/audit/timeline?session_id=").status_code == 422


def test_timeline_of_an_unknown_session_is_empty(client, seeded):
    body = client.get("/api/audit/timeline?session_id=nope").json()
    assert body["entries"] == []


# ------------------------------------------------------------- session views --


def test_session_calls_and_cost(client, seeded):
    body = client.get("/api/audit/sessions/ses-a/calls").json()
    assert body["count"] == 2
    assert body["cost"]["calls"] == 2
    assert body["cost"]["tokens_total"] == 1050
    assert body["cost"]["by_role"]["brief"]["calls"] == 1

    cost = client.get("/api/audit/sessions/ses-a/cost").json()
    assert cost["by_model"]["gpt-4o-mini"]["tokens"] == 1050


def test_conversation_is_a_chat_thread(client, seeded, monkeypatch, tmp_path):
    """The console's payload: system prompt → user turn → model call → decision."""
    sessions = SessionStore(root=tmp_path / "sessions")
    # The session must exist for the step/tool join and the fallback path.
    doc = sessions.create({"title": "conv", "objective": "x"})
    sessions._write_doc  # noqa: B018 — the store writes on create; keep lint quiet
    monkeypatch.setattr("app.main.agent_store", sessions)
    # Point the ledger rows at the session that actually exists.
    seeded.record_llm_call(
        session_id=doc, role="brief", round=1, provider="openai", model="gpt-4o-mini",
        status=200, ts=2000.0,
        request={"messages": [{"role": "system", "content": "you are the desk"},
                              {"role": "user", "content": "go"}]},
        response={"choices": [{"message": {"content": '{"report": "the answer"}'}}]},
        system_text="you are the desk",
    )
    sessions.append_step(doc, {"time": 2000.5, "tool": "backtest",
                              "args": {"symbol": "SPY"}, "ok": True,
                              "duration_s": 1.2, "summary": '{"sharpe": 1.1}'})

    body = client.get(f"/api/audit/sessions/{doc}/conversation").json()
    kinds = [t["kind"] for t in body["turns"]]
    assert "system" in kinds
    assert "user" in kinds
    assert "llm" in kinds
    assert "tool" in kinds
    assert body["has_ledger"] is True
    system_turn = next(t for t in body["turns"] if t["kind"] == "system")
    assert system_turn["text"] == "you are the desk"
    assert system_turn["system_sha"]
    llm_turn = next(t for t in body["turns"] if t["kind"] == "llm")
    assert llm_turn["response_text"] == '{"report": "the answer"}'
    tool_turn = next(t for t in body["turns"] if t["kind"] == "tool")
    assert tool_turn["step_id"].startswith("R-")
    # ordering: the prompt precedes the model call, which precedes the tool result
    assert kinds.index("system") < kinds.index("llm") < kinds.index("tool")


def test_conversation_is_empty_but_valid_for_an_unknown_session(client):
    body = client.get("/api/audit/sessions/nope/conversation").json()
    assert body["turns"] == []
    assert body["has_ledger"] is False


# -------------------------------------------------------------------- config --


def test_config_reports_the_settings_in_force(client, ledger):
    body = client.get("/api/audit/config").json()
    assert body["enabled"] is True
    assert body["max_body"] == 262144
    assert body["mutable"] == ["retain_days", "store_bodies", "max_body", "raw_mirror"]
    assert "counts" in body and "audit_llm_calls" in body["counts"]
    assert body["available"] is True


def test_config_put_persists_and_is_read_back(client):
    r = client.put("/api/audit/config", json={"retain_days": 30, "max_body": 4096})
    assert r.status_code == 200
    body = r.json()
    assert body["retain_days"] == 30
    assert body["max_body"] == 4096
    assert body["stored"]["retain_days"] == 30
    # and a fresh read agrees
    assert client.get("/api/audit/config").json()["retain_days"] == 30


def test_config_put_validates(client):
    assert client.put("/api/audit/config", json={"retain_days": "many"}).status_code == 422
    assert client.put("/api/audit/config", json={"max_body": 10}).status_code == 422


# --------------------------------------------------------------------- purge --


def test_purge_requires_a_cutoff(client, seeded):
    """No 'delete everything' shortcut: the ledger is the record of what happened."""
    assert client.post("/api/audit/purge", json={}).status_code == 422
    assert client.post("/api/audit/purge", json={"days": 0}).status_code == 422


def test_purge_by_days(client, seeded):
    body = client.post("/api/audit/purge", json={"days": 1}).json()
    assert body["ok"] is True
    assert body["deleted"]["calls"] >= 0  # fixture rows are ancient, so all go
    assert client.get("/api/audit/calls").json()["count"] == 0
    assert client.get("/api/audit/http").json()["count"] == 0


def test_purge_scoped_to_one_table(client, seeded):
    body = client.post("/api/audit/purge", json={"days": 1, "scope": "calls"}).json()
    assert set(body["deleted"]) == {"calls"}
    assert client.get("/api/audit/calls").json()["count"] == 0
    assert client.get("/api/audit/http").json()["count"] == 1  # untouched


def test_purge_rejects_an_unknown_scope(client, seeded):
    assert client.post("/api/audit/purge", json={"days": 1, "scope": "everything"}).status_code == 422


# ------------------------------------------------------------------- the page --


def test_every_endpoint_answers_on_an_empty_ledger(client):
    """A fresh install must render the page, not 500 on a missing row."""
    for path in (
        "/api/audit/stats",
        "/api/audit/models",
        "/api/audit/calls",
        "/api/audit/http",
        "/api/audit/decisions",
        "/api/audit/config",
        "/api/audit/sessions/anything/calls",
        "/api/audit/sessions/anything/cost",
        "/api/audit/sessions/anything/conversation",
        "/api/audit/timeline?session_id=anything",
    ):
        r = client.get(path)
        assert r.status_code == 200, f"{path} -> {r.status_code}: {r.text[:200]}"
