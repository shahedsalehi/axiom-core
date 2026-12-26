"""Portability + integrity guarantees of the SQLite layer (app.core.db).

These tests pin the standards future stores must be able to rely on:

- the ``AXIOM_DATABASE_URL`` seam and its precedence over the legacy
  ``AXIOM_DB_PATH``, plus an actionable error for an unimplemented backend;
- ``STRICT`` tables, so column types are enforced the way Postgres would
  enforce them rather than through SQLite's permissive dynamic typing;
- the named-parameter convention and its ``adapt_sql`` translation;
- the v2 migration that upgrades a pre-STRICT v1 database in place;
- one-time legacy JSON imports, which must never double-import.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from app.core import db


@pytest.fixture()
def db_path(tmp_path):
    """A fresh per-test database file with the schema initialized."""
    path = tmp_path / "test.db"
    db.init_db(path)
    return path


@pytest.fixture(autouse=True)
def _clean_db_env(monkeypatch):
    """Neither DB env var leaks in from the developer's shell."""
    monkeypatch.delenv("AXIOM_DATABASE_URL", raising=False)
    monkeypatch.delenv("AXIOM_DB_PATH", raising=False)


# ------------------------------------------------------------ url parsing ---

def test_parse_database_url_absolute_path() -> None:
    target = db.parse_database_url("sqlite:///D:/data/axiom.db")
    assert target.scheme == "sqlite"
    assert str(target.path).replace("\\", "/") == "D:/data/axiom.db"


def test_parse_database_url_relative_and_bare_path(tmp_path) -> None:
    assert db.parse_database_url("sqlite://cache/axiom.db").path.name == "axiom.db"
    # A bare filesystem path is the legacy AXIOM_DB_PATH convention.
    bare = db.parse_database_url(str(tmp_path / "plain.db"))
    assert bare.scheme == "sqlite"
    assert bare.path == tmp_path / "plain.db"


def test_parse_database_url_rejects_unimplemented_backend() -> None:
    with pytest.raises(db.UnsupportedDatabaseError) as excinfo:
        db.parse_database_url("postgresql://user:pw@host:5432/axiom")
    # The message must tell a future maintainer exactly what to implement.
    message = str(excinfo.value)
    assert "postgresql" in message
    assert "adapt_sql" in message and "pyproject.toml" in message
    assert excinfo.value.scheme == "postgresql"


def test_parse_database_url_rejects_in_memory() -> None:
    # connect() opens a fresh connection per operation; :memory: would silently
    # hand every caller a different empty database.
    with pytest.raises(ValueError, match="in-memory"):
        db.parse_database_url("sqlite:///:memory:")


def test_parse_database_url_rejects_empty() -> None:
    with pytest.raises(ValueError, match="empty"):
        db.parse_database_url("   ")


def test_database_url_wins_over_legacy_path(tmp_path, monkeypatch) -> None:
    url_db = tmp_path / "from_url.db"
    legacy_db = tmp_path / "from_path.db"
    monkeypatch.setenv("AXIOM_DB_PATH", str(legacy_db))
    monkeypatch.setenv("AXIOM_DATABASE_URL", f"sqlite:///{url_db.as_posix()}")

    assert db.default_db_path() == url_db


def test_legacy_path_still_honoured_without_url(tmp_path, monkeypatch) -> None:
    legacy_db = tmp_path / "legacy.db"
    monkeypatch.setenv("AXIOM_DB_PATH", str(legacy_db))
    assert db.default_db_path() == legacy_db


def test_default_target_is_data_cache_axiom_db(monkeypatch) -> None:
    resolved = db.default_db_path()
    assert resolved.name == "axiom.db"
    assert resolved.parent.name == "data_cache"


def test_describe_never_leaks_credentials() -> None:
    target = db.database_target("sqlite:///D:/data/axiom.db")
    assert "sqlite" in target.describe()
    # Non-sqlite targets are described without echoing the URL.
    assert db.DatabaseTarget("postgresql", None).describe() == "postgresql:<unconfigured>"


