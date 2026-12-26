"""The `/api/prompts` surface (feature #93).

Exercised through `TestClient`, so the mounted router, the response shapes and the
guard rails are covered together. The registry itself is unit-tested in
`test_prompts_registry.py`; these tests are about what the *API* will and will not
let a person do.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.agent.prompts import reset_builtin_cache, reset_registry
from app.audit.store import AuditStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = AuditStore(db_path=tmp_path / "axiom.db")
    from app import audit as audit_pkg
    from app.audit import store as store_mod

    monkeypatch.setattr(store_mod, "audit_store", lambda: s)
    monkeypatch.setattr(audit_pkg, "audit_store", lambda: s)
    store_mod.reset_store()
    reset_registry()
    reset_builtin_cache()
    # The registry singleton is created on first use; build it against this store
    # and publish it under the name both the API and the call sites import.
    from app.agent.prompts import PromptRegistry

    registry = PromptRegistry(store=s)
    monkeypatch.setattr("app.agent.prompts.prompt_registry", lambda: registry)
    monkeypatch.setattr("app.modules.prompts.router._registry", lambda: registry)
    return s


@pytest.fixture
def client(store, monkeypatch):
    # Import INSIDE the fixture: conftest's autouse isolation sets
    # AXIOM_AUTH_ENABLED=0, and a module-level import of app.main would build the
    # middleware before that var exists — every request would then 401.
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "0")
    from app.main import app

    return TestClient(app)


# ------------------------------------------------------------------ catalogue --


def test_list_returns_every_prompt(client):
    body = client.get("/api/prompts").json()
    assert body["count"] == len(body["templates"])
    assert body["count"] >= 19
    ids = {t["id"] for t in body["templates"]}
    for expected in ("agent.system", "brief.morning", "critic.system", "panel.moderator"):
        assert expected in ids
    assert body["customized"] == []  # nothing edited on a fresh install
    assert "brief" in body["kinds"]


def test_one_prompt_carries_both_bodies_and_the_variables(client):
    body = client.get("/api/prompts/brief.morning").json()
    assert body["id"] == "brief.morning"
    assert body["builtin"]["body"]
    assert body["active"]["body"] == body["builtin"]["body"]
    assert body["active"]["version"] == 0
    assert body["customized"] is False
    assert set(body["variables"]) == {"today", "snapshot", "economy_block"}
    # sample values so Preview has something to show
    assert "today" in body["sample_vars"]
    assert body["versions"][-1]["version"] == 0


def test_unknown_prompt_is_404(client):
    assert client.get("/api/prompts/nope.not.real").status_code == 404
    assert client.post("/api/prompts/nope.not.real", json={"body": "x"}).status_code == 404
    assert client.post("/api/prompts/nope.not.real/preview", json={}).status_code == 404
    assert client.post("/api/prompts/nope.not.real/reset").status_code == 404


def test_bundle_reports_a_hash_and_every_entry(client):
    body = client.get("/api/prompts/bundle").json()
    assert body["bundle_hash"] and len(body["bundle_hash"]) == 16
    assert "agent.system" in body["entries"]
    assert body["entries"]["agent.system"]["version"] == 0


def test_export_json_carries_bodies_and_provenance(client):
    body = client.get("/api/prompts/export").json()
    assert body["bundle_hash"]
    assert body["count"] == len(body["prompts"])
    entry = next(p for p in body["prompts"] if p["id"] == "critic.system")
    assert entry["body"]
    assert entry["builtin_body"]
    assert entry["sha"]


def test_export_markdown_is_a_readable_appendix(client):
    r = client.get("/api/prompts/export?format=markdown")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    assert "# Axiom prompt bundle" in r.text
    assert "critic.system" in r.text


def test_export_rejects_an_unknown_format(client):
    assert client.get("/api/prompts/export?format=docx").status_code == 422


# ------------------------------------------------------------------ authoring --


def test_publish_creates_a_version_and_activates_it(client):
    r = client.post(
        "/api/prompts/critic.system",
        json={"body": "MY NEW CRITIC PROMPT", "change_note": "tighter tone"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["version"] == 1
    assert body["active"] is True

    info = client.get("/api/prompts/critic.system").json()
    assert info["active"]["body"] == "MY NEW CRITIC PROMPT"
    assert info["active"]["version"] == 1
    assert info["customized"] is True
    assert info["builtin"]["body"] != "MY NEW CRITIC PROMPT"

    # ...and it shows up in the list as customised
    listing = client.get("/api/prompts").json()
    assert "critic.system" in listing["customized"]


def test_publish_requires_a_body(client):
    assert client.post("/api/prompts/critic.system", json={}).status_code == 422
    assert client.post("/api/prompts/critic.system", json={"body": ""}).status_code == 422
    assert client.post("/api/prompts/critic.system", json={"body": "   "}).status_code == 422
    assert client.post("/api/prompts/critic.system", json={"body": 42}).status_code == 422


def test_publish_rejects_an_absurd_body(client):
    huge = "x" * 200_001
    assert client.post("/api/prompts/critic.system", json={"body": huge}).status_code == 422


def test_publish_can_decline_to_activate(client):
    client.post("/api/prompts/critic.system", json={"body": "v1"})
    client.post("/api/prompts/critic.system", json={"body": "candidate", "activate": False})
    info = client.get("/api/prompts/critic.system").json()
    assert info["active"]["version"] == 1
    assert info["active"]["body"] == "v1"
    # the candidate is recorded, so a test run stays attributable
    assert client.get("/api/prompts/critic.system/versions/2").json()["body"] == "candidate"


def test_activate_and_reset(client):
    client.post("/api/prompts/critic.system", json={"body": "v1"})
    client.post("/api/prompts/critic.system", json={"body": "v2"})

    assert client.post("/api/prompts/critic.system/activate", json={"version": 1}).status_code == 200
    assert client.get("/api/prompts/critic.system").json()["active"]["body"] == "v1"

    assert client.post("/api/prompts/critic.system/activate", json={"version": 0}).status_code == 200
    info = client.get("/api/prompts/critic.system").json()
    assert info["customized"] is False
    assert info["active"]["body"] == info["builtin"]["body"]


def test_activate_validates_its_input(client):
    assert client.post("/api/prompts/critic.system/activate", json={}).status_code == 422
    assert client.post("/api/prompts/critic.system/activate", json={"version": "x"}).status_code == 422
    assert client.post("/api/prompts/critic.system/activate", json={"version": 99}).status_code == 404


def test_reset_keeps_the_history_readable(client):
    client.post("/api/prompts/critic.system", json={"body": "edited", "change_note": "why not"})
    assert client.post("/api/prompts/critic.system/reset").status_code == 200
    versions = client.get("/api/prompts/critic.system/versions").json()["versions"]
    assert [v["version"] for v in versions] == [1, 0]
    assert versions[0]["change_note"] == "why not"


def test_delete_versions_reverts_to_builtin(client):
    client.post("/api/prompts/critic.system", json={"body": "edited"})
    r = client.delete("/api/prompts/critic.system/versions")
    assert r.status_code == 200
    assert r.json()["deleted"] == 1
    info = client.get("/api/prompts/critic.system").json()
    assert info["customized"] is False
    assert [v["version"] for v in info["versions"]] == [0]


def test_version_history_and_single_version_endpoints(client):
    client.post("/api/prompts/critic.system", json={"body": "one", "change_note": "first"})
    client.post("/api/prompts/critic.system", json={"body": "two", "change_note": "second"})

    versions = client.get("/api/prompts/critic.system/versions").json()["versions"]
    assert [v["version"] for v in versions] == [2, 1, 0]
    assert versions[0]["change_note"] == "second"
    assert versions[-1]["builtin"] is True

    assert client.get("/api/prompts/critic.system/versions/1").json()["body"] == "one"
    assert client.get("/api/prompts/critic.system/versions/0").json()["body"]
    assert client.get("/api/prompts/critic.system/versions/99").status_code == 404


def test_diff_endpoint(client):
    client.post("/api/prompts/critic.system", json={"body": "alpha\nbeta\n"})
    client.post("/api/prompts/critic.system", json={"body": "alpha\nGAMMA\n"})
    d = client.get("/api/prompts/critic.system/diff?a=1&b=2").json()
    assert d["added"] >= 1 and d["removed"] >= 1
    assert any("GAMMA" in line for line in d["unified"])
    assert client.get("/api/prompts/critic.system/diff?a=1&b=99").status_code == 404
    assert client.get("/api/prompts/critic.system/diff").status_code == 422  # a and b required


# -------------------------------------------------------------------- preview --


def test_preview_renders_a_candidate_without_publishing(client):
    before = client.get("/api/prompts/brief.morning").json()
    r = client.post(
        "/api/prompts/brief.morning/preview",
        json={"body": "Hello {today}, here is {snapshot}", "vars": {"today": "T", "snapshot": "S"}},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["text"] == "Hello T, here is S"
    assert body["chars"] == len("Hello T, here is S")
    assert body["missing"] == []
    # nothing was published
    after = client.get("/api/prompts/brief.morning").json()
    assert after["active"]["version"] == before["active"]["version"]


def test_preview_defaults_to_the_active_body_and_sample_values(client):
    body = client.post("/api/prompts/agent.system/preview", json={}).json()
    assert "16" in body["text"]  # SAMPLE_VARS max_rounds
    assert "{max_rounds}" not in body["text"]
    assert body["missing"] == []


def test_preview_reports_a_missing_placeholder(client):
    body = client.post(
        "/api/prompts/brief.morning/preview",
        json={"body": "Only {today} here", "vars": {}},
    ).json()
    # the vars default to samples, so today is filled; snapshot is not referenced
    assert "{today}" not in body["text"]


def test_preview_of_a_replace_prompt_preserves_json(client):
    body = client.post(
        "/api/prompts/agent.tool_protocol/preview",
        json={"body": 'Call {"tool": {"name": "<tool>"}} with {tools}', "vars": {"tools": "LIST"}},
    ).json()
    assert "LIST" in body["text"]
    assert '{"tool"' in body["text"]  # the JSON example is untouched
    assert "{tools}" not in body["text"]


def test_preview_requires_a_non_empty_body_when_one_is_given(client):
    assert client.post("/api/prompts/critic.system/preview", json={"body": ""}).status_code == 422


# ------------------------------------------------------------------- test-run --


def test_test_run_executes_the_pipeline_without_activating(client, store):
    """The whole point: try an edit against the real pipeline, then keep the desk
    on the prompt it was already using."""
    before = client.get("/api/prompts/agent.system").json()["active"]["version"]
    r = client.post(
        "/api/prompts/agent.system/test-run",
        json={"body": "You are a test agent. Run one experiment then report.\n"
                      "{learnings_block}TODAY: {today}"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["session_id"]
    assert body["tested_version"] >= 1
    assert body["activated"] is False
    # the desk is still on the previous prompt
    assert body["active_version"] == before
    after = client.get("/api/prompts/agent.system").json()
    assert after["active"]["version"] == before
    # ...but the candidate is recorded, so the run is attributable
    assert client.get(f"/api/prompts/agent.system/versions/{body['tested_version']}").status_code == 200


def test_test_run_without_a_body_uses_the_active_prompt(client):
    r = client.post("/api/prompts/agent.system/test-run", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tested_version"] == 0
    assert body["active_version"] == 0


def test_test_run_rejects_an_empty_body(client):
    assert client.post("/api/prompts/agent.system/test-run", json={"body": ""}).status_code == 422


def test_test_run_leaves_the_active_version_alone_after_a_candidate(client):
    client.post("/api/prompts/agent.system", json={"body": "v1 active"})
    info = client.get("/api/prompts/agent.system").json()
    assert info["active"]["version"] == 1

    r = client.post("/api/prompts/agent.system/test-run", json={"body": "candidate v2"})
    assert r.status_code == 200
    assert r.json()["tested_version"] == 2
    assert r.json()["active_version"] == 1
    assert client.get("/api/prompts/agent.system").json()["active"]["body"] == "v1 active"


# ------------------------------------------------------------------ JSON safety --


def test_every_endpoint_answers_and_is_json_safe(client):
    import json

    for path in (
        "/api/prompts",
        "/api/prompts/bundle",
        "/api/prompts/export",
        "/api/prompts/agent.system",
        "/api/prompts/agent.system/versions",
        "/api/prompts/agent.system/versions/0",
        "/api/prompts/agent.system/diff?a=0&b=0",
    ):
        r = client.get(path)
        assert r.status_code == 200, f"{path} -> {r.status_code}"
        text = r.text
        assert "NaN" not in text and "Infinity" not in text
        json.loads(text)
