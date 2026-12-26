"""Per-user memory partitioning (P1-4) — the owner bucket and its list scopes.

The feature lets a memory store show a caller their own records plus the ones shared
with everyone plus the pre-partition heritage, instead of everything. The bucket
lives in the ``owner_user`` column that the multi-user work added to every
user-facing table (it is ``''`` in every row written before this feature, which is
why the empty string has to mean "legacy heritage" rather than "nobody").

The predicate exists twice on purpose — ``accounts.owner_visible`` in Python for
callers holding a document, and a SQL ``WHERE`` in the stores so ``list()`` filters
on the column without reading a single document. **Those two must agree**, so the
first test here pins them against each other across the whole scope/bucket matrix;
without it the two could drift and a user would silently see the wrong rows.
"""

from __future__ import annotations

import pytest

from app.agent.store import SessionStore, _owner_where
from app.core import accounts as A


# --------------------------------------------------------------- helpers ----


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "legacy"),
        ("", "legacy"),
        ("   ", "legacy"),
        ("alice", "alice"),
        ("  Alice  ", "alice"),
        ("GLOBAL", "global"),
        (0, "legacy"),
    ],
)
def test_normalize_owner(raw, expected):
    assert A.normalize_owner(raw) == expected


@pytest.mark.parametrize(
    ("item", "scope", "visible"),
    [
        # unfiltered scopes see everything
        ("alice", None, True),
        ("alice", "*", True),
        ("alice", "", True),
        # a named user sees own + shared + heritage
        ("alice", "alice", True),
        ("legacy", "alice", True),
        ("", "alice", True),
        ("global", "alice", True),
        ("bob", "alice", False),
        # "global" is the shared-only view
        ("global", "global", True),
        ("legacy", "global", False),
        ("alice", "global", False),
    ],
)
def test_owner_visible(item, scope, visible):
    assert A.owner_visible(item, scope) is visible


# ------------------------------------------------- the two forms must agree --


@pytest.mark.parametrize("stored", ["", "legacy", "global", "alice", "bob", "  ALICE "])
@pytest.mark.parametrize("scope", [None, "*", "", "global", "alice", "bob"])
def test_sql_owner_filter_matches_the_python_predicate(tmp_path, stored, scope):
    """`_owner_where` (SQL) and `owner_visible` (Python) are the same predicate.

    Any drift here means list() and a document-level check disagree about who can
    see a row, which is the one failure mode of this feature nobody would notice.
    """
    expected = A.owner_visible(stored, scope)
    where, params = _owner_where(scope)

    store = SessionStore(root=tmp_path / "sessions")
    if where:
        # A row exists either way; the SQL side is what is under test.
        sql = f"SELECT COUNT(*) AS n FROM agent_sessions WHERE {where}"
    else:
        sql = "SELECT COUNT(*) AS n FROM agent_sessions WHERE 1"

    with store._open() as conn:
        conn.execute(
            "INSERT INTO agent_sessions (seq, id, created_at, updated_at, status, "
            "kind, owner_user, title, objective, symbols, strategies, report, doc) "
            "VALUES (1, 'x', 0.0, 0.0, 'done', 'research', :owner, '', '', '[]', "
            "'[]', '', '{}')",
            {"owner": stored},
        )
        found = conn.execute(sql, params).fetchone()["n"]

    assert bool(found) is expected, f"scope={scope!r} stored={stored!r}"


# ------------------------------------------------------------- list scopes --


def _seeded(tmp_path) -> SessionStore:
    store = SessionStore(root=tmp_path / "sessions")
    store.create({"title": "alice own"}, owner="alice")
    store.create({"title": "bob own"}, owner="bob")
    store.create({"title": "shared"}, owner="global")
    store.create({"title": "heritage"})  # no owner -> '' -> legacy
    return store


def test_list_is_unfiltered_by_default(tmp_path):
    """The default must be unchanged: every existing caller sees every session."""
    store = _seeded(tmp_path)
    assert len(store.list()) == 4
    assert len(store.list(owner=None)) == 4
    assert len(store.list(owner="*")) == 4


def test_list_scopes_to_own_plus_shared_plus_heritage(tmp_path):
    store = _seeded(tmp_path)
    titles = {s["title"] for s in store.list(owner="alice")}
    assert titles == {"alice own", "shared", "heritage"}


def test_list_global_scope_is_shared_only(tmp_path):
    store = _seeded(tmp_path)
    titles = {s["title"] for s in store.list(owner="global")}
    assert titles == {"shared"}