def test_explicit_path_argument_beats_env(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AXIOM_DATABASE_URL", "sqlite:///should-not-win.db")
    explicit = tmp_path / "explicit.db"
    assert db.database_target(explicit).path == explicit
    db.init_db(explicit)
    assert explicit.exists()


# -------------------------------------------------------- portable SQL glue ---

def test_adapt_sql_is_identity_for_sqlite() -> None:
    sql = "SELECT * FROM experiments WHERE source = :source"
    assert db.adapt_sql(sql) == sql


def test_adapt_sql_translates_for_postgres() -> None:
    sql = "SELECT * FROM t WHERE a = :a AND b = :b"
    assert db.adapt_sql(sql, "postgresql") == "SELECT * FROM t WHERE a = %(a)s AND b = %(b)s"


def test_adapt_sql_leaves_postgres_casts_alone() -> None:
    sql = "SELECT created_at::timestamp FROM t WHERE id = :id"
    assert db.adapt_sql(sql, "postgresql") == (
        "SELECT created_at::timestamp FROM t WHERE id = %(id)s"
    )


def test_split_statements_ignores_blank_fragments() -> None:
    assert db.split_statements("CREATE TABLE a (x TEXT);\n\n; CREATE INDEX i ON a (x);") == [
        "CREATE TABLE a (x TEXT)",
        "CREATE INDEX i ON a (x)",
    ]


def test_adapt_sql_translation_round_trips_through_sqlite(db_path) -> None:
    """A statement written to the standard runs unchanged on SQLite."""
    with db.connect(db_path) as conn:
        db.set_setting("portable.check", {"n": 1}, path=db_path)
        row = conn.execute(
            db.adapt_sql("SELECT value FROM settings WHERE key = :key"),
            {"key": "portable.check"},
        ).fetchone()
    assert json.loads(row["value"]) == {"n": 1}


# --------------------------------------------------------------- STRICT ----

def test_base_tables_are_strict(db_path) -> None:
    with db.connect(db_path) as conn:
        for name in ("users", "sessions", "settings", "experiments", "legacy_imports"):
            assert db.table_is_strict(conn, name), f"{name} is not STRICT"


def test_strict_rejects_a_wrong_typed_value(db_path) -> None:
    """The point of STRICT: a type error at write time, not silent coercion."""
    with db.connect(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO schema_version (version, applied_at) VALUES (:v, :a)",
                {"v": "not-a-number", "a": "2026-01-01T00:00:00+00:00"},
            )


def test_migration_rebuilds_a_v1_database_as_strict(tmp_path) -> None:
    """A database created before STRICT must be upgraded in place, keeping rows."""
    path = tmp_path / "v1.db"
    with db.connect(path) as conn:
        # A faithful v1 schema: identical columns, no STRICT.
        conn.execute(
            "CREATE TABLE users ("
            "id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, display_name TEXT,"
            "password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'owner',"
            "created_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE sessions (token_hash TEXT PRIMARY KEY,"
            "user_id TEXT NOT NULL REFERENCES users(id), created_at TEXT NOT NULL,"
            "expires_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL)"
        )
        db.set_schema_version(conn, 1)
        conn.execute(
            "INSERT INTO users VALUES ('u1','a@b.c','A','scrypt$x','owner','2026-01-01T00:00:00+00:00')"
        )
        assert not db.table_is_strict(conn, "users")

    db.init_db(path)

    with db.connect(path) as conn:
        assert db.table_is_strict(conn, "users")
        assert db.table_is_strict(conn, "settings")
        assert db.get_schema_version(conn) == db.CURRENT_SCHEMA_VERSION
        kept = conn.execute("SELECT email FROM users WHERE id = 'u1'").fetchone()
    assert kept["email"] == "a@b.c"  # the row survived the rebuild


def test_wal_and_foreign_keys_still_enabled(db_path) -> None:
    with db.connect(db_path) as conn:
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


# -------------------------------------------------------- legacy imports ----

def _legacy_payload() -> list[dict]:
    return [
        {
            "id": "aaa111",
            "ts": 2000.0,
            "session_id": "s1",
            "source": "agent",
            "tool": "backtest",
            "symbol": "SPY",
            "strategy": "sma_cross",
            "strategy_params": {"fast": 20},
            "args": {"symbol": "SPY"},
            "metrics": {"sharpe": 1.5, "num_trades": 30, "total_return": 0.4},
        },
        {
            "id": "bbb222",
            "ts": 1000.0,
            "session_id": "s1",
            "source": "agent",
            "tool": "backtest",
            "symbol": "QQQ",
            "strategy": "ema_cross",
            "strategy_params": {},
            "args": {},
            "metrics": {"sharpe": 0.5, "num_trades": 10},
        },
    ]


def test_legacy_json_imported_once(tmp_path) -> None:
    from app.agent.experiments import ExperimentStore

    legacy = tmp_path / "experiments.json"
    legacy.write_text(json.dumps(_legacy_payload()), encoding="utf-8")
    database = tmp_path / "axiom.db"

    store = ExperimentStore(db_path=database, legacy_path=legacy)
    rows = store.list()
    assert {r["id"] for r in rows} == {"aaa111", "bbb222"}
    # Newest-first, exactly like the JSON array it replaced.
    assert [r["id"] for r in rows] == ["aaa111", "bbb222"]
    assert rows[0]["metrics"]["sharpe"] == 1.5
    assert rows[0]["strategy_params"] == {"fast": 20}

    # A second store instance must not import the same file again.
    again = ExperimentStore(db_path=database, legacy_path=legacy)
    assert len(again.list()) == 2


def test_legacy_import_is_recorded_in_ledger(tmp_path) -> None:
    from app.agent.experiments import ExperimentStore

    legacy = tmp_path / "experiments.json"
    legacy.write_text(json.dumps(_legacy_payload()), encoding="utf-8")
    database = tmp_path / "axiom.db"

    ExperimentStore(db_path=database, legacy_path=legacy).list()

    with db.connect(database) as conn:
        row = conn.execute("SELECT key, rows FROM legacy_imports").fetchone()
    assert row["rows"] == 2
    assert row["key"].startswith("experiments:")


def test_corrupt_legacy_file_does_not_break_the_store(tmp_path) -> None:
    from app.agent.experiments import ExperimentStore

    legacy = tmp_path / "experiments.json"
    legacy.write_text("{ not json", encoding="utf-8")

    store = ExperimentStore(db_path=tmp_path / "axiom.db", legacy_path=legacy)
    assert store.list() == []  # degrades to empty, never raises
    assert store.record(
        "backtest", {"symbol": "SPY"}, {"metrics": {"sharpe": 1.0, "num_trades": 9}}
    )


def test_store_without_legacy_path_imports_nothing(tmp_path) -> None:
    """An explicitly isolated store stays empty (tests rely on this)."""
    from app.agent.experiments import ExperimentStore

    store = ExperimentStore(db_path=tmp_path / "axiom.db")
    assert store.legacy_path is None
    assert store.list() == []


# ------------------------------------------------------------- insert_many ---

def test_insert_many_chunks_large_batches(tmp_path) -> None:
    path = tmp_path / "many.db"
    db.init_db(path)
    rows = [
        {"id": f"id{i:04d}", "seq": i, "ts": float(i), "tool": "backtest"}
        for i in range(1200)
    ]
    with db.connect(path) as conn:
        assert db.insert_many(conn, "experiments", rows, chunk=500) == 1200
        count = conn.execute("SELECT COUNT(*) AS c FROM experiments").fetchone()["c"]
    assert count == 1200


# ------------------------------------------------- agent session schema ----

def test_agent_session_tables_exist_and_are_strict(db_path) -> None:
    """The agent store's tables, kept distinct from the auth ``sessions`` table."""
    with db.connect(db_path) as conn:
        for name in ("agent_sessions", "agent_session_events", "agent_session_steps"):
            assert db.table_exists(conn, name), f"{name} is missing"
            assert db.table_is_strict(conn, name), f"{name} is not STRICT"


def test_auth_sessions_table_is_not_repurposed(db_path) -> None:
    """``sessions`` holds auth/login state; the agent store must not reuse it."""
    with db.connect(db_path) as conn:
        columns = {
            row["name"]
            for row in conn.execute("SELECT name FROM pragma_table_info('sessions')")
        }
    assert columns == {"token_hash", "user_id", "created_at", "expires_at"}


def test_agent_session_children_cascade_on_delete(db_path) -> None:
    """A deleted session must not leave orphaned events/steps behind.

    `db.connect()` enables `PRAGMA foreign_keys=ON` per connection, which is what
    makes the ON DELETE CASCADE on the child tables actually fire.
    """
    with db.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO agent_sessions (id, seq, created_at, updated_at) "
            "VALUES (:id, 1, 1.0, 1.0)",
            {"id": "s-cascade"},
        )
        for table, extra in (
            ("agent_session_events", {"type": "note", "message": "hi"}),
            ("agent_session_steps", {"step_id": "st1", "tool": "backtest"}),
        ):
            conn.execute(
                f"INSERT INTO {table} (session_id, seq, ts, "
                + ", ".join(extra)
                + ") VALUES (:sid, 1, 1.0, "
                + ", ".join(f":{k}" for k in extra)
                + ")",
                {"sid": "s-cascade", **extra},
            )
        conn.execute("DELETE FROM agent_sessions WHERE id = :id", {"id": "s-cascade"})
        for table in ("agent_session_events", "agent_session_steps"):
            remaining = conn.execute(
                f"SELECT COUNT(*) AS c FROM {table} WHERE session_id = :sid",
                {"sid": "s-cascade"},
            ).fetchone()["c"]
            assert remaining == 0, f"{table} kept orphaned rows"


