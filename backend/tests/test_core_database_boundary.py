"""Core must leave the separate publishing and reader schemas alone."""

import sqlite3
from contextlib import closing

import pytest

from app.core import db


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ("publications", "Use a separate Core database"),
        ("reader_schema_version", "desk service requires its own database"),
    ],
)
def test_core_checks_database_ownership_before_initializing_schema(table, message):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY) STRICT")
        conn.execute(f"INSERT INTO {table} (id) VALUES (42)")
        baseline = conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()

        with pytest.raises(RuntimeError, match=message):
            db.init_schema(conn)

        assert conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall() == baseline
        assert conn.execute(f"SELECT id FROM {table}").fetchall() == [(42,)]