def test_list_scope_never_leaks_another_users_rows(tmp_path):
    store = _seeded(tmp_path)
    assert "bob own" not in {s["title"] for s in store.list(owner="alice")}


# ------------------------------------------------------------ round-trips ----


def test_update_does_not_reset_the_owner_bucket(tmp_path):
    """`_write_doc` rewrites the whole row, so the bucket must survive an update.

    If `_row_to_doc` ever stops carrying `owner_user`, an ordinary update silently
    moves the record back to "legacy" and it starts showing up for everyone.
    """
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "mine"}, owner="alice")
    store.update(sid, objective="touched")
    assert store.get(sid)["owner_user"] == "alice"
    assert {s["title"] for s in store.list(owner="bob")} == set()
    assert {s["title"] for s in store.list(owner="alice")} == {"mine"}


def test_create_without_owner_is_legacy_equivalent(tmp_path):
    """No owner records '' (as every pre-existing row does), which reads as legacy."""
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "old style"})
    assert store.get(sid)["owner_user"] == ""
    assert {s["title"] for s in store.list(owner="alice")} == {"old style"}


def test_current_owner_is_none_when_auth_is_off(monkeypatch):
    """With auth disabled there is no owner, so callers keep the unfiltered view."""
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "0")

    class _Req:
        cookies: dict = {}
        headers: dict = {}

    assert A.current_owner(_Req()) is None


# ------------------------------------------------------------- plan store ---


def _plans(tmp_path):
    from app.agent.plan import PlanStore

    store = PlanStore(root=tmp_path / "plans")
    store.create("alice plan", "report a", [], owner="alice")
    store.create("bob plan", "report b", [], owner="bob")
    store.create("shared plan", "report s", [], owner="global")
    store.create("heritage plan", "report h", [])  # no owner -> '' -> legacy
    return store


def test_plan_list_is_unfiltered_by_default(tmp_path):
    store = _plans(tmp_path)
    assert len(store.list()) == 4
    assert len(store.list(owner=None)) == 4


def test_plan_list_scopes_like_the_predicate(tmp_path):
    store = _plans(tmp_path)
    assert {p["title"] for p in store.list(owner="alice")} == {
        "alice plan",
        "shared plan",
        "heritage plan",
    }
    assert {p["title"] for p in store.list(owner="global")} == {"shared plan"}
    assert "bob plan" not in {p["title"] for p in store.list(owner="alice")}


def test_plan_owner_survives_an_update(tmp_path):
    store = _plans(tmp_path)
    pid = next(p["id"] for p in store.list(owner="alice") if p["title"] == "alice plan")
    store.update(pid, title="alice plan v2")
    assert store.get(pid)["owner_user"] == "alice"
    assert "alice plan v2" in {p["title"] for p in store.list(owner="alice")}


# -------------------------------------------------------- knowledge store ---


def test_learning_scope_is_separate_from_provenance_owner(tmp_path):
    """``owner`` filters provenance and ``scope`` the partition — two arguments.

    P1-4's branch used one name for both, but ``learnings.owner`` already means
    where a learning came from, which is why the bucket lives in ``owner_user``.
    """
    from app.agent.knowledge import KnowledgeStore

    store = KnowledgeStore(path=tmp_path / "learnings.json")
    store.add("A lesson that alice learned.", kind="teach", tags=["data"])
    # The provenance filter is untouched by partitioning. A teach's provenance
    # ``owner`` is the store's default ("legacy") -- ``kind`` is what says "teach".
    assert len(store.list(owner="legacy")) == 1
    assert len(store.list(owner="remember")) == 0
    assert len(store.list(kind="teach")) == 1
    # a brand-new learning carries no bucket, so it reads as legacy -> visible
    assert len(store.list(scope="alice")) == 1
    assert len(store.list(scope="bob")) == 1
    assert len(store.list(scope="global")) == 0


def test_learning_scope_excludes_another_users_bucket(tmp_path):
    from app.agent.knowledge import KnowledgeStore

    store = KnowledgeStore(path=tmp_path / "learnings.json")
    keep = store.add("A lesson that alice learned.", kind="teach", tags=["data"])
    with store._open() as conn:
        conn.execute(
            "UPDATE learnings SET owner_user = 'bob' WHERE id = :id", {"id": keep["id"]}
        )
    assert store.list(scope="alice") == []
    assert len(store.list(scope="bob")) == 1


