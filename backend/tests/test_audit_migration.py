"""Schema v12 (the audit ledger) — migration, idempotency, legacy preservation.

A pure unit test cannot tell whether `_MIGRATIONS[12]` works on a database that
actually holds data at v11. This one builds a genuine v11 database (running only
steps 2–11), inserts a plan and a session, then migrates through the normal
`init_db` path and asserts:

- the six audit tables exist and are ``STRICT``;
- the additive columns landed on ``plans`` / ``agent_sessions``;
- **rows written before the migration survive intact** — the whole point of an
  add-only, never-edit-a-shipped-migration rule;
- re-running is a no-op (idempotent), because `init_schema` runs on every fresh
  database and a botched re-run would brick a deployment;
- the ledger is usable on the migrated file.
"""

from __future__ import annotations

from app.audit.store import AuditStore
from app.core import db

AUDIT_TABLES = (
    "audit_llm_calls",
    "audit_http",
    "audit_decisions",
    "audit_exports",
    "prompt_templates",
    "prompt_versions",
)

#: Columns v12 adds to pre-existing tables (research reproducibility).
REPRO_COLUMNS = ("app_version", "git_sha", "prompt_bundle")

#: Columns the audit work adds to `agent_sessions` for the scheduler fix.
SESSION_EXTRA_COLUMNS = ("last_run_at", "last_run_provider")


def _seed_v11(target) -> None:
    """Create a database exactly as version 11 left it, with one row of each kind."""
    with db.connect(target) as conn:
        db.apply_statements(conn, db._SCHEMA_VERSION_SQL)
        for name in db._TABLE_DEFS:
            conn.execute(db.create_table_sql(name))
        for version in range(2, 12):
            db._MIGRATIONS[version](conn)
            db.set_schema_version(conn, version)
        conn.execute(
            "INSERT INTO plans (id, seq, updated_at, ts, date, kind, title, symbol, "
            "session_id, n_ideas, report_preview, latest_evaluation, doc) "
            "VALUES ('p1', 1, 1.0, 1.0, '2026-01-01', 'morning', 'Legacy plan', 'SPY', "
            "'', 0, 'preview', '', '{}')"
        )
        conn.execute(
            "INSERT INTO agent_sessions (id, seq, created_at, updated_at, status, kind, "
            "title, report) VALUES ('s1', 1, 1.0, 1.0, 'done', 'research', "
            "'Legacy session', 'the report')"
        )


def test_v11_database_has_no_audit_tables_yet(tmp_path):
    """Control: proves the fixture really is a pre-audit database."""
    target = tmp_path / "axiom.db"
    _seed_v11(target)
    with db.connect(target) as conn:
        assert db.get_schema_version(conn) == 11
        for table in AUDIT_TABLES:
            assert not db.table_exists(conn, table)


def test_migration_to_v12_adds_every_audit_table_strict(tmp_path):
    """The v11 -> v12 step, asserted independently of the current head version.

    This used to assert ``== 12`` and broke the moment v13 added the econ tables. The
    migration being tested is v12, so it is pinned to the first version at which the
    audit tables exist -- ``>= 12`` -- rather than to whatever the head happens to be.
    """
    target = tmp_path / "axiom.db"
    _seed_v11(target)
    db.init_db(target)
    with db.connect(target) as conn:
        assert db.get_schema_version(conn) >= 12
        for table in AUDIT_TABLES:
            assert db.table_exists(conn, table), f"{table} was not created"
            assert db.table_is_strict(conn, table), f"{table} is not STRICT"


def test_migration_adds_the_reproducibility_columns(tmp_path):
    target = tmp_path / "axiom.db"
    _seed_v11(target)
    db.init_db(target)
    with db.connect(target) as conn:
        plan_cols = db.table_columns(conn, "plans")
        session_cols = db.table_columns(conn, "agent_sessions")
    for column in REPRO_COLUMNS:
        assert column in plan_cols, f"plans.{column} missing"
        assert column in session_cols, f"agent_sessions.{column} missing"
    for column in SESSION_EXTRA_COLUMNS:
        assert column in session_cols, f"agent_sessions.{column} missing"


