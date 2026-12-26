"""Schema v15 preflight: the harness tables and columns exist, and the step is idempotent.

The preflight matters more than usual here because three later phases write to these
objects: a missing column would surface as a silent `doc`-only write (the bug that
dropped `owner_user`, and the one that dropped `context_window` on every settings save),
and a missing table as a crash on the first skill or job.
"""

from __future__ import annotations

import pytest

from app.core import db


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "axiom.db"


def test_migrate_is_idempotent_at_the_current_version(db_path):
    with db.connect(db_path) as conn:
        db.init_schema(conn)
        # The harness arrived in v15; later migrations (v16 data telemetry) must not
        # unbind this test from CURRENT_SCHEMA_VERSION.
        assert db.get_schema_version(conn) == db.CURRENT_SCHEMA_VERSION
        assert db.get_schema_version(conn) >= 15
        before = db.get_schema_version(conn)
        assert db.migrate(conn) == before
        assert db.get_schema_version(conn) == before


def test_the_four_harness_tables_exist_and_are_strict(db_path):
    with db.connect(db_path) as conn:
        db.init_schema(conn)
        for table in ("skills", "skill_versions", "cron_jobs", "cron_runs"):
            assert db.table_exists(conn, table), table
            assert db.table_is_strict(conn, table), f"{table} is not STRICT"


def test_the_session_columns_exist(db_path):
    with db.connect(db_path) as conn:
        db.init_schema(conn)
        present = db.table_columns(conn, "agent_sessions")
        for column in (
            "last_error",
            "last_error_at",
            "active_skills",
            "skill_set_hash",
            "run_lease",
        ):
            assert column in present, column


def test_a_session_round_trips_the_new_columns(tmp_path):
    """The store, not just the DDL: a value set on the document must reach the column."""
    from app.agent.store import SessionStore

    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    store.set_status(sid, "error", error="redis unavailable")
    with store._open() as conn:
        row = conn.execute(
            "SELECT last_error, last_error_at FROM agent_sessions WHERE id = :id", {"id": sid}
        ).fetchone()
    assert row["last_error"] == "redis unavailable"
    assert row["last_error_at"] > 0


def test_jobs_accept_the_columns_a_job_store_will_bind(db_path):
    """A smoke test that every column the job store writes exists with a sane default."""
    with db.connect(db_path) as conn:
        db.init_schema(conn)
        conn.execute(
            "INSERT INTO cron_jobs (id, seq, name, next_run_at) VALUES (:id, 1, :name, 0)",
            {"id": "job_1", "name": "Morning brief"},
        )
        row = conn.execute("SELECT * FROM cron_jobs WHERE id='job_1'").fetchone()
        assert row["schedule_kind"] == "interval"
        assert row["job_kind"] == "report"
        assert row["enabled"] == 1
        assert row["deleted_at"] == 0
        assert row["tool_allowlist"] == "[]"