# --------------------------------------------------------------- endpoints --


def test_endpoints_still_return_everything_for_legacy_rows(tmp_path, monkeypatch):
    """The wiring must be invisible until rows actually carry a bucket.

    Auth is off suite-wide, so ``current_owner`` is None and the endpoints stay
    unfiltered; this pins that parameterising the routes did not change the
    response for existing data.
    """
    from fastapi.testclient import TestClient

    from app.agent.plan import PlanStore
    from app.main import app

    store = PlanStore(root=tmp_path / "plans")
    store.create("any plan", "r", [])
    monkeypatch.setattr("app.agent.plan.plan_store", lambda: store)

    body = TestClient(app).get("/api/plans").json()
    assert [p["title"] for p in body["plans"]] == ["any plan"]


def test_learning_endpoint_records_the_scope(tmp_path, monkeypatch):
    """A caller can partition a record on the way in (P1-4 write side)."""
    from fastapi.testclient import TestClient

    from app.agent.knowledge import KnowledgeStore
    from app.main import app

    store = KnowledgeStore(path=tmp_path / "learnings.json")
    monkeypatch.setattr("app.agent.knowledge.knowledge_store", lambda: store)

    r = TestClient(app).post(
        "/api/agent/learnings",
        json={"text": "A partitioned lesson for bob.", "scope": "bob"},
    )
    assert r.status_code == 200
    with store._open() as conn:
        assert [row["owner_user"] for row in conn.execute("SELECT owner_user FROM learnings")] == ["bob"]
    assert store.list(scope="alice") == []
    assert len(store.list(scope="bob")) == 1


def test_learning_endpoint_without_scope_stays_shared(tmp_path, monkeypatch):
    """No scope means unbucketed, which every reader treats as shared.

    This is the property that keeps partitioning opt-in: adding a learning without
    asking for a partition must not hide it from anyone.
    """
    from fastapi.testclient import TestClient

    from app.agent.knowledge import KnowledgeStore
    from app.main import app

    store = KnowledgeStore(path=tmp_path / "learnings.json")
    monkeypatch.setattr("app.agent.knowledge.knowledge_store", lambda: store)

    r = TestClient(app).post("/api/agent/learnings", json={"text": "A shared lesson."})
    assert r.status_code == 200
    with store._open() as conn:
        assert [row["owner_user"] for row in conn.execute("SELECT owner_user FROM learnings")] == [""]
    assert len(store.list(scope="alice")) == 1
    assert len(store.list(scope="bob")) == 1


