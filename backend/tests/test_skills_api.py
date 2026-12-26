"""The /api/skills surface, including the route-order trap.

`POST /api/skills/refresh` is a literal path registered before `/{slug}`; if the order
were reversed FastAPI would match the literal as a slug and the endpoint would answer
404-or-wrong-object with no error anywhere — the same bug `/api/data/catalog` documents.
"""

from __future__ import annotations

import pytest

from app.skills.store import skill_store


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


@pytest.fixture(autouse=True)
def _indexed(client):
    """Every test starts from an indexed library (the conftest store is isolated)."""
    assert client.post("/api/skills/refresh").status_code == 200


def test_refresh_is_not_swallowed_by_the_slug_route(client):
    body = client.post("/api/skills/refresh").json()
    assert body["ok"] is True
    assert "added" in body and "errors" in body


def test_list_returns_the_builtins(client):
    body = client.get("/api/skills").json()
    assert body["count"] == 3
    slugs = {row["slug"] for row in body["skills"]}
    assert slugs == {"triage-morning-brief", "morning-brief-review", "new-strategy"}
    row = next(r for r in body["skills"] if r["slug"] == "triage-morning-brief")
    assert row["source"] == "builtin"
    assert row["enabled"] is True


def test_a_fresh_database_is_indexed_by_the_first_listing(client):
    """A clean install must not report "0 skills" until something else refreshes.

    `axiom skills` and any script hit this endpoint directly; the page happens to refresh
    first, which is why the empty first answer survived until the Docker smoke test.
    """
    import app.skills.store as skill_store_mod

    # A store whose index has never been populated (its own database via the env seam).
    previous = skill_store_mod._STORE
    try:
        skill_store_mod._STORE = skill_store_mod.SkillStore()
        assert skill_store_mod._STORE.list() == []
        body = client.get("/api/skills").json()
        assert body["count"] == 3
    finally:
        skill_store_mod._STORE = previous


def test_list_filters(client):
    assert client.get("/api/skills", params={"source": "local"}).json()["count"] == 0
    assert client.get("/api/skills", params={"tag": "ops"}).json()["count"] == 1
    assert client.get("/api/skills", params={"enabled": "false"}).json()["count"] == 0


def test_get_one_skill_in_full(client):
    body = client.get("/api/skills/triage-morning-brief").json()
    assert body["slug"] == "triage-morning-brief"
    assert body["body"].strip()
    assert body["preflight"]["ok"] is True
    assert "list_runs" in body["frontmatter"]["allowed_tools"]


def test_get_a_missing_skill_is_404(client):
    assert client.get("/api/skills/nope-not-here").status_code == 404


def test_create_then_update_then_rollback(client):
    text = "---\nname: Fresh\ndescription: a new procedure\n---\n# one\n"
    created = client.post("/api/skills/fresh", json={"text": text, "note": "first"})
    assert created.status_code == 200
    assert created.json()["skill"]["source"] == "local"

    updated = client.post("/api/skills/fresh", json={"body": "# two\n"})
    assert updated.status_code == 200
    assert "# two" in updated.json()["skill"]["body"]

    versions = client.get("/api/skills/fresh/versions").json()["versions"]
    assert [v["version"] for v in versions] == [2, 1]

    rolled = client.post("/api/skills/fresh/rollback", json={"version": 1})
    assert rolled.status_code == 200
    assert "# one" in rolled.json()["skill"]["body"]
    assert [v["version"] for v in rolled.json()["versions"]] == [3, 2, 1]


def test_a_write_with_no_content_is_a_400(client):
    response = client.post("/api/skills/whatever", json={})
    assert response.status_code == 400
    assert response.json()["ok"] is False


def test_a_malformed_document_is_a_400_not_a_500(client):
    response = client.post("/api/skills/broken", json={"text": "no frontmatter"})
    assert response.status_code == 400
    assert "frontmatter" in response.json()["error"]


def test_disable_then_enable(client):
    off = client.post("/api/skills/triage-morning-brief/disable")
    assert off.status_code == 200
    assert off.json()["skill"]["enabled"] is False
    on = client.post("/api/skills/triage-morning-brief/enable")
    assert on.json()["skill"]["enabled"] is True


def test_delete_moves_to_trash(client):
    client.post("/api/skills/temp", json={"text": "---\nname: T\ndescription: d\n---\nx\n"})
    response = client.delete("/api/skills/temp")
    assert response.status_code == 200
    assert response.json()["deleted"] == "temp"
    assert client.get("/api/skills/temp").status_code == 404


def test_a_builtin_cannot_be_deleted(client):
    response = client.delete("/api/skills/new-strategy")
    assert response.status_code == 400
    assert "builtin" in response.json()["error"]


def test_reference_files_are_readable_and_traversal_is_refused(client):
    store = skill_store()
    store.create("with-ref", "---\nname: R\ndescription: d\n---\nsee playbook.md\n")
    (store.user_dir / "with-ref" / "playbook.md").write_text("the playbook", encoding="utf-8")
    ok = client.get("/api/skills/with-ref/files/playbook.md")
    assert ok.status_code == 200
    assert ok.json()["text"] == "the playbook"
    bad = client.get("/api/skills/with-ref/files/..%2F..%2Fsecret.txt")
    assert bad.status_code == 400
