"""Multi-user auth: one admin running the instance and adding team members.

The single-owner login/logout contract lives in ``test_auth_flow.py``; this file
covers what is new — roles, admin-only user management, forced password changes,
and the two ways an admin could accidentally lock everyone out.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core import accounts
from app.main import app

ADMIN_PW = "admin-password"
MEMBER_PW = "initial-password"
NEW_PW = "member-own-password"


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Fresh client with the auth stores pointed at a temp database.

    Auth is turned ON explicitly: the app ships with it on, but the suite-wide
    conftest disables it so unrelated tests are not gated.
    """
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "1")
    # conftest already pins AXIOM_DATABASE_URL; this also covers an explicit store.
    monkeypatch.setattr(accounts.USERS, "path", tmp_path / "users.json")
    monkeypatch.setattr(accounts.SESSIONS, "path", tmp_path / "users.json")
    accounts.SESSIONS.clear()
    yield TestClient(app)
    accounts.SESSIONS.clear()


def _seed_admin(username: str = "alice") -> None:
    assert accounts.USERS.create(
        username, ADMIN_PW, role="admin", display_name="Alice"
    )


def _login(c: TestClient, username: str, password: str):
    r = c.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r


def _add_member(admin: TestClient, username: str = "bob", **overrides):
    payload = {
        "username": username,
        "password": MEMBER_PW,
        "display_name": "Bob",
        # The API default is True (force a change at first login). Tests that are
        # not about that flow opt out, so their assertions are about permissions.
        "must_change_password": False,
    }
    payload.update(overrides)
    r = admin.post("/api/admin/users", json=payload)
    assert r.status_code == 200, r.text
    return r.json()["user"]


def _find(admin: TestClient, username: str) -> dict:
    users = admin.get("/api/admin/users").json()["users"]
    return next(u for u in users if u["username"] == username)


# --------------------------------------------------------------- the basics --


def test_admin_creates_a_family_member_who_can_then_log_in(client: TestClient) -> None:
    _seed_admin()
    _login(client, "alice", ADMIN_PW)
    member = _add_member(client)
    assert member["role"] == "member"
    assert member["username"] == "bob"
    client.post("/api/auth/logout")

    # they can sign in with the password the admin gave them
    _login(client, "bob", MEMBER_PW)
    me = client.get("/api/auth/me").json()
    assert me["user"] == "bob"
    assert me["role"] == "member"
    assert client.get("/api/plans").status_code == 200


def test_admin_can_create_a_second_admin(client: TestClient) -> None:
    _seed_admin()
    _login(client, "alice", ADMIN_PW)
    other = _add_member(client, "trusted", role="admin")
    assert other["role"] == "admin"


def test_duplicate_username_is_refused(client: TestClient) -> None:
    _seed_admin()
    _login(client, "alice", ADMIN_PW)
    _add_member(client)
    r = client.post("/api/admin/users", json={"username": "bob", "password": MEMBER_PW})
    assert r.status_code == 409


def test_short_initial_password_is_refused(client: TestClient) -> None:
    _seed_admin()
    _login(client, "alice", ADMIN_PW)
    r = client.post("/api/admin/users", json={"username": "kid", "password": "short"})
    assert r.status_code == 400
    assert "at least" in r.json()["detail"]


def test_user_list_never_leaks_password_hashes(client: TestClient) -> None:
    _seed_admin()
    _login(client, "alice", ADMIN_PW)
    _add_member(client)
    body = client.get("/api/admin/users").json()
    assert {u["username"] for u in body["users"]} == {"alice", "bob"}
    # admins come first, and no hash/derived field is exposed anywhere
    assert [u["role"] for u in body["users"]] == ["admin", "member"]
    assert body["me"]  # the caller's own id, for "you" affordances in the UI
    blob = str(body)
    assert "scrypt$" not in blob and "password_hash" not in blob


# ------------------------------------------------------- the admin boundary --