def test_insert_many_with_no_rows_is_a_noop(db_path) -> None:
    with db.connect(db_path) as conn:
        assert db.insert_many(conn, "experiments", []) == 0


# ------------------------------------------------------- concurrent writes ---

def test_concurrent_records_do_not_lose_rows(tmp_path) -> None:
    """The correctness claim behind the migration.

    The JSON version rewrote one whole array per insert, so two writers could
    read the same snapshot and the second would silently discard the first's
    row. Each record() now runs inside a single transaction, so parallel
    recorders must all land.
    """
    import threading

    from app.agent.experiments import ExperimentStore

    store = ExperimentStore(db_path=tmp_path / "axiom.db")
    store.record("backtest", {"symbol": "WARM"}, {"metrics": {"sharpe": 1.0, "num_trades": 10}})

    threads, per_thread = 4, 25
    errors: list[str] = []

    def worker(tag: int) -> None:
        for i in range(per_thread):
            try:
                store.record(
                    "backtest",
                    {"symbol": f"S{tag}"},
                    {"metrics": {"sharpe": float(i), "num_trades": 10}},
                )
            except Exception as exc:  # noqa: BLE001 - recorded and asserted below
                errors.append(f"{type(exc).__name__}: {exc}")

    workers = [threading.Thread(target=worker, args=(tag,)) for tag in range(threads)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()

    assert errors == []
    assert len(store.list(limit=10_000)) == threads * per_thread + 1
    # Every row also got a distinct sequence number (no MAX(seq) race).
    with db.connect(tmp_path / "axiom.db") as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COUNT(DISTINCT seq) AS distinct_seq FROM experiments"
        ).fetchone()
    assert row["n"] == row["distinct_seq"]


