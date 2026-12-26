"""Tests for the SQLite persistence layer (app.core.db, task W2-E).

Every test uses ``tmp_path`` for the database file (monkeypatching
``AXIOM_DB_PATH`` where the default-path resolution itself is under test), so
nothing is written to the real ``data_cache`` tree. Time travel is done by
monkeypatching the module-level clock seam ``db._utcnow``.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.core import auth, db


@pytest.fixture()
def db_path(tmp_path):
    """A fresh per-test database file with the schema initialized."""
    path = tmp_path / "test.db"
    db.init_db(path)
    return path


def _make_user(path, email="trader@example.com", pw="s3cret-pw"):
    return db.create_user(email, auth.hash_password(pw), display_name="Trader", path=path)


# ------------------------------------------------------------ path / conn ---

def test_default_db_path_env_override(tmp_path, monkeypatch) -> None:
    # This test is about the LEGACY fallback, and AXIOM_DATABASE_URL outranks it —
    # the suite-wide conftest sets that one, so clear it to exercise the fallback.
    monkeypatch.delenv("AXIOM_DATABASE_URL", raising=False)
    override = tmp_path / "nested" / "axiom.db"
    monkeypatch.setenv("AXIOM_DB_PATH", str(override))
    assert db.default_db_path() == override

    monkeypatch.delenv("AXIOM_DB_PATH", raising=False)
    resolved = db.default_db_path()
    assert resolved.name == "axiom.db"
    assert resolved.parent.name == "data_cache"


def test_connect_enables_wal_and_foreign_keys(db_path) -> None:
    with db.connect(db_path) as conn:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert str(journal).lower() == "wal"
        assert fk == 1


def test_the_journal_mode_is_configurable_for_shared_filesystems(db_path, monkeypatch) -> None:
    """`AXIOM_SQLITE_JOURNAL=DELETE` is what the Docker compose file sets.

    WAL keeps a shared-memory file open; over a bind mount from another OS that is the
    combination SQLite warns about. The rollback journal is safe there, and the app is
    single-process, so the container trades a little speed for a database that cannot be
    corrupted by a lock the host filesystem does not implement.
    """
    monkeypatch.setenv("AXIOM_SQLITE_JOURNAL", "delete")
    with db.connect(db_path) as conn:
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "delete"
    # and back, so a native run after a container run is unchanged
    monkeypatch.setenv("AXIOM_SQLITE_JOURNAL", "WAL")
    with db.connect(db_path) as conn:
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"


def test_an_unknown_journal_mode_falls_back_to_wal(db_path, monkeypatch) -> None:
    monkeypatch.setenv("AXIOM_SQLITE_JOURNAL", "banana")
    with db.connect(db_path) as conn:
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"


# ----------------------------------------------------------------- schema ---

def test_init_schema_idempotent_and_tables_present(db_path) -> None:
    with db.connect(db_path) as conn:  # second run on the same file
        db.init_schema(conn)
        names = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    assert {"users", "sessions", "settings", "schema_version"} <= names


def test_migrate_is_noop_when_current(db_path) -> None:
    with db.connect(db_path) as conn:
        before = db.get_schema_version(conn)
        assert before == db.CURRENT_SCHEMA_VERSION
        applied_rows = conn.execute("SELECT COUNT(*) AS c FROM schema_version").fetchone()["c"]
        after = db.migrate(conn)
        rows_after = conn.execute("SELECT COUNT(*) AS c FROM schema_version").fetchone()["c"]
    assert after == before == db.CURRENT_SCHEMA_VERSION
    assert rows_after == applied_rows  # nothing re-applied/duplicated


def test_migrate_rejects_newer_database(tmp_path) -> None:
    path = tmp_path / "future.db"
    with db.connect(path) as conn:
        db.init_schema(conn)
        db.set_schema_version(conn, db.CURRENT_SCHEMA_VERSION + 5)
    with db.connect(path) as conn, pytest.raises(RuntimeError, match="newer than supported"):
        db.migrate(conn)


# ------------------------------------------------------------------ users ---

def test_user_roundtrip_by_email_and_id(db_path) -> None:
    user = _make_user(db_path)
    assert user["email"] == "trader@example.com"
    assert user["display_name"] == "Trader"
    assert user["role"] == "owner"  # default role applied
    assert user["password_hash"].startswith("scrypt$")
    assert user["id"] and user["created_at"]

    assert db.get_user_by_email("TRADER@example.com", path=db_path)["id"] == user["id"]  # normalized
    assert db.get_user(user["id"], path=db_path)["email"] == user["email"]
    assert db.get_user("missing-id", path=db_path) is None
    assert db.get_user_by_email("ghost@example.com", path=db_path) is None


def test_duplicate_email_rejected(db_path) -> None:
    _make_user(db_path, email="dupe@example.com")
    with pytest.raises(ValueError, match="already registered"):
        _make_user(db_path, email="dupe@example.com")
    # The failed insert must not have created a second row.
    with db.connect(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
    assert count == 1


def test_create_user_rolls_back_cleanly_on_duplicate(db_path) -> None:
    first = _make_user(db_path, email="a@example.com", pw="pw-one")
    with pytest.raises(ValueError):
        # Same file, same email, different password — insert fails, nothing partial remains.
        db.create_user("a@example.com", auth.hash_password("pw-two"), path=db_path)
    again = db.get_user(first["id"], path=db_path)
    assert again is not None
    assert auth.verify_password("pw-one", again["password_hash"])


# --------------------------------------------------------------- sessions ---

def test_session_create_validate_roundtrip(db_path) -> None:
    user = _make_user(db_path)
    raw = db.create_session(user["id"], ttl_seconds=3600, path=db_path)
    assert raw and "$" not in raw  # urlsafe token, not a storage string

    who = db.validate_session(raw, path=db_path)
    assert who is not None
    assert who["id"] == user["id"]
    assert who["email"] == user["email"]
    assert "expires_at" not in who  # internal bookkeeping not leaked

    assert db.validate_session("forged-token", path=db_path) is None

    # Only the hash is persisted; it is exactly sha256 of the raw token.
    with db.connect(db_path) as conn:
        row = conn.execute("SELECT token_hash, user_id FROM sessions").fetchone()
    assert row["token_hash"] == auth.hash_token(raw)
    assert row["user_id"] == user["id"]


def test_session_expiry_via_monkeypatched_clock(db_path, monkeypatch) -> None:
    user = _make_user(db_path)
    real_now = datetime.now(timezone.utc)

    class FrozenClock:
        def __init__(self) -> None:
            self.now = real_now

        def __call__(self) -> datetime:
            return self.now

    clock = FrozenClock()
    monkeypatch.setattr(db, "_utcnow", clock)

    raw = db.create_session(user["id"], ttl_seconds=60.0, path=db_path)
    assert db.validate_session(raw, path=db_path)["id"] == user["id"]

    clock.now = real_now + timedelta(seconds=61)
    assert db.validate_session(raw, path=db_path) is None


def test_session_expiry_short_ttl_wallclock(db_path) -> None:
    user = _make_user(db_path)
    raw = db.create_session(user["id"], ttl_seconds=0.05, path=db_path)
    assert db.validate_session(raw, path=db_path) is not None
    time.sleep(0.2)
    assert db.validate_session(raw, path=db_path) is None


def test_revoke_single_session(db_path) -> None:
    user = _make_user(db_path)
    raw_a = db.create_session(user["id"], ttl_seconds=3600, path=db_path)
    raw_b = db.create_session(user["id"], ttl_seconds=3600, path=db_path)

    assert db.revoke_session(raw_a, path=db_path) is True
    assert db.revoke_session(raw_a, path=db_path) is False  # already gone
    assert db.validate_session(raw_a, path=db_path) is None
    assert db.validate_session(raw_b, path=db_path) is not None  # sibling survives


def test_revoke_all_for_user_scoped(db_path) -> None:
    alice = _make_user(db_path, email="alice@example.com")
    bob = _make_user(db_path, email="bob@example.com")

    alice_tokens = [db.create_session(alice["id"], 3600, path=db_path) for _ in range(3)]
    bob_token = db.create_session(bob["id"], 3600, path=db_path)

    assert db.revoke_all_for_user(alice["id"], path=db_path) == 3
    assert all(db.validate_session(t, path=db_path) is None for t in alice_tokens)
    assert db.validate_session(bob_token, path=db_path)["id"] == bob["id"]
    assert db.revoke_all_for_user(alice["id"], path=db_path) == 0  # nothing left


def test_foreign_key_blocks_session_for_unknown_user(db_path) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.create_session("no-such-user-id", ttl_seconds=60, path=db_path)


# --------------------------------------------------------------- settings ---

def test_settings_roundtrip_overwrite_and_missing(db_path) -> None:
    assert db.get_setting("agent.ui", path=db_path) is None
    assert db.get_setting("agent.ui", path=db_path, default={"x": 0}) == {"x": 0}

    db.set_setting("agent.ui", {"theme": "dark", "rows": 50}, path=db_path)
    assert db.get_setting("agent.ui", path=db_path) == {"theme": "dark", "rows": 50}

    db.set_setting("agent.ui", [1, 2, 3], path=db_path)  # overwrite with new shape
    assert db.get_setting("agent.ui", path=db_path) == [1, 2, 3]

    db.set_setting("flags.beta", True, path=db_path)  # independent key untouched
    assert db.get_setting("agent.ui", path=db_path) == [1, 2, 3]
    assert db.get_setting("flags.beta", path=db_path) is True

    # updated_at is refreshed on overwrite.
    with db.connect(db_path) as conn:
        row = conn.execute("SELECT updated_at FROM settings WHERE key = 'agent.ui'").fetchone()
    assert datetime.fromisoformat(row["updated_at"]) <= datetime.now(timezone.utc)


def test_default_env_path_end_to_end(tmp_path, monkeypatch) -> None:
    """The env-driven default path works without passing `path` explicitly."""
    # The legacy AXIOM_DB_PATH seam is what this covers, and AXIOM_DATABASE_URL
    # outranks it (conftest sets that), so clear the newer one first.
    monkeypatch.delenv("AXIOM_DATABASE_URL", raising=False)
    target = tmp_path / "axiom.db"
    monkeypatch.setenv("AXIOM_DB_PATH", str(target))

    db.init_db()  # uses default_db_path()
    user = db.create_user("envpath@example.com", auth.hash_password("pw"))
    raw = db.create_session(user["id"], ttl_seconds=60)
    assert target.exists()
    assert db.validate_session(raw)["email"] == "envpath@example.com"

    # Everything stays inside tmp_path: our db (+ WAL sidecars) plus the
    # agent-store dirs the suite-wide conftest isolation fixture creates here.
    siblings = {p.name for p in tmp_path.iterdir()}
    assert siblings <= {
        "axiom.db",
        "axiom.db-wal",
        "axiom.db-shm",
        "plans",
        "sessions",
        "learnings.json",
        # conftest's suite-wide redirect of the DEFAULT database lives in its own
        # directory, so a store path can never be mistaken for the app database.
        "app",
    }