def test_member_cannot_reach_the_admin_area(client: TestClient) -> None:
    _seed_admin()
    admin = TestClient(app)
    _login(admin, "alice", ADMIN_PW)
    _add_member(admin)

    _login(client, "bob", MEMBER_PW)
    r = client.get("/api/admin/users")
    assert r.status_code == 403
    assert r.json()["detail"] == "administrator access required"
    # and cannot write either
    assert client.post("/api/admin/users", json={"username": "x", "password": "longenough1"}).status_code == 403
    assert client.patch(f"/api/admin/users/{_find(admin, 'bob')['id']}", json={"disabled": True}).status_code == 403


def test_unauthenticated_cannot_reach_the_admin_area(client: TestClient) -> None:
    assert client.get("/api/admin/users").status_code == 401


def test_member_cannot_manage_other_accounts_even_by_id(client: TestClient) -> None:
    _seed_admin()
    admin = TestClient(app)
    _login(admin, "alice", ADMIN_PW)
    member = _add_member(admin)

    _login(client, "bob", MEMBER_PW)
    assert client.delete(f"/api/admin/users/{member['id']}").status_code == 403
    assert (
        client.post(
            f"/api/admin/users/{member['id']}/password", json={"password": "hijacked-password"}
        ).status_code
        == 403
    )


# ------------------------------------------------- forced password change ---


def test_new_member_is_gated_until_they_change_their_password(client: TestClient) -> None:
    _seed_admin()
    _login(client, "alice", ADMIN_PW)
    member = _add_member(client, must_change_password=True)
    assert member["must_change_password"] is True  # the API default for a new member
    client.post("/api/auth/logout")

    _login(client, "bob", MEMBER_PW)
    blocked = client.get("/api/plans")
    assert blocked.status_code == 403
    # a machine-readable code, so the SPA can route without parsing prose
    assert blocked.json()["code"] == "password_change_required"

    # the change itself is reachable while the change is pending
    r = client.post(
        "/api/auth/password",
        json={"current_password": MEMBER_PW, "new_password": NEW_PW},
    )
    assert r.status_code == 200
    assert client.get("/api/plans").status_code == 200
    me = client.get("/api/auth/me").json()
    assert me["must_change_password"] is False


def test_change_password_requires_the_current_one(client: TestClient) -> None:
    _seed_admin()
    _login(client, "alice", ADMIN_PW)
    _add_member(client, must_change_password=False)
    client.post("/api/auth/logout")

    _login(client, "bob", MEMBER_PW)
    r = client.post(
        "/api/auth/password",
        json={"current_password": "not-my-password", "new_password": NEW_PW},
    )
    assert r.status_code == 400
    assert "current password" in r.json()["detail"]
    # the old password still works, so nothing was changed
    assert accounts.USERS.verify("bob", MEMBER_PW) is not None


def test_admin_can_reset_a_members_password(client: TestClient) -> None:
    _seed_admin()
    admin = TestClient(app)
    _login(admin, "alice", ADMIN_PW)
    member = _add_member(admin, must_change_password=False)

    r = admin.post(
        f"/api/admin/users/{member['id']}/password",
        json={"password": "fresh-password", "must_change_password": False},
    )
    assert r.status_code == 200

    _login(client, "bob", "fresh-password")
    assert client.get("/api/plans").status_code == 200
    # the old one is gone
    assert accounts.USERS.verify("bob", MEMBER_PW) is None


# ------------------------------------------------------ disable / lock out ---


def test_disabling_a_member_ends_her_session_immediately(client: TestClient) -> None:
    _seed_admin()
    admin = TestClient(app)
    _login(admin, "alice", ADMIN_PW)
    member = _add_member(admin, must_change_password=False)

    _login(client, "bob", MEMBER_PW)
    assert client.get("/api/plans").status_code == 200

    r = admin.patch(f"/api/admin/users/{member['id']}", json={"disabled": True})
    assert r.status_code == 200
    # their existing cookie dies at once, not at the next login
    assert client.get("/api/plans").status_code == 401
    # and a fresh login is refused too
    assert client.post(
        "/api/auth/login", json={"username": "bob", "password": MEMBER_PW}
    ).status_code == 401