def test_rows_written_before_the_migration_survive_it(tmp_path):
    """An add-only migration must not disturb (or drop) existing research."""
    target = tmp_path / "axiom.db"
    _seed_v11(target)
    db.init_db(target)
    with db.connect(target) as conn:
        plan = conn.execute(
            "SELECT title, symbol, app_version, git_sha, prompt_bundle "
            "FROM plans WHERE id = 'p1'"
        ).fetchone()
        session = conn.execute(
            "SELECT title, report, app_version, last_run_at, last_run_provider "
            "FROM agent_sessions WHERE id = 's1'"
        ).fetchone()
    # the original content is untouched...
    assert plan["title"] == "Legacy plan"
    assert plan["symbol"] == "SPY"
    assert session["title"] == "Legacy session"
    assert session["report"] == "the report"
    # ...and the new columns default to a truthful "not recorded".
    assert plan["app_version"] == "" and plan["git_sha"] == ""
    assert plan["prompt_bundle"] == ""
    assert session["app_version"] == ""
    assert session["last_run_at"] == 0.0
    assert session["last_run_provider"] == ""


def test_migration_is_idempotent(tmp_path):
    """`init_schema` runs on every fresh database; a re-run must be a no-op."""
    target = tmp_path / "axiom.db"
    _seed_v11(target)
    db.init_db(target)
    db.init_db(target)  # twice more: the ALTERs must be guarded
    db.init_db(target)
    with db.connect(target) as conn:
        assert db.get_schema_version(conn) >= 12
        assert db.get_schema_version(conn) == db.CURRENT_SCHEMA_VERSION
        for table in AUDIT_TABLES:
            assert db.table_exists(conn, table)
        # The guard is what makes this safe; prove the columns are singular.
        cols = [c for c in db.table_columns(conn, "plans") if c == "app_version"]
        assert cols == ["app_version"]


def test_the_ledger_is_usable_immediately_after_migration(tmp_path):
    target = tmp_path / "axiom.db"
    _seed_v11(target)
    db.init_db(target)
    store = AuditStore(db_path=target)
    call_id = store.record_llm_call(model="m", status=200, ts=1.0)
    assert call_id
    assert store.get_call(call_id)["model"] == "m"
    assert store.counts()["audit_llm_calls"] == 1


def test_a_fresh_database_lands_on_the_head_version_in_one_step(tmp_path):
    """No pre-existing file: `init_schema` must reach v12 from zero."""
    target = tmp_path / "fresh.db"
    db.init_db(target)
    with db.connect(target) as conn:
        assert db.get_schema_version(conn) >= 12
        for table in AUDIT_TABLES:
            assert db.table_exists(conn, table)


def test_the_git_sha_helper_never_raises_outside_a_repo(tmp_path):
    """A published artifact records a commit; collecting it must always be safe."""
    from app.audit.provenance import app_version, git_sha

    assert isinstance(app_version(), str) and app_version()
    sha = git_sha()
    assert isinstance(sha, str)  # '' when unavailable is fine, an exception is not


def test_audit_state_defaults_to_the_repo_root_data_cache():
    """The ledger's files must sit beside the database, not under `backend/`.

    `app/core/db.DEFAULT_DB_PATH` is the repo-root `data_cache/axiom.db` — the tree
    the app treats as its store of record. The JSONL survival copy and the export
    bundles belong in the same tree; splitting them across `backend/data_cache/`
    puts half the record somewhere nobody looks, outside the durability story the
    database sits in.

    This pins a real off-by-one: `parents[2]` from `backend/app/audit/<file>.py` is
    `backend/`, so the repo root is `parents[3]`.
    """
    from app.audit.exporter import DEFAULT_EXPORT_DIR
    from app.audit.store import DEFAULT_RAW_DIR

    repo_cache = db.DEFAULT_DB_PATH.parent
    assert DEFAULT_RAW_DIR.parent == repo_cache, (
        f"audit JSONL mirror is at {DEFAULT_RAW_DIR}, expected it under {repo_cache}"
    )
    assert DEFAULT_EXPORT_DIR.parent == repo_cache, (
        f"audit bundles go to {DEFAULT_EXPORT_DIR}, expected them under {repo_cache}"
    )
    # ...and specifically NOT under backend/
    backend_cache = repo_cache.parent / "backend" / "data_cache"
    assert backend_cache not in DEFAULT_RAW_DIR.parents
    assert backend_cache not in DEFAULT_EXPORT_DIR.parents