def test_session_create_records_the_scope(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.agent.store import SessionStore
    from app.main import app

    store = SessionStore(root=tmp_path / "sessions")
    monkeypatch.setattr("app.main.agent_store", store)

    TestClient(app).post(
        "/api/agent/sessions", json={"title": "alice research", "scope": "alice", "run": False}
    )
    assert {s["title"] for s in store.list(owner="alice")} == {"alice research"}
    assert store.list(owner="bob") == []


# ----------------------------------------------------------------- promote --


def _scoped_learning(tmp_path, scope: str = "bob"):
    from app.agent.knowledge import KnowledgeStore

    store = KnowledgeStore(path=tmp_path / "learnings.json")
    item = store.add("A lesson that is private at first.", kind="teach", tags=["data"], scope=scope)
    return store, item["id"]


def test_promote_moves_a_bucket_to_global(tmp_path):
    """A bucket must not be a one-way door: promote is the way back to shared."""
    store, lid = _scoped_learning(tmp_path, scope="bob")
    assert store.list(scope="alice") == []  # private to bob

    store.promote(lid, actor="bob")

    assert len(store.list(scope="alice")) == 1
    assert len(store.list(scope="bob")) == 1
    with store._open() as conn:
        row = conn.execute("SELECT owner_user FROM learnings WHERE id = :id", {"id": lid}).fetchone()
    assert row["owner_user"] == "global"


def test_promote_unknown_id_raises_keyerror(tmp_path):
    store, _ = _scoped_learning(tmp_path)
    with pytest.raises(KeyError):
        store.promote("nope", actor="bob")


def test_promote_refuses_another_users_bucket_but_allows_an_admin(tmp_path, monkeypatch):
    """The guard only protects another user's bucket; shared and heritage are fair game."""
    store, lid = _scoped_learning(tmp_path, scope="bob")
    monkeypatch.setattr("app.agent.knowledge.auth_enabled", lambda: True)

    with pytest.raises(PermissionError):
        store.promote(lid, actor="alice")

    # an admin may promote anything
    store.promote(lid, actor="alice", is_admin=True)
    assert len(store.list(scope="alice")) == 1


def test_promote_endpoint_over_http(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    store, lid = _scoped_learning(tmp_path, scope="bob")
    monkeypatch.setattr("app.agent.knowledge.knowledge_store", lambda: store)
    client = TestClient(app)

    r = client.post(f"/api/agent/learnings/{lid}/promote", json={"reason": "useful to all"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "id": lid, "owner": "global"}
    assert len(store.list(scope="alice")) == 1
    # 404 for an id that does not exist
    assert client.post("/api/agent/learnings/nope/promote", json={}).status_code == 404


# --------------------------------------------------------------------- rag --


def test_rag_retrieval_is_partition_scoped(tmp_path, monkeypatch):
    """Another user's learning must not be RETRIEVED, not merely ranked lower.

    The branch demoted other owners' rows by 0.50 and kept them in the corpus,
    which still puts another user's memory one good match away from being injected
    into a prompt. Scoping the knowledge before the corpus is built removes them.
    """
    from app.agent.knowledge import KnowledgeStore
    from app.agent.rag import rag_search

    store = KnowledgeStore(path=tmp_path / "learnings.json")
    store.add(
        "Bob private lesson about position sizing risk.",
        kind="teach",
        tags=["data"],
        scope="bob",
    )
    monkeypatch.setattr("app.agent.knowledge.knowledge_store", lambda: store)

    def retrieved(owner):
        hits = rag_search(
            "position sizing risk",
            owner=owner,
            include_journal=False,
            include_sessions=False,
        )
        return {h.get("text", "") for h in hits}

    assert any("Bob private" in t for t in retrieved("bob"))
    assert not any("Bob private" in t for t in retrieved("alice"))
    # unscoped callers (anonymous / auth off) still see everything
    assert any("Bob private" in t for t in retrieved(None))


# ------------------------------------------------------------------- delete --


def test_delete_refuses_another_users_bucket(tmp_path, monkeypatch):
    """One member must not be able to delete another member's learning.

    Before this guard the DELETE route had no ownership check at all, so any
    authenticated user could remove anyone's learning (or the shared heritage).
    """
    store, lid = _scoped_learning(tmp_path, scope="bob")
    monkeypatch.setattr("app.agent.knowledge.auth_enabled", lambda: True)

    with pytest.raises(PermissionError):
        store.delete(lid, actor="alice")
    assert len(store.list(scope="bob")) == 1  # still there

    # the owner may, and so may an admin
    assert store.delete(lid, actor="bob") is True


def test_delete_refuses_shared_and_heritage_for_a_member(tmp_path, monkeypatch):
    """Shared records are everyone's, so removing them is an admin action."""
    from app.agent.knowledge import KnowledgeStore

    store = KnowledgeStore(path=tmp_path / "learnings.json")
    shared = store.add("A shared lesson.", kind="teach", tags=["data"], scope="global")
    legacy = store.add("An unscoped heritage lesson.", kind="teach", tags=["data"])
    monkeypatch.setattr("app.agent.knowledge.auth_enabled", lambda: True)

    for lid in (shared["id"], legacy["id"]):
        with pytest.raises(PermissionError):
            store.delete(lid, actor="alice")

    assert store.delete(shared["id"], actor="alice", is_admin=True) is True
    assert store.delete("missing", actor="alice", is_admin=True) is False


def test_delete_is_unguarded_when_auth_is_off(tmp_path, monkeypatch):
    """Single-user deploys keep the original behaviour exactly."""
    store, lid = _scoped_learning(tmp_path, scope="bob")
    monkeypatch.setattr("app.agent.knowledge.auth_enabled", lambda: False)
    assert store.delete(lid, actor="alice") is True


def test_delete_endpoint_403_for_another_users_learning(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    store, lid = _scoped_learning(tmp_path, scope="bob")
    monkeypatch.setattr("app.agent.knowledge.knowledge_store", lambda: store)
    monkeypatch.setattr("app.agent.knowledge.auth_enabled", lambda: True)
    # an anonymous caller resolves to no owner, so the guard refuses
    r = TestClient(app).delete(f"/api/agent/learnings/{lid}")
    assert r.status_code == 403