# ------------------------------------------------ research session store ----

def test_session_summary_key_set_is_pinned(tmp_path) -> None:
    """The session list row IS the HTTP contract.

    The JSON store returned a flat dict (``title``/``report_preview`` at the top
    level, no nested ``brief``), and the frontend reads those keys directly — so
    the SQLite version must project exactly the same set. A silent shape change
    here breaks the Sessions page without failing any behaviour test.
    """
    from app.agent.store import SessionStore

    # An explicit root isolates the store (and imports no legacy JSON docs).
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create(
        {"title": "shape", "objective": "obj", "symbols": ["SPY"], "strategies": ["sma"]}
    )
    row = next(s for s in store.list() if s["id"] == sid)

    assert set(row) == {
        "id",
        "status",
        "created_at",
        "updated_at",
        "title",
        "objective",
        "symbols",
        "strategies",
        "runs",
        "report_preview",
        "plan_id",
        "schedule",
        "provider",
        "kind",
        "parent",
        # v15 (P0), additive: the durable reason a run failed, when, and which
        # skills were in force. The Sessions page reads these, so they belong in
        # the pinned contract rather than being discovered by a broken render.
        "last_error",
        "last_error_at",
        "active_skills",
    }
    assert row["title"] == "shape"
    assert row["objective"] == "obj"
    assert row["report_preview"] == ""  # summary carries the preview, not the report
    assert "brief" not in row and "report" not in row


def test_concurrent_session_appends_keep_every_event(tmp_path) -> None:
    """The correctness claim for the session store.

    The JSON version rewrote the whole document per append, so two writers could
    read the same snapshot and the second silently dropped the first's event.
    Appends are now single INSERTs inside one transaction, so all of them land.
    """
    import threading

    from app.agent.store import SessionStore

    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "concurrent"})

    threads, per_thread = 4, 25  # well under the store's 400-event prune threshold
    errors: list[str] = []

    def worker(tag: int) -> None:
        for i in range(per_thread):
            try:
                store.append_event(sid, "note", f"t{tag}-{i}")
            except Exception as exc:  # noqa: BLE001 - recorded and asserted below
                errors.append(f"{type(exc).__name__}: {exc}")

    workers = [threading.Thread(target=worker, args=(tag,)) for tag in range(threads)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()

    assert errors == []
    events = store.get_events(sid)
    messages = [e.get("message") for e in events]
    assert len(events) == threads * per_thread
    assert len(set(messages)) == len(messages)  # none overwritten
    # Child rows carry their own sequence numbers, scoped per session.
    with db.connect(tmp_path / "axiom.db") as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COUNT(DISTINCT seq) AS distinct_seq "
            "FROM agent_session_events WHERE session_id = :sid",
            {"sid": sid},
        ).fetchone()
    assert row["n"] == row["distinct_seq"] == threads * per_thread
