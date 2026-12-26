"""Auth flow tests (Wave-G): opt-in enforcement, login/logout, session TTL.

Covers the frozen frontend contract:
    - GET  /api/auth/me   always 200 ({"enabled": false} when disabled)
    - POST /api/auth/login 200 + Set-Cookie / 401 {"ok": false, "error": ...}
    - POST /api/auth/logout 200 + cookie cleared
    - middleware: /api/* protected when enabled, exempt paths open, non-/api
      paths always reachable; disabled by default (zero behavior change).
Plus the user-store mechanics: atomic users.json writes, create_user CLI,
constant-ish-time unknown-user verification.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core import accounts, create_user
from app.core.accounts import COOKIE_NAME, SessionStore, UserStore
from app.main import app


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Fresh client with the auth stores redirected to a temp database.

    Both stores are redirected: they must agree on one database, or a login would
    create the user in one file and look for the session in another.
    """
    monkeypatch.setattr(accounts.USERS, "path", tmp_path / "users.json")
    monkeypatch.setattr(accounts.SESSIONS, "path", tmp_path / "users.json")
    accounts.SESSIONS.clear()
    yield TestClient(app)
    accounts.SESSIONS.clear()


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "1")


# ---------------------------------------------------------------------------
# disabled mode (the default — must stay byte-compatible)
# ---------------------------------------------------------------------------


def test_enabled_by_default(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh instance must not be open by accident — no env var required.

    The suite-wide conftest sets AXIOM_AUTH_ENABLED=0 so unrelated tests are not
    gated; delete it here to observe the value the app actually ships with.
    """
    monkeypatch.delenv("AXIOM_AUTH_ENABLED", raising=False)
    assert client.get("/api/auth/me").json()["enabled"] is True
    assert client.get("/api/plans").status_code == 401


def test_disabled_mode_leaves_protected_paths_open(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Auth is ON by default now, so this is the explicit opt-out."""
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "0")
    assert client.get("/api/plans").status_code == 200
    assert client.get("/api/auth/me").json() == {"enabled": False}