def test_a_disabled_member_can_be_re_enabled(client: TestClient) -> None:
    _seed_admin()
    admin = TestClient(app)
    _login(admin, "alice", ADMIN_PW)
    member = _add_member(admin, must_change_password=False)

    admin.patch(f"/api/admin/users/{member['id']}", json={"disabled": True})
    admin.patch(f"/api/admin/users/{member['id']}", json={"disabled": False})
    _login(client, "bob", MEMBER_PW)
    assert client.get("/api/plans").status_code == 200


def test_admin_cannot_disable_or_demote_their_own_account(client: TestClient) -> None:
    _seed_admin()
    _login(client, "alice", ADMIN_PW)
    me = _find(client, "alice")
    for body in ({"disabled": True}, {"role": "member"}):
        r = client.patch(f"/api/admin/users/{me['id']}", json=body)
        assert r.status_code == 400, body
        assert "your own account" in r.json()["detail"]


def test_admin_cannot_delete_their_own_account(client: TestClient) -> None:
    _seed_admin()
    _login(client, "alice", ADMIN_PW)
    me = _find(client, "alice")
    r = client.delete(f"/api/admin/users/{me['id']}")
    assert r.status_code == 400


def test_the_instance_always_keeps_one_usable_admin(client: TestClient) -> None:
    """Nobody can remove the last way in.

    With a single account every destructive route hits the own-account guard (if
    the target is the only admin, the target *is* the caller). With two admins the
    other one may be demoted, because the caller still remains an admin.
    """
    _seed_admin()
    admin = TestClient(app)
    _login(admin, "alice", ADMIN_PW)
    second = _add_member(admin, "trusted", role="admin", must_change_password=False)

    # two admins: demoting the other is fine, and promoting back restores it
    assert (
        admin.patch(f"/api/admin/users/{second['id']}", json={"role": "member"}).status_code
        == 200
    )
    assert (
        admin.patch(f"/api/admin/users/{second['id']}", json={"role": "admin"}).status_code
        == 200
    )

    # the sole admin cannot remove their own access by any route
    mine = _find(admin, "alice")
    for body in ({"role": "member"}, {"disabled": True}):
        assert admin.patch(f"/api/admin/users/{mine['id']}", json=body).status_code == 400
    assert admin.delete(f"/api/admin/users/{mine['id']}").status_code == 400

    # and the instance still has a working, enabled admin
    assert accounts.USERS.count_admins() == 2
    assert _find(admin, "alice")["role"] == "admin"
    assert {u["username"] for u in admin.get("/api/admin/users").json()["users"]} == {
        "alice",
        "trusted",
    }


def test_deleting_a_member_removes_them_and_their_sessions(client: TestClient) -> None:
    _seed_admin()
    admin = TestClient(app)
    _login(admin, "alice", ADMIN_PW)
    member = _add_member(admin, must_change_password=False)

    _login(client, "bob", MEMBER_PW)
    assert client.get("/api/plans").status_code == 200

    assert admin.delete(f"/api/admin/users/{member['id']}").status_code == 200
    assert client.get("/api/plans").status_code == 401  # their session is gone with them
    assert accounts.USERS.get("bob") is None
    assert {u["username"] for u in admin.get("/api/admin/users").json()["users"]} == {"alice"}


def test_unknown_user_id_is_404_not_500(client: TestClient) -> None:
    _seed_admin()
    _login(client, "alice", ADMIN_PW)
    assert client.patch("/api/admin/users/nope", json={"disabled": True}).status_code == 404
    assert client.delete("/api/admin/users/nope").status_code == 404
    assert client.post("/api/admin/users/nope/password", json={"password": "longenough1"}).status_code == 404