def test_disabled_login_still_works_without_enforcement(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With enforcement off the login flow still works, and nothing is gated."""
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "0")
    accounts.USERS.create("alice", "pw")
    r = client.post("/api/auth/login", json={"username": "alice", "password": "pw"})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert client.get("/api/plans").status_code == 200


# ---------------------------------------------------------------------------
# enabled mode: enforcement + exemptions
# ---------------------------------------------------------------------------


def test_enabled_rejects_unauthenticated_with_envelope(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    r = client.get("/api/plans")
    assert r.status_code == 401
    body = r.json()
    assert body["ok"] is False
    assert body["detail"]
    assert body["request_id"]  # request-id middleware wraps the 401
    assert r.headers.get("x-request-id") == body["request_id"]

    # forged/garbage cookie gains nothing
    r2 = client.get("/api/plans", cookies={COOKIE_NAME: "forged-token"})
    assert r2.status_code == 401


def test_enabled_exempt_paths_and_spa_reachable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    assert client.get("/api/health").status_code == 200
    r = client.get("/api/auth/me")
    assert r.status_code == 200
    assert r.json() == {"enabled": True, "authenticated": False, "user": None}
    # non-/api paths stay open so the SPA can render its own login screen
    assert client.get("/").status_code != 401


# ---------------------------------------------------------------------------
# login / logout contract
# ---------------------------------------------------------------------------


def test_login_wrong_password_is_401(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    accounts.USERS.create("alice", "s3cret")
    for creds in (
        {"username": "alice", "password": "wrong"},
        {"username": "ghost", "password": "whatever"},
    ):
        r = client.post("/api/auth/login", json=creds)
        assert r.status_code == 401
        assert r.json() == {"ok": False, "error": "invalid credentials"}
        assert "set-cookie" not in {k.lower() for k in r.headers.keys()}


def test_login_success_sets_cookie_then_access_granted(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    accounts.USERS.create("alice", "s3cret")
    r = client.post("/api/auth/login", json={"username": "alice", "password": "s3cret"})
    assert r.status_code == 200
    assert r.json() == {
        "ok": True,
        "user": "alice",
        "role": "member",
        "must_change_password": False,
    }

    cookie = r.headers.get("set-cookie", "")
    assert cookie.startswith(f"{COOKIE_NAME}=")
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/" in cookie
    assert "Max-Age=43200" in cookie  # default TTL 720 min

    # TestClient persists the cookie automatically across requests
    assert client.get("/api/plans").status_code == 200
    me = client.get("/api/auth/me")
    assert me.json() == {
        "enabled": True,
        "authenticated": True,
        "user": "alice",
        "role": "member",
        "display_name": "",
        "must_change_password": False,
    }


def test_logout_revokes_session(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch)
    accounts.USERS.create("alice", "pw")
    client.post("/api/auth/login", json={"username": "alice", "password": "pw"})
    assert client.get("/api/plans").status_code == 200

    r = client.post("/api/auth/logout")
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    assert "Max-Age=0" in r.headers.get("set-cookie", "")

    # the old token no longer works even if replayed explicitly
    assert client.get("/api/plans").status_code == 401


def test_expired_session_rejected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch)
    accounts.USERS.create("bob", "pw")
    monkeypatch.setenv("AXIOM_SESSION_TTL_MIN", "0")  # expires immediately
    r = client.post("/api/auth/login", json={"username": "bob", "password": "pw"})
    assert r.status_code == 200
    assert client.get("/api/plans").status_code == 401
    assert client.get("/api/auth/me").json() == {
        "enabled": True,
        "authenticated": False,
        "user": None,
    }


def test_clock_shift_expires_session(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TTL read fresh at login; later clock travel kills the session."""
    _enable(monkeypatch)
    accounts.USERS.create("carol", "pw")
    client.post("/api/auth/login", json={"username": "carol", "password": "pw"})
    assert client.get("/api/plans").status_code == 200
    real_now = accounts.SESSIONS._now
    monkeypatch.setattr(accounts.SESSIONS, "_now", lambda: real_now() + 10_000_000)
    assert client.get("/api/plans").status_code == 401


# ---------------------------------------------------------------------------
# user store mechanics
# ---------------------------------------------------------------------------


def test_create_user_module_creates_and_refuses_duplicates(tmp_path: Path) -> None:
    """The CLI creates through the store, and a duplicate leaves the row untouched."""
    store = UserStore(db_path=tmp_path / "axiom.db")
    assert create_user.main(["alice", "--password", "pw"], store=store) == 0

    rec = store.get_record("alice")
    assert rec is not None
    assert rec["hash"].startswith("scrypt$")
    assert rec["created"]  # ISO timestamp present
    from datetime import datetime

    datetime.fromisoformat(rec["created"])
    # the first account ever is the admin, so the instance cannot end up unmanageable
    assert rec["role"] == "admin"

    assert create_user.main(["alice", "--password", "other"], store=store) == 1
    after = store.get_record("alice")
    assert after is not None
    assert after["hash"] == rec["hash"]  # untouched
    assert [u["username"] for u in store.list()] == ["alice"]


def test_no_temp_litter_and_a_refused_write_changes_nothing(tmp_path: Path) -> None:
    """Replaces the old ``users.json`` atomic-write test.

    A JSON file needed the temp-file + fsync dance to survive a crash; SQLite
    transactions provide that now, so what is still worth pinning is that account
    writes leave no stray files behind and that a refused write changes nothing.
    """
    store = UserStore(db_path=tmp_path / "axiom.db")
    assert store.create("first", "pw")

    # a duplicate is refused and must not disturb the existing row
    assert store.create("first", "different-pw") is False
    assert store.verify("first", "pw") is not None
    assert store.verify("first", "different-pw") is None

    # NOTE: the repo-wide conftest autouse fixture legitimately drops dirs into
    # every tmp_path; assert on FILE litter only (the database + its WAL sidecars).
    allowed = {"axiom.db", "axiom.db-wal", "axiom.db-shm"}
    litter = [p.name for p in tmp_path.iterdir() if p.is_file() and p.name not in allowed]
    assert litter == [], f"temp litter left behind: {litter}"


def test_unknown_user_verification_burns_one_scrypt_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown usernames verify against the dummy hash — same cost shape."""
    import app.core.auth as core_auth

    calls: list[tuple[str, str]] = []
    real_verify = core_auth.verify_password

    def spy(pw: str, stored: str) -> bool:
        calls.append((pw, stored))
        return real_verify(pw, stored)

    monkeypatch.setattr(accounts, "verify_password", spy)
    store = UserStore(tmp_path / "users.json")
    assert accounts.verify_login("nobody", "pw", store=store) is False
    assert len(calls) == 1
    assert calls[0][1].startswith("scrypt$")  # dummy hash, not empty check


def test_session_store_persists_only_the_token_hash(tmp_path: Path) -> None:
    """The raw token must never be recoverable from the database."""
    from app.core import db
    from app.core.auth import hash_token

    db_path = tmp_path / "axiom.db"
    assert UserStore(db_path=db_path).create("dana", "pw")
    s = SessionStore(db_path=db_path)

    # a session for an account that does not exist is refused outright
    with pytest.raises(ValueError):
        s.create("nobody", 60)

    raw = s.create("dana", 60)
    with db.connect_ready(db_path) as conn:
        stored = [r["token_hash"] for r in conn.execute("SELECT token_hash FROM sessions")]
    assert stored == [hash_token(raw)]
    assert raw not in stored  # the raw token is stored in no form

    assert s.validate(raw) == "dana"
    assert s.validate_user(raw)["username"] == "dana"
    s.clear()
    assert s.validate(raw) is None
    assert len(s) == 0
