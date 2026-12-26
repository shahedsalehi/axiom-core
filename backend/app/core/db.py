"""Application database layer (SQLite): schema, migrations, connections.

The single owner of schema, migrations and connection handling for the app's
**transactional** state — users, sessions, settings and the migrated JSON
stores (experiments, research sessions). Analytical scans over the parquet bar
cache live in
:mod:`app.core.analytics_db` (DuckDB, read-only): that module never writes, and
this one never runs analytical scans.

Design rules (mirrored in ``AGENTS.md`` → "Persistence"):

    - **One connection per operation**: every helper opens, uses and closes its
      own connection via the :func:`connect` context manager. SQLite handles
      cross-process/thread safety through WAL mode; we never share a
      connection object.
    - **This module is the only engine-aware place.** Statements everywhere
      else are engine-neutral SQL using named parameters (``:name``), which
      :func:`adapt_sql` rewrites for the active backend. Adding Postgres means
      a branch in :func:`connect`, a rule in :func:`adapt_sql` and a driver —
      the store modules do not change.
    - **STRICT tables**: every table is declared ``STRICT`` so column types are
      enforced the way Postgres would enforce them, instead of relying on
      SQLite's permissive dynamic typing.
    - **Default target** resolves ``AXIOM_DATABASE_URL`` first, then the legacy
      ``AXIOM_DB_PATH``, then ``<repo root>/data_cache/axiom.db``.
    - **Schema evolution** is tracked in a ``schema_version`` table via
      :data:`CURRENT_SCHEMA_VERSION` plus ordered steps in :data:`_MIGRATIONS`.
      New tables/columns arrive through a migration; a shipped migration is
      never edited.
    - **One-time legacy imports** are recorded in ``legacy_imports`` so a JSON
      store is imported into a given database exactly once.

Usage:
    from app.core import db
    db.init_db()                       # create tables at startup
    user = db.create_user("a@b.c", db_password_hash)
    raw = db.create_session(user["id"], ttl_seconds=3600)
    who = db.validate_session(raw)     # user dict or None
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.core import auth
from app.core.config import load_settings

log = logging.getLogger("axiom.core.db")

CURRENT_SCHEMA_VERSION = 54

DEFAULT_DB_PATH = Path(__file__).resolve().parents[3] / "data_cache" / "axiom.db"

SQLITE_SCHEME = "sqlite"
SUPPORTED_SCHEMES = (SQLITE_SCHEME,)


class UnsupportedDatabaseError(RuntimeError):
    """``AXIOM_DATABASE_URL`` names a backend this build does not implement."""

    def __init__(self, scheme: str) -> None:
        super().__init__(
            f"database backend {scheme!r} is not implemented; this build ships SQLite only. "
            "To add one: branch in app/core/db.py::connect(), translate named parameters in "
            "adapt_sql(), add the driver to pyproject.toml, then run the same migrations. "
            "The stores themselves need no changes (see AGENTS.md > Persistence)."
        )
        self.scheme = scheme


@dataclass(frozen=True)
class DatabaseTarget:
    """Resolved database location: a driver scheme plus its SQLite file path."""

    scheme: str = SQLITE_SCHEME
    path: Path | None = None

    def describe(self) -> str:
        """Log-safe description (never contains credentials)."""
        if self.scheme == SQLITE_SCHEME:
            return f"sqlite:{self.path}"
        return f"{self.scheme}:<unconfigured>"


# ------------------------------------------------------------ table schema ---
#
# DDL lives here and only here: this module owns the schema. The bodies below
# are plain column definitions (one per line, name first) because
# _rebuild_as_strict() derives the column list from them.

_TABLE_DEFS: dict[str, str] = {
    "users": """
    id            TEXT PRIMARY KEY,
    email         TEXT UNIQUE NOT NULL,
    display_name  TEXT,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'owner',
    created_at    TEXT NOT NULL
""",
    "sessions": """
    token_hash TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
""",
    "settings": """
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT NOT NULL
""",
}

_USER_COLUMNS = (
    "id, username, email, display_name, password_hash, role, disabled, "
    "must_change_password, created_at, updated_at, last_login_at"
)

_SCHEMA_VERSION_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version    INTEGER NOT NULL,
    applied_at TEXT NOT NULL
) STRICT
"""

# The fixed metric set an experiment row can carry. These are real columns (not
# a JSON blob) so they can be indexed, ordered and aggregated in portable SQL.
METRIC_COLUMNS: tuple[str, ...] = (
    "total_return",
    "cagr",
    "sharpe",
    "sortino",
    "calmar",
    "annual_vol",
    "max_drawdown",
    "win_rate",
    "num_trades",
    "profit_factor",
    "expectancy",
)

_METRIC_DEFS = ",\n".join(f"    {name} REAL" for name in METRIC_COLUMNS)

_EXPERIMENTS_SQL = f"""
CREATE TABLE IF NOT EXISTS experiments (
    id              TEXT PRIMARY KEY,
    seq             INTEGER NOT NULL,
    ts              REAL NOT NULL,
    session_id      TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT 'agent',
    tool            TEXT NOT NULL,
    symbol          TEXT NOT NULL DEFAULT '',
    strategy        TEXT NOT NULL DEFAULT '',
    strategy_params TEXT NOT NULL DEFAULT '{{}}',
    args            TEXT NOT NULL DEFAULT '{{}}',
{_METRIC_DEFS}
) STRICT;
CREATE INDEX IF NOT EXISTS idx_experiments_ts ON experiments (ts DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_experiments_source_ts ON experiments (source, ts DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_experiments_symbol ON experiments (symbol);
CREATE INDEX IF NOT EXISTS idx_experiments_strategy ON experiments (strategy);
CREATE INDEX IF NOT EXISTS idx_experiments_session ON experiments (session_id);
CREATE TABLE IF NOT EXISTS legacy_imports (
    key         TEXT PRIMARY KEY,
    imported_at TEXT NOT NULL,
    rows        INTEGER NOT NULL
) STRICT;
"""

# Research sessions (``app.agent.store``) are a *hybrid* store: the handful of
# fields ``list()``/``summary()`` filter, sort and project on are real columns,
# while the bulky remainder of the document (report, tool_calls, replay, panel,
# provenance, …) stays in a JSON ``doc`` column. The event log and the tool-step
# log are append-only child tables, so recording an event no longer rewrites the
# whole document.
#
# ``sessions`` above is the *auth/login* session table and is unrelated: every
# table here carries the ``agent_`` prefix and a foreign key to ``agent_sessions``.
_AGENT_SESSIONS_SQL = """
CREATE TABLE IF NOT EXISTS agent_sessions (
    id             TEXT PRIMARY KEY,
    seq            INTEGER NOT NULL,
    created_at     REAL NOT NULL DEFAULT 0,
    updated_at     REAL NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'queued',
    kind           TEXT NOT NULL DEFAULT 'research',
    parent         TEXT NOT NULL DEFAULT '',
    provider       TEXT NOT NULL DEFAULT '',
    plan_id        TEXT NOT NULL DEFAULT '',
    runs           INTEGER NOT NULL DEFAULT 0,
    title          TEXT NOT NULL DEFAULT '',
    objective      TEXT NOT NULL DEFAULT '',
    symbols        TEXT NOT NULL DEFAULT '[]',
    strategies     TEXT NOT NULL DEFAULT '[]',
    schedule       TEXT NOT NULL DEFAULT '{}',
    report_preview TEXT NOT NULL DEFAULT '',
    doc            TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_agent_sessions_updated
    ON agent_sessions (updated_at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_agent_sessions_status ON agent_sessions (status);
CREATE INDEX IF NOT EXISTS idx_agent_sessions_kind ON agent_sessions (kind);

CREATE TABLE IF NOT EXISTS agent_session_events (
    session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
    seq        INTEGER NOT NULL,
    ts         REAL NOT NULL DEFAULT 0,
    type       TEXT NOT NULL DEFAULT '',
    message    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (session_id, seq)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_agent_session_events_session
    ON agent_session_events (session_id, seq);

CREATE TABLE IF NOT EXISTS agent_session_steps (
    session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
    seq        INTEGER NOT NULL,
    step_id    TEXT NOT NULL DEFAULT '',
    ts         REAL NOT NULL DEFAULT 0,
    tool       TEXT NOT NULL DEFAULT '',
    payload    TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (session_id, seq)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_agent_session_steps_session
    ON agent_session_steps (session_id, seq);
"""


# Research plans (``app.agent.plan``) are the same *hybrid* shape as the session
# store: every scalar ``list()`` sorts or projects on is a real column, so
# listing a plan never reads the ~30 KB report blob, while the bulky remainder
# (report, market_report, trade_plan, evaluations, research_ids, evidence_*,
# lint, critique, outcomes, …) stays in the ``doc`` JSON column.
#
# ``updated_at`` replaces the old "newest file mtime first" ordering and every
# write refreshes it; ``seq`` is the deterministic tiebreak for rows sharing an
# ``updated_at`` (and doubles as the optimistic-concurrency version token the
# store's ``update()`` compares against).
_PLANS_SQL = """
CREATE TABLE IF NOT EXISTS plans (
    id                TEXT PRIMARY KEY,
    seq               INTEGER NOT NULL,
    updated_at        REAL NOT NULL DEFAULT 0,
    ts                REAL NOT NULL DEFAULT 0,
    date              TEXT NOT NULL DEFAULT '',
    kind              TEXT NOT NULL DEFAULT 'manual',
    title             TEXT NOT NULL DEFAULT '',
    symbol            TEXT NOT NULL DEFAULT '',
    session_id        TEXT NOT NULL DEFAULT '',
    run_started_at    REAL,
    run_finished_at   REAL,
    n_ideas           INTEGER NOT NULL DEFAULT 0,
    report_preview    TEXT NOT NULL DEFAULT '',
    latest_evaluation TEXT NOT NULL DEFAULT '',
    doc               TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_plans_updated ON plans (updated_at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_plans_kind ON plans (kind);
CREATE INDEX IF NOT EXISTS idx_plans_date ON plans (date);
"""


# The remaining agent memory stores (``app.agent.journal`` / ``knowledge`` /
# ``panel`` / ``shares``). They were flat JSON arrays/objects, so the split is
# per store rather than uniform:
#
# ``trade_journal``
#     ``list()`` returns whole records with no filters, so a hybrid row is
#     enough: ``seq`` (the newest-inserted-first ordering key) and ``ts`` are
#     real columns, the trade itself stays in ``doc``. ``stats()``/``insights()``
#     group over ``list()`` in Python, exactly as before.
# ``learnings``
#     the record is flat and small, so *every* field is a real column and there
#     is no blob at all — the store's symbol/strategy/kind/tag/owner filters keep
#     running in Python over the selected columns.
# ``episodes``
#     hybrid: the scalars ``for_symbols``/``stats`` order and group on (``ts``,
#     ``kind``, ``stance``, ``session_id``, ``symbols``) are columns, while the
#     bulky ``ideas``/``roles``/``outcomes`` arrays live in ``doc``. Those arrays
#     are only read by the per-role aggregations, never by a list path.
# ``panels``
#     one row per saved preset, keyed by name; ``updated_at`` + ``seq`` order the
#     listing (newest-saved first, exactly like the old "insert at head").
# ``shares``
#     one row per shareable link, keyed by id; the title/provider are columns so
#     a share can be listed/filtered without reading the report blob.
#
# Every table carries ``seq`` for deterministic ordering; it is always assigned
# *inside* the INSERT (never by a preceding ``SELECT MAX(seq)``).
_MEMORY_STORES_SQL = """
CREATE TABLE IF NOT EXISTS trade_journal (
    id   TEXT PRIMARY KEY,
    seq  INTEGER NOT NULL,
    ts   REAL NOT NULL DEFAULT 0,
    doc  TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_trade_journal_seq ON trade_journal (seq DESC);

CREATE TABLE IF NOT EXISTS learnings (
    id             TEXT PRIMARY KEY,
    seq            INTEGER NOT NULL,
    ts             REAL NOT NULL DEFAULT 0,
    text           TEXT NOT NULL DEFAULT '',
    symbols        TEXT NOT NULL DEFAULT '[]',
    strategies     TEXT NOT NULL DEFAULT '[]',
    source_session TEXT NOT NULL DEFAULT '',
    kind           TEXT NOT NULL DEFAULT 'legacy',
    tags           TEXT NOT NULL DEFAULT '[]',
    origin         TEXT NOT NULL DEFAULT 'remember',
    severity       TEXT NOT NULL DEFAULT 'med',
    owner          TEXT NOT NULL DEFAULT 'legacy'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_learnings_ts ON learnings (ts DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_learnings_kind ON learnings (kind);
CREATE INDEX IF NOT EXISTS idx_learnings_owner ON learnings (owner);

CREATE TABLE IF NOT EXISTS episodes (
    id         TEXT PRIMARY KEY,
    seq        INTEGER NOT NULL,
    ts         REAL NOT NULL DEFAULT 0,
    kind       TEXT NOT NULL DEFAULT 'debate',
    stance     TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    symbols    TEXT NOT NULL DEFAULT '[]',
    doc        TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_episodes_ts ON episodes (ts DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_episodes_kind ON episodes (kind);

CREATE TABLE IF NOT EXISTS panels (
    name       TEXT PRIMARY KEY,
    seq        INTEGER NOT NULL,
    updated_at REAL NOT NULL DEFAULT 0,
    doc        TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_panels_updated ON panels (updated_at DESC, seq DESC);

CREATE TABLE IF NOT EXISTS shares (
    id       TEXT PRIMARY KEY,
    seq      INTEGER NOT NULL,
    ts       REAL NOT NULL DEFAULT 0,
    title    TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    doc      TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_shares_ts ON shares (ts DESC, seq DESC);
"""


def create_table_sql(name: str, body: str | None = None) -> str:
    """``CREATE TABLE IF NOT EXISTS`` for one of :data:`_TABLE_DEFS`, STRICT."""
    return f"CREATE TABLE IF NOT EXISTS {name} (\n{body or _TABLE_DEFS[name]}\n) STRICT"


# ------------------------------------------------------ portable SQL glue ---

_NAMED_PARAM_RE = re.compile(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)")


def adapt_sql(sql: str, scheme: str = SQLITE_SCHEME) -> str:
    """Translate ``:name`` parameters into the backend's placeholder style.

    SQLite accepts ``:name`` natively, so this is identity for the shipped
    backend; the Postgres branch exists so a future move is a one-line change
    rather than a rewrite of every statement.
    """
    if scheme == SQLITE_SCHEME:
        return sql
    # pg8000/psycopg style; the lookbehind keeps Postgres ``::`` casts intact.
    return _NAMED_PARAM_RE.sub(r"%(\1)s", sql)


def split_statements(sql: str) -> list[str]:
    """Split a DDL script into individual statements.

    Our DDL never contains a ``;`` inside a string literal, so a plain split is
    sufficient; this exists because ``sqlite3.executescript`` is SQLite-only.
    """
    return [part.strip() for part in sql.split(";") if part.strip()]


def apply_statements(conn: sqlite3.Connection, sql: str) -> None:
    """Execute a multi-statement DDL script (portable ``executescript``)."""
    for statement in split_statements(sql):
        conn.execute(statement)


def _column_names(body: str) -> list[str]:
    """Column names from a :data:`_TABLE_DEFS` body (name is the first token)."""
    names: list[str] = []
    for line in body.splitlines():
        stripped = line.strip().rstrip(",")
        if stripped:
            names.append(stripped.split()[0])
    return names


# ------------------------------------------------------------ path / conn ---

def parse_database_url(raw: str) -> DatabaseTarget:
    """Resolve a database URL (or a bare filesystem path) to a target.

    Accepts ``sqlite:///abs/path.db``, ``sqlite://rel/path.db`` and a plain
    path (the legacy ``AXIOM_DB_PATH`` convention). In-memory SQLite is
    rejected: every helper opens its own connection, so ``:memory:`` would
    silently give each caller a different empty database.
    """
    value = (raw or "").strip()
    if not value:
        raise ValueError("empty database URL")
    if "://" not in value:
        return DatabaseTarget(SQLITE_SCHEME, Path(value))

    scheme, _, rest = value.partition("://")
    scheme = scheme.lower()
    if scheme not in SUPPORTED_SCHEMES:
        raise UnsupportedDatabaseError(scheme)
    if ":memory:" in rest:
        raise ValueError(
            "in-memory SQLite is not supported: db.connect() opens a fresh connection "
            "per operation, so each caller would see a different empty database"
        )
    # sqlite:///D:/data/axiom.db -> "D:/data/axiom.db"; POSIX absolute paths keep
    # their leading slash.
    if rest.startswith("/") and len(rest) > 2 and rest[2] == ":":
        rest = rest[1:]
    # A four-slash URL is the canonical absolute form
    # (``sqlite:////app/data_cache/axiom.db`` -> ``//app/...``). Collapse the doubled
    # leading slash on POSIX, where ``Path('//tmp/x')`` keeps the ``//`` in the string and
    # every path comparison then fails against a plain ``/tmp/x``. On Windows a leading
    # ``//`` is a UNC path and must be preserved.
    if rest.startswith("//") and os.name != "nt":
        rest = rest[1:]
    if not rest:
        raise ValueError(f"database URL {raw!r} has no path component")
    return DatabaseTarget(SQLITE_SCHEME, Path(rest))


def database_target(explicit: str | Path | DatabaseTarget | None = None) -> DatabaseTarget:
    """Resolve the active database target.

    Precedence: an explicit argument (tests pass ``tmp_path`` files), then
    ``AXIOM_DATABASE_URL``, then the legacy ``AXIOM_DB_PATH``, then the default
    file under ``data_cache/``.
    """
    if isinstance(explicit, DatabaseTarget):
        return explicit
    if isinstance(explicit, Path):
        return DatabaseTarget(SQLITE_SCHEME, explicit)
    if explicit is not None:
        return parse_database_url(str(explicit))

    cfg = load_settings()
    url = (cfg.database_url or "").strip()
    if url:
        return parse_database_url(url)
    legacy = (cfg.db_path or "").strip()
    if legacy:
        return DatabaseTarget(SQLITE_SCHEME, Path(legacy))
    return DatabaseTarget(SQLITE_SCHEME, DEFAULT_DB_PATH)


def default_db_path() -> Path:
    """Resolve the SQLite file path (env vars win over the default)."""
    target = database_target()
    if target.path is None:
        raise ValueError(f"database target {target.describe()!r} has no file path")
    return target.path


def _utcnow() -> datetime:
    """Clock seam — tests monkeypatch this to travel in time."""
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


DEFAULT_SQLITE_TIMEOUT_S = 30.0
_JOURNAL_SET: dict[str, str] = {}
_JOURNAL_LOCK = threading.Lock()


def _sqlite_timeout_s() -> float:
    """Return the configured SQLite busy timeout in seconds (``AXIOM_SQLITE_TIMEOUT_S``)."""
    raw = os.environ.get("AXIOM_SQLITE_TIMEOUT_S", "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_SQLITE_TIMEOUT_S


@contextmanager
def connect(
    path: str | Path | DatabaseTarget | None = None, *, write: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Open one short-lived connection; commit on success, always close.

    Enables WAL journaling (concurrent readers during writes) and FK
    enforcement per-connection as SQLite requires. A write transaction reserves
    the writer before reads that determine whether a subsequent write is valid.
    """
    target = database_target(path)
    if target.scheme != SQLITE_SCHEME:
        raise UnsupportedDatabaseError(target.scheme)
    if target.path is None:
        raise ValueError(f"database target {target.describe()!r} has no file path")

    file_path = target.path
    if file_path.parent:
        file_path.parent.mkdir(parents=True, exist_ok=True)
    timeout_s = _sqlite_timeout_s()
    conn = sqlite3.connect(file_path, timeout=timeout_s)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout={int(timeout_s * 1000)}")
        mode = _journal_mode()
        cache_key = str(file_path.resolve())
        with _JOURNAL_LOCK:
            if _JOURNAL_SET.get(cache_key) != mode:
                conn.execute(f"PRAGMA journal_mode={mode}")
                _JOURNAL_SET[cache_key] = mode
        if mode == "WAL":
            conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA foreign_keys=ON")
        if write:
            for attempt in range(1, 4):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if attempt < 3 and ("locked" in msg or "busy" in msg):
                        time.sleep(0.05 * attempt)
                        continue
                    raise
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


#: Journal modes the app will accept. WAL is the default and the right choice on a local
#: disk; ``DELETE`` exists for a database on a shared/virtual filesystem (a Docker Desktop
#: bind mount), where WAL's ``-shm`` mmap is the part SQLite warns about.
JOURNAL_MODES = ("WAL", "DELETE", "TRUNCATE", "PERSIST")


def _journal_mode() -> str:
    """The SQLite journal mode for this process (``AXIOM_SQLITE_JOURNAL``, default WAL)."""
    import os

    raw = (os.environ.get("AXIOM_SQLITE_JOURNAL") or "WAL").strip().upper()
    return raw if raw in JOURNAL_MODES else "WAL"


# --------------------------------------------------------------- migrate ----

def get_schema_version(conn: sqlite3.Connection) -> int:
    """Latest applied schema version recorded in the DB (0 = fresh)."""
    row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
    return int(row["v"]) if row and row["v"] is not None else 0


def set_schema_version(conn: sqlite3.Connection, version: int) -> None:
    """Append a schema-version row (history is kept, never overwritten)."""
    conn.execute(
        "INSERT INTO schema_version (version, applied_at) VALUES (:version, :applied_at)",
        {"version": version, "applied_at": _iso(_utcnow())},
    )


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    """True when ``name`` is a table in the main schema."""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = :name",
        {"name": name},
    ).fetchone()
    return row is not None


def table_is_strict(conn: sqlite3.Connection, name: str) -> bool:
    """True when ``name`` is declared ``STRICT`` (SQLite 3.37+ pragma)."""
    try:
        row = conn.execute(
            "SELECT strict FROM pragma_table_list WHERE schema = 'main' AND name = :name",
            {"name": name},
        ).fetchone()
    except sqlite3.Error:  # pragma unavailable on ancient SQLite
        return False
    return bool(row and row["strict"])


def _rebuild_as_strict(conn: sqlite3.Connection, name: str) -> None:
    """Recreate a base table in STRICT form, preserving its rows.

    ``name`` is always a key of :data:`_TABLE_DEFS` (a module constant), never
    caller input, so interpolating it into DDL is safe.
    """
    body = _TABLE_DEFS[name]
    columns = ", ".join(_column_names(body))
    tmp = f"{name}__strict"
    conn.execute(f"DROP TABLE IF EXISTS {tmp}")
    conn.execute(f"CREATE TABLE {tmp} (\n{body}\n) STRICT")
    conn.execute(f"INSERT INTO {tmp} ({columns}) SELECT {columns} FROM {name}")
    conn.execute(f"DROP TABLE {name}")
    conn.execute(f"ALTER TABLE {tmp} RENAME TO {name}")


def _migration_v2_strict_tables(conn: sqlite3.Connection) -> None:
    """Bring any pre-STRICT base table into STRICT form (v1 databases)."""
    for name in _TABLE_DEFS:
        if table_exists(conn, name) and not table_is_strict(conn, name):
            log.info("db migration v2: rebuilding %s as a STRICT table", name)
            _rebuild_as_strict(conn, name)


def _migration_v3_experiments(conn: sqlite3.Connection) -> None:
    """Add the experiments table, its indexes, and the legacy-import ledger."""
    apply_statements(conn, _EXPERIMENTS_SQL)


def _migration_v4_agent_sessions(conn: sqlite3.Connection) -> None:
    """Add the research-session tables (hybrid document + append-only children)."""
    apply_statements(conn, _AGENT_SESSIONS_SQL)


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Column names of ``table`` (empty when it does not exist).

    ``table`` is always a module constant, never caller input, so interpolating
    it into the pragma is safe.
    """
    rows = conn.execute(f"SELECT name FROM pragma_table_info('{table}')").fetchall()
    return {row["name"] for row in rows}


def _migration_v5_agent_session_report(conn: sqlite3.Connection) -> None:
    """Add ``agent_sessions.report`` — the full report text.

    v4 shipped with only ``report_preview`` (its 240-char head, used so a session
    list never reads a blob). The store needs the full text too, so the column is
    added here rather than by editing the already-applied v4 step.
    """
    if not table_exists(conn, "agent_sessions"):
        return
    if "report" in table_columns(conn, "agent_sessions"):
        return
    conn.execute("ALTER TABLE agent_sessions ADD COLUMN report TEXT NOT NULL DEFAULT ''")
    log.info("db migration v5: added agent_sessions.report")


def _migration_v6_plans(conn: sqlite3.Connection) -> None:
    """Add the ``plans`` table, its indexes (hybrid document + ``doc`` blob)."""
    apply_statements(conn, _PLANS_SQL)


def _migration_v7_memory_stores(conn: sqlite3.Connection) -> None:
    """Add the remaining agent memory tables (journal, learnings, episodes,
    panels, shares) — the last JSON metadata stores, in one step."""
    apply_statements(conn, _MEMORY_STORES_SQL)


# ------------------------------- v8: multi-user auth ------------------------

# The v1 ``users`` table assumed a single owner and made ``email`` mandatory and
# UNIQUE, so every family member would have needed a fabricated address. Auth is
# now username-based with roles, and ``email`` becomes an optional contact field —
# SQLite permits many NULLs in a UNIQUE column, so it stays unique when present.
_USERS_V8_SQL = """
CREATE TABLE users_v8 (
    id                   TEXT PRIMARY KEY,
    username             TEXT NOT NULL UNIQUE,
    email                TEXT UNIQUE,
    display_name         TEXT NOT NULL DEFAULT '',
    password_hash        TEXT NOT NULL,
    role                 TEXT NOT NULL DEFAULT 'member',
    disabled             INTEGER NOT NULL DEFAULT 0,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL DEFAULT '',
    last_login_at        TEXT NOT NULL DEFAULT ''
) STRICT;
"""

# Tables that will need per-user scoping once isolation is switched on. The column
# is added now, while every row is still shared, so turning isolation on later is
# a code change rather than a schema migration. It is called ``owner_user`` and
# not ``owner`` because ``learnings.owner`` already means something else (where a
# learning came from: remember / teach / legacy).
_USER_SCOPE_TABLES = (
    "plans",
    "agent_sessions",
    "experiments",
    "trade_journal",
    "learnings",
    "episodes",
    "panels",
    "shares",
)


def _migration_v8_multiuser(conn: sqlite3.Connection) -> None:
    """Username-based multi-user auth, plus the future-isolation owner column."""
    if table_exists(conn, "users") and "username" not in table_columns(conn, "users"):
        log.info("db migration v8: rebuilding users for multi-user auth")
        conn.execute("DROP TABLE IF EXISTS users_v8")
        conn.execute(_USERS_V8_SQL)
        # Carry over whatever a v1 database held: username falls back to the email,
        # and 'owner' (the v1 role) is the admin role by another name.
        conn.execute(
            "INSERT INTO users_v8 "
            "(id, username, email, display_name, password_hash, role, created_at) "
            "SELECT id, "
            "       CASE WHEN email IS NULL OR email = '' THEN id ELSE email END, "
            "       NULLIF(email, ''), "
            "       COALESCE(display_name, ''), "
            "       password_hash, "
            "       CASE WHEN lower(role) IN ('admin', 'owner') THEN 'admin' ELSE 'member' END, "
            "       created_at "
            "FROM users"
        )
        conn.execute("DROP TABLE users")
        conn.execute("ALTER TABLE users_v8 RENAME TO users")
    for table in _USER_SCOPE_TABLES:
        if not table_exists(conn, table):
            continue
        if "owner_user" in table_columns(conn, table):
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN owner_user TEXT NOT NULL DEFAULT ''")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_owner_user ON {table}(owner_user)")
    log.info("db migration v8: multi-user auth and owner_user columns ready")


# ------------------------------- v9: memos ----------------------------------

# Research memos were the last store keeping one JSON file per record. The memo
# body is free-form (thesis, evidence trail, catalysts, risks, sizing, notes, plus
# whatever else a caller merged in), so it lives in `doc` while the fields a list
# or a filter touches are real columns — `created_at` because list() sorts on it.
_MEMOS_SQL = """
CREATE TABLE IF NOT EXISTS memos (
    id         TEXT PRIMARY KEY,
    seq        INTEGER NOT NULL,
    symbol     TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'watch',
    plan_id    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    doc        TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_memos_created ON memos(created_at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_memos_symbol ON memos(symbol);
CREATE INDEX IF NOT EXISTS idx_memos_status ON memos(status);
"""


def _migration_v9_memos(conn: sqlite3.Connection) -> None:
    """Add the research-memo table, completing the metadata-store migration."""
    apply_statements(conn, _MEMOS_SQL)


def _migration_v10_learning_doc(conn: sqlite3.Connection) -> None:
    """Add ``learnings.doc`` for caller-supplied extras.

    ``learnings`` was built fully flattened, on the reasoning that a learning has no
    bulky body. That held until the verifier started recording its metrics alongside
    a learning (``metric_ungrounded_count``, so its dedup key is auditable), and
    there was nowhere to put them. Extras ride in ``doc`` like every other hybrid
    record; the fields that are filtered, sorted or projected stay real columns.
    """
    if not table_exists(conn, "learnings"):
        return
    if "doc" in table_columns(conn, "learnings"):
        return
    conn.execute("ALTER TABLE learnings ADD COLUMN doc TEXT NOT NULL DEFAULT '{}'")
    log.info("db migration v10: added learnings.doc for caller extras")


# The DAG executor's two collections. ``seq`` is a plain column assigned inside the
# INSERT (never AUTOINCREMENT, which is SQLite-only), mirroring ``memos``.
# ``dag_runs`` promotes the artifact COUNTS to columns because ``list_runs``
# projects them, while the artifacts themselves are a blob a listing must not read.
# ``dag_plans`` keeps ``updated_at``/``approved_at`` nullable so a plan that was
# never touched rebuilds to exactly the shape the JSON store returned.
_DAG_SQL = """
CREATE TABLE IF NOT EXISTS dag_plans (
    plan_id     TEXT PRIMARY KEY,
    seq         INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'draft',
    title       TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL DEFAULT 0,
    updated_at  REAL,
    approved_at REAL,
    doc         TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_dag_plans_seq ON dag_plans(seq DESC);

CREATE TABLE IF NOT EXISTS dag_runs (
    run_id     TEXT PRIMARY KEY,
    seq        INTEGER NOT NULL,
    plan_id    TEXT NOT NULL DEFAULT '',
    title      TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0,
    n_tasks    INTEGER NOT NULL DEFAULT 0,
    n_ok       INTEGER NOT NULL DEFAULT 0,
    n_fail     INTEGER NOT NULL DEFAULT 0,
    doc        TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_dag_runs_updated ON dag_runs(updated_at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_dag_runs_plan ON dag_runs(plan_id);
"""


def _migration_v11_dag(conn: sqlite3.Connection) -> None:
    """Move the DAG executor's store onto SQLite -- the last one on JSON.

    ``DagStore`` wrote one JSON file per plan and per run, which the persistence
    standard does not allow, and it was the only store that made a directory appear
    in ``tmp_path`` (three isolation tests had to allow for it).
    """
    apply_statements(conn, _DAG_SQL)
    log.info("db migration v11: added dag_plans + dag_runs")


# ===================== v12: the audit & provenance ledger ====================
#
# Everything the app *did* — every LLM call with its exact redacted request and
# response, every outbound API call, every trade decision, every prompt version
# that produced any of it, and every export handed to a human. This is the layer
# that makes published research verifiable, so it is append-only: a row is written
# once and never rewritten (the single exception is a decision's realized outcome,
# which is a two-column update via ``AuditStore.set_decision_outcome``).
#
# Shape rules follow the house hybrid convention:
#   - every scalar a list/filter/sort touches is a real column;
#   - the bulky remainder (request/response bodies) is TEXT in the same row but is
#     NEVER selected by a list query (see ``_CALL_LIST_COLUMNS``);
#   - ``seq`` is assigned *inside* the INSERT, never by a preceding SELECT MAX;
#   - bodies are size-capped (AXIOM_AUDIT_MAX_BODY) and flagged when truncated.
#
# Prompt bodies are stored verbatim: they are the artifact being published, and the
# *rendered* prompt (with any interpolated value) lives on the call row instead.
_AUDIT_SQL = """
CREATE TABLE IF NOT EXISTS audit_llm_calls (
    id                TEXT PRIMARY KEY,
    seq               INTEGER NOT NULL,
    ts                REAL NOT NULL DEFAULT 0,
    ended_at          REAL NOT NULL DEFAULT 0,
    duration_ms       INTEGER NOT NULL DEFAULT 0,
    session_id        TEXT NOT NULL DEFAULT '',
    parent_id         TEXT NOT NULL DEFAULT '',
    plan_id           TEXT NOT NULL DEFAULT '',
    role              TEXT NOT NULL DEFAULT '',
    round             INTEGER NOT NULL DEFAULT 0,
    attempt           INTEGER NOT NULL DEFAULT 1,
    provider          TEXT NOT NULL DEFAULT '',
    api               TEXT NOT NULL DEFAULT '',
    model             TEXT NOT NULL DEFAULT '',
    base_url          TEXT NOT NULL DEFAULT '',
    key_id            TEXT NOT NULL DEFAULT '',
    endpoint          TEXT NOT NULL DEFAULT '',
    stream            INTEGER NOT NULL DEFAULT 0,
    status            INTEGER NOT NULL DEFAULT 0,
    ok                INTEGER NOT NULL DEFAULT 0,
    finish_reason     TEXT NOT NULL DEFAULT '',
    error             TEXT NOT NULL DEFAULT '',
    n_messages        INTEGER NOT NULL DEFAULT 0,
    prompt_chars      INTEGER NOT NULL DEFAULT 0,
    response_chars    INTEGER NOT NULL DEFAULT 0,
    n_tool_calls      INTEGER NOT NULL DEFAULT 0,
    tool_names        TEXT NOT NULL DEFAULT '[]',
    tokens_prompt     INTEGER NOT NULL DEFAULT 0,
    tokens_completion INTEGER NOT NULL DEFAULT 0,
    tokens_total      INTEGER NOT NULL DEFAULT 0,
    tokens_estimated  INTEGER NOT NULL DEFAULT 0,
    cost_usd          REAL NOT NULL DEFAULT 0,
    system_sha        TEXT NOT NULL DEFAULT '',
    prompt_id         TEXT NOT NULL DEFAULT '',
    prompt_version    INTEGER NOT NULL DEFAULT 0,
    request_id        TEXT NOT NULL DEFAULT '',
    request_json      TEXT NOT NULL DEFAULT '{}',
    response_json     TEXT NOT NULL DEFAULT '{}',
    body_truncated    INTEGER NOT NULL DEFAULT 0,
    redactions        INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS idx_audit_llm_calls_ts ON audit_llm_calls (ts DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_audit_llm_calls_session ON audit_llm_calls (session_id, seq);
CREATE INDEX IF NOT EXISTS idx_audit_llm_calls_role ON audit_llm_calls (role, ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_llm_calls_model ON audit_llm_calls (model, ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_llm_calls_ok ON audit_llm_calls (ok, ts DESC);

CREATE TABLE IF NOT EXISTS audit_http (
    id               TEXT PRIMARY KEY,
    seq              INTEGER NOT NULL,
    ts               REAL NOT NULL DEFAULT 0,
    duration_ms      INTEGER NOT NULL DEFAULT 0,
    session_id       TEXT NOT NULL DEFAULT '',
    caller           TEXT NOT NULL DEFAULT '',
    provider         TEXT NOT NULL DEFAULT '',
    kind             TEXT NOT NULL DEFAULT '',
    method           TEXT NOT NULL DEFAULT 'GET',
    url              TEXT NOT NULL DEFAULT '',
    host             TEXT NOT NULL DEFAULT '',
    path             TEXT NOT NULL DEFAULT '',
    status           INTEGER NOT NULL DEFAULT 0,
    ok               INTEGER NOT NULL DEFAULT 0,
    response_bytes   INTEGER NOT NULL DEFAULT 0,
    error            TEXT NOT NULL DEFAULT '',
    from_cache       INTEGER NOT NULL DEFAULT 0,
    request_body     TEXT NOT NULL DEFAULT '',
    response_preview TEXT NOT NULL DEFAULT '',
    redactions       INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS idx_audit_http_ts ON audit_http (ts DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_audit_http_session ON audit_http (session_id, seq);
CREATE INDEX IF NOT EXISTS idx_audit_http_provider ON audit_http (provider, ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_http_kind ON audit_http (kind, ts DESC);

CREATE TABLE IF NOT EXISTS prompt_templates (
    id             TEXT PRIMARY KEY,
    seq            INTEGER NOT NULL,
    kind           TEXT NOT NULL DEFAULT 'system',
    label          TEXT NOT NULL DEFAULT '',
    description    TEXT NOT NULL DEFAULT '',
    variables      TEXT NOT NULL DEFAULT '[]',
    source         TEXT NOT NULL DEFAULT 'builtin',
    updated_at     REAL NOT NULL DEFAULT 0,
    active_version INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE IF NOT EXISTS prompt_versions (
    id          TEXT PRIMARY KEY,
    seq         INTEGER NOT NULL,
    template_id TEXT NOT NULL REFERENCES prompt_templates(id) ON DELETE CASCADE,
    version     INTEGER NOT NULL,
    body        TEXT NOT NULL DEFAULT '',
    sha         TEXT NOT NULL DEFAULT '',
    change_note TEXT NOT NULL DEFAULT '',
    author      TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL DEFAULT 0
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_prompt_versions_tv ON prompt_versions (template_id, version);
CREATE INDEX IF NOT EXISTS idx_prompt_versions_tid ON prompt_versions (template_id, version DESC);

CREATE TABLE IF NOT EXISTS audit_decisions (
    id             TEXT PRIMARY KEY,
    seq            INTEGER NOT NULL,
    ts             REAL NOT NULL DEFAULT 0,
    session_id     TEXT NOT NULL DEFAULT '',
    plan_id        TEXT NOT NULL DEFAULT '',
    kind           TEXT NOT NULL DEFAULT 'idea',
    subject        TEXT NOT NULL DEFAULT '',
    side           TEXT NOT NULL DEFAULT '',
    instrument     TEXT NOT NULL DEFAULT '',
    confidence     TEXT NOT NULL DEFAULT '',
    sizing         TEXT NOT NULL DEFAULT '',
    risk_score     REAL,
    reason         TEXT NOT NULL DEFAULT '',
    rationale      TEXT NOT NULL DEFAULT '',
    evidence_refs  TEXT NOT NULL DEFAULT '[]',
    call_ids       TEXT NOT NULL DEFAULT '[]',
    step_ids       TEXT NOT NULL DEFAULT '[]',
    outcome        TEXT NOT NULL DEFAULT '',
    outcome_pct    REAL,
    prompt_id      TEXT NOT NULL DEFAULT '',
    prompt_version INTEGER NOT NULL DEFAULT 0,
    actor          TEXT NOT NULL DEFAULT '',
    extra          TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_audit_decisions_ts ON audit_decisions (ts DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_audit_decisions_session ON audit_decisions (session_id, seq);
CREATE INDEX IF NOT EXISTS idx_audit_decisions_plan ON audit_decisions (plan_id);
CREATE INDEX IF NOT EXISTS idx_audit_decisions_subject ON audit_decisions (subject, ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_decisions_kind ON audit_decisions (kind, ts DESC);

CREATE TABLE IF NOT EXISTS audit_exports (
    id       TEXT PRIMARY KEY,
    seq      INTEGER NOT NULL,
    ts       REAL NOT NULL DEFAULT 0,
    scope    TEXT NOT NULL DEFAULT '',
    scope_id TEXT NOT NULL DEFAULT '',
    kind     TEXT NOT NULL DEFAULT 'bundle',
    format   TEXT NOT NULL DEFAULT 'zip',
    path     TEXT NOT NULL DEFAULT '',
    bytes    INTEGER NOT NULL DEFAULT 0,
    sha256   TEXT NOT NULL DEFAULT '',
    files    TEXT NOT NULL DEFAULT '[]',
    filters  TEXT NOT NULL DEFAULT '{}',
    actor    TEXT NOT NULL DEFAULT ''
) STRICT;
CREATE INDEX IF NOT EXISTS idx_audit_exports_ts ON audit_exports (ts DESC, seq DESC);
"""

#: Columns added to *existing* tables by v12 so a published artifact can state
#: which build, which commit and which prompt set produced it.
_AUDIT_REPRO_COLUMNS: tuple[tuple[str, str], ...] = (
    ("app_version", "TEXT NOT NULL DEFAULT ''"),
    ("git_sha", "TEXT NOT NULL DEFAULT ''"),
    ("prompt_bundle", "TEXT NOT NULL DEFAULT ''"),
)

#: `agent_sessions` additionally records when it last actually ran — the scheduler
#: used to keep that only in memory, so every backend restart re-ran every
#: scheduled brief (audit plan recommendation #6).
_AGENT_SESSION_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("last_run_at", "REAL NOT NULL DEFAULT 0"),
    ("last_run_provider", "TEXT NOT NULL DEFAULT ''"),
)


def _add_columns(
    conn: sqlite3.Connection, table: str, columns: tuple[tuple[str, str], ...]
) -> None:
    """Additive, idempotent ``ALTER TABLE ADD COLUMN`` for a list of columns.

    ``table`` is always a module constant, never caller input. Missing table and
    already-present column both no-op, so re-running the step is harmless.
    """
    if not table_exists(conn, table):
        return
    present = table_columns(conn, table)
    for name, spec in columns:
        if name in present:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
        log.info("db migration v12: added %s.%s", table, name)


def _migration_v12_audit(conn: sqlite3.Connection) -> None:
    """The audit + provenance ledger: call/HTTP/decision/prompt/export tables,
    plus the reproducibility columns on sessions and published plans."""
    apply_statements(conn, _AUDIT_SQL)
    for table in ("agent_sessions", "plans"):
        _add_columns(conn, table, _AUDIT_REPRO_COLUMNS)
    _add_columns(conn, "agent_sessions", _AGENT_SESSION_EXTRA_COLUMNS)
    log.info("db migration v12: audit ledger ready")


# --------------------------------------------------------------------------- #
# v13: the economic simulator's state, lineage and briefings
# --------------------------------------------------------------------------- #

#: The econ simulator stores *records*, not derived analytics: a canonical daily state
#: and the fork lineage of every counterfactual run against it. Both are exactly the
#: kind of thing the transactional store exists for — they cannot be rebuilt from the
#: parquet cache, and a research finding has to be traceable back to the state and the
#: shocks that produced it.
#:
#: ``econ_snapshots.payload`` holds the full ``DailyEconomySnapshot`` JSON. It is a blob
#: on purpose: the state is read as a whole (to fork it) or not at all, and its ~40
#: scalar fields would otherwise be 40 columns that every migration has to maintain.
#: The columns beside it are the ones anything ever filters or sorts on — date, regime,
#: seed, model version — which is the same hybrid split the session store uses.
#:
#: ``econ_forks.parent_fork_id`` allows a fork of a fork, so a scenario can be built in
#: steps. Depth is bounded in application code (``MAX_FORK_DEPTH``) rather than by a
#: recursive query, because a walk is cheap for depth <= 8.
_ECON_SQL = """
CREATE TABLE IF NOT EXISTS econ_snapshots (
    snapshot_id       TEXT PRIMARY KEY,
    sim_date          TEXT NOT NULL,
    created_at        REAL NOT NULL DEFAULT 0,
    regime            TEXT NOT NULL DEFAULT '',
    regime_confidence REAL NOT NULL DEFAULT 0,
    model_version     TEXT NOT NULL DEFAULT '',
    seed              INTEGER NOT NULL DEFAULT 0,
    calibrated        INTEGER NOT NULL DEFAULT 0,
    calibration_as_of TEXT NOT NULL DEFAULT '',
    parent_snapshot_id TEXT NOT NULL DEFAULT '',
    is_sandbox_fork   INTEGER NOT NULL DEFAULT 0,
    payload           TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_econ_snapshots_date ON econ_snapshots (sim_date DESC, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_econ_snapshots_regime ON econ_snapshots (regime, sim_date DESC);

CREATE TABLE IF NOT EXISTS econ_forks (
    fork_id           TEXT PRIMARY KEY,
    created_at        REAL NOT NULL DEFAULT 0,
    label             TEXT NOT NULL DEFAULT '',
    parent_snapshot_id TEXT NOT NULL DEFAULT '',
    parent_fork_id    TEXT NOT NULL DEFAULT '',
    depth             INTEGER NOT NULL DEFAULT 0,
    seed              INTEGER NOT NULL DEFAULT 0,
    horizon_days      INTEGER NOT NULL DEFAULT 0,
    n_paths           INTEGER NOT NULL DEFAULT 0,
    shocks            TEXT NOT NULL DEFAULT '[]',
    result            TEXT NOT NULL DEFAULT '{}',
    actor             TEXT NOT NULL DEFAULT '',
    session_id        TEXT NOT NULL DEFAULT '',
    elapsed_ms        REAL NOT NULL DEFAULT 0,
    model_version     TEXT NOT NULL DEFAULT ''
) STRICT;
CREATE INDEX IF NOT EXISTS idx_econ_forks_created ON econ_forks (created_at DESC, fork_id DESC);
CREATE INDEX IF NOT EXISTS idx_econ_forks_parent ON econ_forks (parent_snapshot_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_econ_forks_session ON econ_forks (session_id, created_at DESC);

CREATE TABLE IF NOT EXISTS econ_scenarios (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL DEFAULT 0,
    updated_at    REAL NOT NULL DEFAULT 0,
    description   TEXT NOT NULL DEFAULT '',
    horizon_days  INTEGER NOT NULL DEFAULT 30,
    n_paths       INTEGER NOT NULL DEFAULT 200,
    seed          INTEGER NOT NULL DEFAULT 0,
    shocks        TEXT NOT NULL DEFAULT '[]',
    kind          TEXT NOT NULL DEFAULT 'custom',
    owner_user    TEXT NOT NULL DEFAULT '',
    is_template   INTEGER NOT NULL DEFAULT 0,
    runs          INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS idx_econ_scenarios_kind ON econ_scenarios (kind, name);

CREATE TABLE IF NOT EXISTS econ_briefings (
    briefing_id    TEXT PRIMARY KEY,
    sim_date       TEXT NOT NULL,
    created_at     REAL NOT NULL DEFAULT 0,
    snapshot_id    TEXT NOT NULL DEFAULT '',
    headline_title TEXT NOT NULL DEFAULT '',
    narrative_md   TEXT NOT NULL DEFAULT '',
    regime         TEXT NOT NULL DEFAULT '',
    conviction     REAL NOT NULL DEFAULT 0,
    prompt_id      TEXT NOT NULL DEFAULT '',
    prompt_version INTEGER NOT NULL DEFAULT 0,
    call_id        TEXT NOT NULL DEFAULT '',
    payload        TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_econ_briefings_date ON econ_briefings (sim_date DESC, created_at DESC);
"""


def _migration_v13_econ(conn: sqlite3.Connection) -> None:
    """The economic simulator's persistence: canonical states, fork lineage, the
    scenario library and generated briefings."""
    apply_statements(conn, _ECON_SQL)
    log.info("db migration v13: econ simulator store ready")


#: A cache for the *calibration inputs* the simulator starts from.
#:
#: This exists because of a measured problem, not tidiness: red.macro_snapshot() takes
#: **75 seconds** and caches nothing, so a get_economy_state tool call blocked the
#: agent for over a minute -- on every call -- and the first econ tool test suite hung
#: instead of failing. Model anchors move on monthly releases, so paying 75s more than
#: once per few hours is pure waste.
#:
#: Keyed by a fingerprint of the request rather than a fixed row, so a change in what we
#: ask for cannot silently serve stale answers to a different question.
_ECON_CALIBRATION_SQL = """
CREATE TABLE IF NOT EXISTS econ_calibration_cache (
    cache_key      TEXT PRIMARY KEY,
    fetched_at     REAL NOT NULL DEFAULT 0,
    as_of          TEXT NOT NULL DEFAULT '',
    calibrated     INTEGER NOT NULL DEFAULT 0,
    bloc_anchors   TEXT NOT NULL DEFAULT '{}',
    market_anchors TEXT NOT NULL DEFAULT '{}',
    provenance     TEXT NOT NULL DEFAULT '{}',
    sources        TEXT NOT NULL DEFAULT '[]',
    missing        TEXT NOT NULL DEFAULT '[]'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_econ_calibration_fetched ON econ_calibration_cache (fetched_at DESC);
"""


def _migration_v14_econ_calibration(conn: sqlite3.Connection) -> None:
    """Cache the simulator's calibration inputs so a tool call costs milliseconds
    rather than the 75 seconds an uncached FRED fetch takes."""
    apply_statements(conn, _ECON_CALIBRATION_SQL)
    log.info("db migration v14: econ calibration cache ready")


# --------------------------------------------------------------------------- #
# v15: the modular harness — skills, jobs, and a durable reason a run failed
# --------------------------------------------------------------------------- #
#
# Two different kinds of truth, deliberately split:
#
# * **Skills** are files on disk (`data_cache/skills/`), so `skills` is an *index* —
#   enough to list, filter and badge without stat()ing every directory, plus version
#   snapshots for rollback. Never the primary copy: a user edits a SKILL.md in their
#   editor and the next refresh must notice.
# * **Jobs** are rows. A job's whole reason to exist is `next_run_at`, so it cannot be
#   a file that a running process holds in memory.
#
# `cron_runs` is append-only apart from its terminal status, the same discipline as the
# audit ledger: a run history you can edit is not a history.
_HARNESS_SQL = """
CREATE TABLE IF NOT EXISTS skills (
    slug          TEXT PRIMARY KEY,
    seq           INTEGER NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    description   TEXT NOT NULL DEFAULT '',
    version       INTEGER NOT NULL DEFAULT 1,
    sha           TEXT NOT NULL DEFAULT '',
    path          TEXT NOT NULL DEFAULT '',
    source        TEXT NOT NULL DEFAULT 'local',
    tags          TEXT NOT NULL DEFAULT '[]',
    frontmatter   TEXT NOT NULL DEFAULT '{}',
    enabled       INTEGER NOT NULL DEFAULT 1,
    owner_user    TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL DEFAULT 0,
    updated_at    REAL NOT NULL DEFAULT 0,
    last_seen_at  REAL NOT NULL DEFAULT 0,
    deleted_at    REAL NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS idx_skills_enabled ON skills (enabled, slug);

CREATE TABLE IF NOT EXISTS skill_versions (
    id           TEXT PRIMARY KEY,
    slug         TEXT NOT NULL REFERENCES skills(slug) ON DELETE CASCADE,
    version      INTEGER NOT NULL,
    body         TEXT NOT NULL DEFAULT '',
    sha          TEXT NOT NULL DEFAULT '',
    change_note  TEXT NOT NULL DEFAULT '',
    author       TEXT NOT NULL DEFAULT '',
    created_at   REAL NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS idx_skill_versions_slug ON skill_versions (slug, version DESC);

CREATE TABLE IF NOT EXISTS cron_jobs (
    id              TEXT PRIMARY KEY,
    seq             INTEGER NOT NULL,
    name            TEXT NOT NULL DEFAULT '',
    enabled         INTEGER NOT NULL DEFAULT 1,
    owner_user      TEXT NOT NULL DEFAULT '',
    schedule_kind   TEXT NOT NULL DEFAULT 'interval',
    schedule_expr   TEXT NOT NULL DEFAULT '',
    timezone        TEXT NOT NULL DEFAULT '',
    job_kind        TEXT NOT NULL DEFAULT 'report',
    payload         TEXT NOT NULL DEFAULT '{}',
    skills          TEXT NOT NULL DEFAULT '[]',
    tool_allowlist  TEXT NOT NULL DEFAULT '[]',
    model           TEXT NOT NULL DEFAULT '',
    catch_up        INTEGER NOT NULL DEFAULT 0,
    max_runtime_s   INTEGER NOT NULL DEFAULT 1800,
    next_run_at     REAL NOT NULL DEFAULT 0,
    last_run_at     REAL NOT NULL DEFAULT 0,
    last_status     TEXT NOT NULL DEFAULT '',
    last_session_id TEXT NOT NULL DEFAULT '',
    error_streak    INTEGER NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL DEFAULT 0,
    updated_at      REAL NOT NULL DEFAULT 0,
    deleted_at      REAL NOT NULL DEFAULT 0,
    doc             TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_cron_jobs_due ON cron_jobs (enabled, next_run_at);

CREATE TABLE IF NOT EXISTS cron_runs (
    id          TEXT PRIMARY KEY,
    job_id      TEXT NOT NULL REFERENCES cron_jobs(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    session_id  TEXT NOT NULL DEFAULT '',
    started_at  REAL NOT NULL DEFAULT 0,
    ended_at    REAL NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'running',
    error       TEXT NOT NULL DEFAULT '',
    doc         TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_cron_runs_job ON cron_runs (job_id, started_at DESC);
"""

#: Session columns for the harness: the durable failure reason, the skill set in force,
#: and (P5) the run lease. Added here rather than per phase so there is one migration.
_AGENT_SESSION_HARNESS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("last_error", "TEXT NOT NULL DEFAULT ''"),
    ("last_error_at", "REAL NOT NULL DEFAULT 0"),
    ("active_skills", "TEXT NOT NULL DEFAULT '[]'"),
    ("skill_set_hash", "TEXT NOT NULL DEFAULT ''"),
    ("run_lease", "TEXT NOT NULL DEFAULT ''"),
)


def _migration_v15_harness(conn: sqlite3.Connection) -> None:
    """Skills index, job model, and the durable failure/skill columns on sessions."""
    apply_statements(conn, _HARNESS_SQL)
    _add_columns(conn, "agent_sessions", _AGENT_SESSION_HARNESS_COLUMNS)
    log.info("db migration v15: skills, jobs and run diagnostics ready")


# --------------------------------------------------------------------------- #
# v16: market-data provider telemetry
# --------------------------------------------------------------------------- #

#: One row per *attempt* to read market data, from whichever provider. This is not the
#: HTTP audit ledger: that records a URL, and `yfinance` does not pass through it at all.
#: The fields here are the ones an operator asks about after a symbol fails to backtest -
#: provider, symbol, was it a rate limit, how many rows, how long, which error class - and
#: the aggregates behind `GET /api/data/providers` are computed from them.
#:
#: Append-only, pruned after 30 days (see `app/data/telemetry.py`). `symbol` is text, not a
#: foreign key: a failed fetch for a symbol that is not in the universe is exactly the row
#: worth keeping.
_DATA_TELEMETRY_SQL = """
CREATE TABLE IF NOT EXISTS data_fetch_log (
    seq          INTEGER PRIMARY KEY,
    ts           REAL    NOT NULL,
    provider     TEXT    NOT NULL,
    operation    TEXT    NOT NULL,
    symbol       TEXT    NOT NULL DEFAULT '',
    ok           INTEGER NOT NULL,
    status       INTEGER,
    rows         INTEGER NOT NULL DEFAULT 0,
    duration_ms  REAL,
    error_class  TEXT    NOT NULL DEFAULT '',
    error        TEXT    NOT NULL DEFAULT '',
    rate_limited INTEGER NOT NULL DEFAULT 0
) STRICT;

CREATE INDEX IF NOT EXISTS idx_data_fetch_ts ON data_fetch_log (ts DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_data_fetch_provider_ts
    ON data_fetch_log (provider, ts DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_data_fetch_symbol_ts
    ON data_fetch_log (symbol, ts DESC, seq DESC);
"""


def _migration_v16_data_telemetry(conn: sqlite3.Connection) -> None:
    """Append-only per-call record of market-data reads (Yahoo, stooq)."""
    apply_statements(conn, _DATA_TELEMETRY_SQL)
    log.info("db migration v16: market-data provider telemetry ready")


# --------------------------------------------------------------------------- #
# v17: decision-level evaluation of agent prompts
# --------------------------------------------------------------------------- #

#: A grid of (symbol, decision date) cells and the score of the call made on each. This is
#: how a prompt change becomes a measurement instead of an opinion. Neither table is on a
#: user-facing read path, so the cells carry their own numbers rather than a document blob.
#:
#: ``status``: pending | pending_future (the hold window has not traded yet) | scored | error.
#: A cell that is pending is *not* a failure; a run started today is settled by a later pass.
_EVAL_SQL = """
CREATE TABLE IF NOT EXISTS agent_eval_runs (
    run_id      TEXT PRIMARY KEY,
    created_at  REAL NOT NULL,
    finished_at REAL,
    status      TEXT NOT NULL,
    config      TEXT NOT NULL DEFAULT '{}',
    summary     TEXT NOT NULL DEFAULT '{}'
) STRICT;

CREATE TABLE IF NOT EXISTS agent_eval_cells (
    run_id        TEXT    NOT NULL,
    seq           INTEGER NOT NULL,
    symbol        TEXT    NOT NULL,
    decision_date TEXT    NOT NULL,
    status        TEXT    NOT NULL DEFAULT 'pending',
    stance        TEXT,
    side          INTEGER,
    confidence    REAL,
    entry_date    TEXT,
    entry_price   REAL,
    exit_date     TEXT,
    exit_price    REAL,
    forward_pct   REAL,
    benchmark     TEXT,
    benchmark_pct REAL,
    alpha_pct     REAL,
    hit           INTEGER,
    error         TEXT,
    evidence_sha  TEXT,
    PRIMARY KEY (run_id, seq)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_agent_eval_runs_created
    ON agent_eval_runs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_eval_cells_run
    ON agent_eval_cells (run_id, seq);
"""


def _migration_v17_agent_eval(conn: sqlite3.Connection) -> None:
    """The decision-level evaluation grid (TradingAgents study, P1)."""
    apply_statements(conn, _EVAL_SQL)
    log.info("db migration v17: agent evaluation grid ready")


# --------------------------------------------------------------------------- #
# v18: the document archive behind point-in-time news
# --------------------------------------------------------------------------- #

#: Every fetched headline, with the day it was PUBLISHED (never the day we fetched it).
#: Without this, a historical run can only be told "withheld", because the feeds serve the
#: present. `sha` is a hash of (source, url, title, published_at), so refetching is an upsert.
#: Undated items are not stored at all: a document that cannot be placed in time cannot be
#: used point-in-time.
_DOCUMENTS_SQL = """
CREATE TABLE IF NOT EXISTS documents (
    sha          TEXT PRIMARY KEY,
    source       TEXT    NOT NULL DEFAULT '',
    symbol       TEXT    NOT NULL DEFAULT '',
    published_at TEXT    NOT NULL,
    fetched_at   REAL    NOT NULL,
    url          TEXT    NOT NULL DEFAULT '',
    title        TEXT    NOT NULL DEFAULT '',
    summary      TEXT    NOT NULL DEFAULT '',
    body         TEXT    NOT NULL DEFAULT ''
) STRICT;

CREATE INDEX IF NOT EXISTS idx_documents_published
    ON documents (published_at DESC, fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_documents_symbol_published
    ON documents (symbol, published_at DESC);
"""


def _migration_v18_documents(conn: sqlite3.Connection) -> None:
    """The archive that makes `as_of` news readable instead of withheld."""
    apply_statements(conn, _DOCUMENTS_SQL)
    log.info("db migration v18: document archive ready")


def _migration_v19_memo_owner(conn: sqlite3.Connection) -> None:
    """Give memos the memory-partition bucket every other user-facing table has.

    v9 predates ``_USER_SCOPE_TABLES`` being applied to later tables, so a memo had
    no ``owner_user`` at all; the store's fixed column list would have dropped it
    even if a caller passed one.
    """
    if table_exists(conn, "memos") and "owner_user" not in table_columns(conn, "memos"):
        conn.execute("ALTER TABLE memos ADD COLUMN owner_user TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memos_owner_user ON memos(owner_user)")
    log.info("db migration v19: memo owner bucket ready")


def _migration_v20_dag_owner(conn: sqlite3.Connection) -> None:
    """Give DAG plans/runs the memory-partition bucket (v11 predates the sweep)."""
    for table in ("dag_plans", "dag_runs"):
        if table_exists(conn, table) and "owner_user" not in table_columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN owner_user TEXT NOT NULL DEFAULT ''")
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_owner_user ON {table}(owner_user)")
    log.info("db migration v20: DAG owner bucket ready")


def _migration_v21_eval_owner(conn: sqlite3.Connection) -> None:
    """Give evaluation grids the memory-partition bucket (v17 predates the sweep)."""
    if table_exists(conn, "agent_eval_runs") and "owner_user" not in table_columns(conn, "agent_eval_runs"):
        conn.execute(
            "ALTER TABLE agent_eval_runs ADD COLUMN owner_user TEXT NOT NULL DEFAULT ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_eval_runs_owner_user "
            "ON agent_eval_runs(owner_user)"
        )
    log.info("db migration v21: eval owner bucket ready")


# ------------------------------- v22: watchlists ------------------------------

# A watchlist is personal, so the partition bucket is part of its primary key:
# two users may both have a list called "Tech". `seq` keeps insertion order.
_WATCHLISTS_SQL = """
CREATE TABLE IF NOT EXISTS watchlists (
    owner_user TEXT NOT NULL DEFAULT '',
    name       TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    color      TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    symbols    TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (owner_user, name)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_watchlists_seq ON watchlists(seq);
"""


def _migration_v22_watchlists(conn: sqlite3.Connection) -> None:
    """Move watchlists from one global JSON file into the partitioned store."""
    apply_statements(conn, _WATCHLISTS_SQL)
    log.info("db migration v22: watchlists table ready")


_PORTFOLIO_SQL = """
CREATE TABLE IF NOT EXISTS portfolio_policy (
    owner_user  TEXT NOT NULL DEFAULT '',
    version     INTEGER NOT NULL DEFAULT 1,
    updated_at  REAL NOT NULL DEFAULT 0,
    doc         TEXT NOT NULL,
    PRIMARY KEY (owner_user)
) STRICT;

CREATE TABLE IF NOT EXISTS positions_ledger (
    id           TEXT PRIMARY KEY,
    seq          INTEGER NOT NULL,
    owner_user   TEXT NOT NULL DEFAULT '',
    broker       TEXT NOT NULL DEFAULT 'alpaca',
    account_mode TEXT NOT NULL DEFAULT 'paper',
    tradable     INTEGER NOT NULL DEFAULT 1,
    symbol       TEXT NOT NULL,
    bucket       TEXT NOT NULL DEFAULT 'satellite',
    status       TEXT NOT NULL DEFAULT 'pending',
    idea_id      TEXT NOT NULL DEFAULT '',
    plan_id      TEXT NOT NULL DEFAULT '',
    session_id   TEXT NOT NULL DEFAULT '',
    setup_type   TEXT NOT NULL DEFAULT '',
    thesis       TEXT NOT NULL DEFAULT '',
    invalidation TEXT NOT NULL DEFAULT '',
    entry_plan   REAL,
    stop_plan    REAL,
    target_plan  REAL,
    horizon_days INTEGER,
    opened_at    REAL,
    closed_at    REAL,
    qty          REAL NOT NULL DEFAULT 0,
    avg_entry    REAL,
    avg_exit     REAL,
    realized_pl  REAL,
    r_multiple   REAL,
    exit_reason  TEXT NOT NULL DEFAULT '',
    doc          TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_positions_ledger_seq ON positions_ledger(seq);
CREATE INDEX IF NOT EXISTS idx_positions_ledger_owner ON positions_ledger(owner_user, status);
CREATE INDEX IF NOT EXISTS idx_positions_ledger_symbol ON positions_ledger(symbol);

CREATE TABLE IF NOT EXISTS ledger_orders (
    client_order_id TEXT PRIMARY KEY,
    ledger_id       TEXT NOT NULL,
    broker_order_id TEXT NOT NULL DEFAULT '',
    role            TEXT NOT NULL DEFAULT 'entry',
    status          TEXT NOT NULL DEFAULT 'pending',
    qty             REAL NOT NULL DEFAULT 0,
    filled_qty      REAL NOT NULL DEFAULT 0,
    price           REAL,
    submitted_at    REAL,
    filled_at       REAL,
    raw             TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_ledger_orders_ledger ON ledger_orders(ledger_id);

CREATE TABLE IF NOT EXISTS ledger_events (
    id        TEXT PRIMARY KEY,
    seq       INTEGER NOT NULL,
    ledger_id TEXT NOT NULL,
    ts        REAL NOT NULL,
    kind      TEXT NOT NULL,
    payload   TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_ledger_events_ledger ON ledger_events(ledger_id, seq);
"""


def _migration_v23_portfolio(conn: sqlite3.Connection) -> None:
    """Portfolio policy + the position ledger (plan P1-1/P1-2).

    The ledger is the missing link between an idea and a fill: every order gets a
    ``client_order_id`` and a ledger row, so a fill can be attributed to the thesis, the
    stop and the plan that produced it. ``tradable = 0`` marks an imported external holding
    (the Questrade core sleeve): it counts toward NAV and the bucket bands but is never
    ordered.
    """
    apply_statements(conn, _PORTFOLIO_SQL)
    log.info("db migration v23: portfolio policy + position ledger ready")


_EXECUTION_SQL = """
CREATE TABLE IF NOT EXISTS execution_state (
    owner_user             TEXT PRIMARY KEY,
    halted                 INTEGER NOT NULL DEFAULT 0,
    halted_at              REAL,
    halt_reason            TEXT NOT NULL DEFAULT '',
    armed_at               REAL,
    armed_until            REAL,
    armed_by               TEXT NOT NULL DEFAULT '',
    account_last4          TEXT NOT NULL DEFAULT '',
    live_max_order_notional REAL,
    live_max_orders_per_day INTEGER,
    orders_today           INTEGER NOT NULL DEFAULT 0,
    orders_today_date      TEXT NOT NULL DEFAULT '',
    doc                    TEXT NOT NULL DEFAULT '{}'
) STRICT;
"""


def _migration_v24_execution(conn: sqlite3.Connection) -> None:
    """Execution arming + kill switch (plan P4-2, needed earlier by the OMS)."""
    apply_statements(conn, _EXECUTION_SQL)
    log.info("db migration v24: execution state ready")


_INTENTS_SQL = """
CREATE TABLE IF NOT EXISTS order_intents (
    id              TEXT PRIMARY KEY,
    owner_user      TEXT NOT NULL DEFAULT '',
    created_at      REAL NOT NULL DEFAULT 0,
    expires_at      REAL NOT NULL DEFAULT 0,
    action          TEXT NOT NULL,
    mode            TEXT NOT NULL DEFAULT 'paper',
    payload         TEXT NOT NULL DEFAULT '{}',
    sized           TEXT NOT NULL DEFAULT '{}',
    status          TEXT NOT NULL DEFAULT 'pending',
    actor           TEXT NOT NULL DEFAULT '',
    reason          TEXT NOT NULL DEFAULT '',
    result          TEXT NOT NULL DEFAULT '{}',
    claimed_at      REAL,
    sent_at         REAL,
    nonce_burned_at REAL,
    doc             TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_order_intents_status ON order_intents(status, created_at);
"""


def _migration_v25_intents(conn: sqlite3.Connection) -> None:
    """Order intents (review #2, Q0-1).

    A notification button must carry a short id, not an idea: Telegram caps ``callback_data`` at
    64 bytes, and the whole idea does not fit. The intent also gives approval a lifecycle
    (pending → queued → sent / refused / stale / expired) and an atomic claim, so a double tap
    cannot place two orders.
    """
    apply_statements(conn, _INTENTS_SQL)
    log.info("db migration v25: order intents ready")


_REVIEW2_SQL = """
CREATE TABLE IF NOT EXISTS ledger_lots (
    id          TEXT PRIMARY KEY,
    ledger_id   TEXT NOT NULL,
    opened_at   REAL NOT NULL DEFAULT 0,
    qty         REAL NOT NULL DEFAULT 0,
    price       REAL,
    closed_qty  REAL NOT NULL DEFAULT 0,
    realized_pl REAL,
    source_order TEXT NOT NULL DEFAULT '',
    doc         TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_ledger_lots_ledger ON ledger_lots(ledger_id, opened_at);

CREATE TABLE IF NOT EXISTS nav_history (
    owner_user      TEXT NOT NULL DEFAULT '',
    date            TEXT NOT NULL,
    household_nav   REAL NOT NULL DEFAULT 0,
    tradable_equity REAL,
    by_bucket       TEXT NOT NULL DEFAULT '{}',
    benchmark_close REAL,
    fx              REAL,
    notes           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (owner_user, date)
) STRICT;

CREATE TABLE IF NOT EXISTS reconcile_issues (
    id         TEXT PRIMARY KEY,
    ts         REAL NOT NULL DEFAULT 0,
    kind       TEXT NOT NULL,
    symbol     TEXT NOT NULL DEFAULT '',
    ledger_id  TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    resolved_at REAL
) STRICT;
CREATE INDEX IF NOT EXISTS idx_reconcile_issues_ts ON reconcile_issues(ts);

CREATE TABLE IF NOT EXISTS tradable_assets (
    symbol       TEXT PRIMARY KEY,
    tradable     INTEGER NOT NULL DEFAULT 1,
    fractionable INTEGER NOT NULL DEFAULT 0,
    shortable    INTEGER NOT NULL DEFAULT 0,
    asset_class  TEXT NOT NULL DEFAULT '',
    exchange     TEXT NOT NULL DEFAULT '',
    updated_at   REAL NOT NULL DEFAULT 0
) STRICT;

CREATE TABLE IF NOT EXISTS setup_stats (
    setup        TEXT NOT NULL,
    regime       TEXT NOT NULL DEFAULT 'any',
    horizon      INTEGER NOT NULL DEFAULT 0,
    n            INTEGER NOT NULL DEFAULT 0,
    win_rate     REAL,
    wilson_lo    REAL,
    wilson_hi    REAL,
    avg_r        REAL,
    expectancy_r REAL,
    mfe_r        REAL,
    mae_r        REAL,
    as_of        REAL NOT NULL DEFAULT 0,
    note         TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (setup, regime, horizon)
) STRICT;
"""


def _migration_v26_review2(conn: sqlite3.Connection) -> None:
    """Lots, NAV history, reconcile issues, tradable assets, measured setup stats (Q1/Q2/Q5)."""
    apply_statements(conn, _REVIEW2_SQL)
    # `initial_stop` must be immutable: tightening a stop must not inflate R on a later close.
    try:
        conn.execute("ALTER TABLE positions_ledger ADD COLUMN initial_stop REAL")
    except sqlite3.OperationalError:
        pass  # already added
    log.info("db migration v26: lots, NAV history, reconcile issues, setup stats ready")


_STANCE_SQL = """
CREATE TABLE IF NOT EXISTS stance_state (
    owner_user TEXT PRIMARY KEY,
    stance     TEXT NOT NULL DEFAULT 'neutral',
    streak     INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    doc        TEXT NOT NULL DEFAULT '{}'
) STRICT;
"""


def _migration_v27_stance(conn: sqlite3.Connection) -> None:
    """Allocation stance with hysteresis (review #2 Q2-7).

    The stance is a small amount of state: the current label and how many consecutive sessions
    have agreed. Without the streak a single risk-off print would flip the core dial daily.
    """
    apply_statements(conn, _STANCE_SQL)
    log.info("db migration v27: allocation stance ready")


_SHADOW_SQL = """
CREATE TABLE IF NOT EXISTS shadow_ideas (
    id          TEXT PRIMARY KEY,
    owner_user  TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL DEFAULT 0,
    plan_id     TEXT NOT NULL DEFAULT '',
    symbol      TEXT NOT NULL,
    action      TEXT NOT NULL DEFAULT 'open',
    setup_type  TEXT NOT NULL DEFAULT '',
    bucket      TEXT NOT NULL DEFAULT 'satellite',
    entry       REAL,
    stop        REAL,
    target      REAL,
    horizon_days INTEGER,
    status      TEXT NOT NULL DEFAULT 'open',
    outcome_r   REAL,
    outcome     TEXT NOT NULL DEFAULT '',
    evaluated_at REAL,
    reason      TEXT NOT NULL DEFAULT '',
    doc         TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_shadow_ideas_status ON shadow_ideas(status, created_at);
"""


def _migration_v28_shadow(conn: sqlite3.Connection) -> None:
    """Shadow ideas (review #2 Q5-2): the trades the desk proposed and you did not take.

    Without them the scoreboard compares taken trades only, so it cannot tell whether the filters
    and the skips add value or destroy it.
    """
    apply_statements(conn, _SHADOW_SQL)
    log.info("db migration v28: shadow ideas ready")


_TELEGRAM_SQL = """
CREATE TABLE IF NOT EXISTS telegram_sessions (
    session_id     TEXT PRIMARY KEY,
    chat_id        TEXT NOT NULL,
    owner_user     TEXT NOT NULL DEFAULT '',
    title          TEXT NOT NULL DEFAULT '',
    started_at     REAL NOT NULL DEFAULT 0,
    last_active_at REAL NOT NULL DEFAULT 0,
    expires_at     REAL NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'live'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_telegram_sessions_chat ON telegram_sessions(chat_id, last_active_at);
CREATE TABLE IF NOT EXISTS telegram_messages (
    id         TEXT PRIMARY KEY,
    chat_id    TEXT NOT NULL,
    update_id  INTEGER,
    message_id INTEGER,
    direction  TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    text       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'received',
    error      TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS idx_telegram_messages_chat ON telegram_messages(chat_id, created_at);
CREATE INDEX IF NOT EXISTS idx_telegram_messages_update ON telegram_messages(update_id);
"""


def _migration_v29_telegram(conn: sqlite3.Connection) -> None:
    """Telegram conversation transport (production bot).

    One row per chat session makes a Telegram conversation continuable and expirable without
    putting transport state in the agent session document; one row per message is the transport
    ledger the user asked for, and its primary key is what makes an update replay idempotent.
    """
    apply_statements(conn, _TELEGRAM_SQL)
    log.info("db migration v29: Telegram sessions and message log ready")


def _migration_v30_skill_tombstones(conn: sqlite3.Connection) -> None:
    """Keep a skill's version history after the skill file is deleted.

    `skills` is the parent of `skill_versions` with ON DELETE CASCADE. The store used to DELETE
    the parent row when a user deleted a skill or a directory disappeared, which erased every
    published version — the opposite of the append-only history rule. A tombstone keeps the row
    and hides it from listings.
    """
    if "deleted_at" not in table_columns(conn, "skills"):
        conn.execute("ALTER TABLE skills ADD COLUMN deleted_at REAL NOT NULL DEFAULT 0")
    log.info("db migration v30: skill tombstones (version history survives deletion)")


def _migration_v31_job_health(conn: sqlite3.Connection) -> None:
    """Give report/skill jobs a 90-minute budget and correct the maintenance run status.

    `maintenance.run` returns ``{ok, note/error}`` and often no ``status``; the scheduler
    defaulted a missing status to ``error``, so a successful backup, funnel or guard was recorded
    as a failed job. Reclassify only maintenance runs with an empty ``error`` — a real exception
    or a refresh-bars failure carries one — and leave `refresh_bars`/`eod_snapshot` failures alone.
    """
    if not table_exists(conn, "cron_jobs"):
        return
    conn.execute(
        "UPDATE cron_jobs SET max_runtime_s = 5400 "
        "WHERE job_kind IN ('report', 'skill') AND max_runtime_s <= 1800"
    )
    if table_exists(conn, "cron_runs"):
        conn.execute(
            "UPDATE cron_runs SET status = CASE "
            "WHEN doc LIKE '%market closed%' OR doc LIKE '%not configured%' THEN 'skipped' "
            "ELSE 'ok' END "
            "WHERE status = 'error' AND error = '' AND job_id IN ("
            "SELECT id FROM cron_jobs WHERE job_kind = 'maintenance' "
            "AND payload NOT LIKE '%refresh_bars%')"
        )
        conn.execute(
            "UPDATE cron_jobs SET last_status = COALESCE(("
            "SELECT r.status FROM cron_runs r WHERE r.job_id = cron_jobs.id "
            "ORDER BY r.seq DESC LIMIT 1), last_status), "
            "error_streak = CASE WHEN COALESCE(("
            "SELECT r.status FROM cron_runs r WHERE r.job_id = cron_jobs.id "
            "ORDER BY r.seq DESC LIMIT 1), '') = 'error' THEN error_streak ELSE 0 END "
            "WHERE job_kind = 'maintenance' AND last_status = 'error'"
        )
    log.info("db migration v31: job runtime budgets and maintenance run status")


def _migration_v32_ledger_indexes(conn: sqlite3.Connection) -> None:
    """Index broker_order_id and active ledger lookups for fast fill/reconcile queries."""
    if table_exists(conn, "ledger_orders"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ledger_orders_broker_id ON ledger_orders(broker_order_id)"
        )
    if table_exists(conn, "positions_ledger"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_positions_ledger_active_lookup "
            "ON positions_ledger(owner_user, broker, account_mode, symbol, status)"
        )
    log.info("db migration v32: ledger_orders and positions_ledger lookup indexes ready")


_V33_SQL = """
CREATE TABLE IF NOT EXISTS corporate_actions (
    id          TEXT PRIMARY KEY,
    symbol      TEXT NOT NULL,
    action_type TEXT NOT NULL,
    ex_date     TEXT NOT NULL,
    ratio       REAL,
    cash_amount REAL,
    source      TEXT NOT NULL DEFAULT '',
    applied_at  REAL,
    doc         TEXT NOT NULL DEFAULT '{}'
) STRICT;
CREATE INDEX IF NOT EXISTS idx_corporate_actions_sym_date ON corporate_actions(symbol, ex_date);

CREATE TABLE IF NOT EXISTS edgar_cache (
    cache_key  TEXT PRIMARY KEY,
    fetched_at REAL NOT NULL,
    payload    TEXT NOT NULL
) STRICT;
"""


def _migration_v33_corporate_actions_and_edgar_cache(conn: sqlite3.Connection) -> None:
    """Add corporate actions table, SEC EDGAR cache table, and intraday doc timestamps."""
    apply_statements(conn, _V33_SQL)
    if table_exists(conn, "documents") and "published_ts" not in table_columns(conn, "documents"):
        conn.execute("ALTER TABLE documents ADD COLUMN published_ts TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_documents_pub_ts ON documents(published_ts)")
    log.info("db migration v33: corporate_actions, edgar_cache, and documents.published_ts ready")


_PAT_SQL = """
CREATE TABLE IF NOT EXISTS personal_access_tokens (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    username     TEXT NOT NULL,
    role         TEXT NOT NULL DEFAULT 'member',
    name         TEXT NOT NULL DEFAULT '',
    token_hash   TEXT NOT NULL UNIQUE,
    scopes       TEXT NOT NULL DEFAULT 'read',
    expires_at   REAL NOT NULL DEFAULT 0,
    last_used_at REAL NOT NULL DEFAULT 0,
    created_at   REAL NOT NULL DEFAULT 0,
    revoked_at   REAL NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS idx_pat_user ON personal_access_tokens(user_id, created_at DESC);
"""








def _migration_v42_order_idea_provenance(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE ledger_orders ADD COLUMN plan_id TEXT NOT NULL DEFAULT ''")
    conn.execute("ALTER TABLE ledger_orders ADD COLUMN idea_id TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX idx_ledger_orders_plan_idea ON ledger_orders(plan_id, idea_id)")








_EXT_PLUGINS_V54_SQL = """
CREATE TABLE IF NOT EXISTS ext_plugins (
    slug          TEXT PRIMARY KEY,
    version       TEXT NOT NULL,
    tier          TEXT NOT NULL DEFAULT 'optional',
    enabled       INTEGER NOT NULL DEFAULT 0,
    source        TEXT NOT NULL DEFAULT 'local',
    install_path  TEXT NOT NULL,
    sha256_tree   TEXT,
    verified_at   TEXT,
    verify_status TEXT,
    last_error    TEXT,
    updated_at    TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS ext_plugin_settings (
    slug       TEXT NOT NULL,
    key        TEXT NOT NULL,
    value_json TEXT NOT NULL,
    is_secret  INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    updated_by TEXT,
    PRIMARY KEY (slug, key)
) STRICT;

CREATE TABLE IF NOT EXISTS ext_plugin_kv (
    slug       TEXT NOT NULL,
    key        TEXT NOT NULL,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (slug, key)
) STRICT;

CREATE TABLE IF NOT EXISTS ext_evidence_packets (
    packet_id     TEXT PRIMARY KEY,
    session_id    TEXT,
    plugin_slug   TEXT NOT NULL,
    tool          TEXT NOT NULL,
    kind          TEXT NOT NULL,
    symbol        TEXT,
    metric        TEXT NOT NULL,
    value_json    TEXT NOT NULL,
    unit          TEXT NOT NULL,
    observed_at   TEXT,
    available_at  TEXT,
    retrieved_at  TEXT NOT NULL,
    source        TEXT NOT NULL,
    calibrated    INTEGER NOT NULL DEFAULT 1,
    payload_json  TEXT NOT NULL,
    sha256_digest TEXT NOT NULL
) STRICT;

CREATE INDEX IF NOT EXISTS idx_ext_evidence_session ON ext_evidence_packets (session_id);
CREATE INDEX IF NOT EXISTS idx_ext_evidence_symbol_metric ON ext_evidence_packets (symbol, metric);
"""


def _migration_v54_ext_plugins(conn: sqlite3.Connection) -> None:
    """Create extension plugin state, settings, KV, and evidence packet tables."""
    apply_statements(conn, _EXT_PLUGINS_V54_SQL)
    log.info("db migration v54: ext_plugins, ext_plugin_settings, ext_plugin_kv, ext_evidence_packets ready")


def _migration_v36_personal_access_tokens(conn: sqlite3.Connection) -> None:
    """Create Personal Access Tokens table for scoped CLI / MCP auth (v1.0)."""
    apply_statements(conn, _PAT_SQL)
    log.info("db migration v36: personal_access_tokens table ready")








_MIGRATIONS: dict[int, Any] = {
    2: _migration_v2_strict_tables,
    3: _migration_v3_experiments,
    4: _migration_v4_agent_sessions,
    5: _migration_v5_agent_session_report,
    6: _migration_v6_plans,
    7: _migration_v7_memory_stores,
    8: _migration_v8_multiuser,
    9: _migration_v9_memos,
    10: _migration_v10_learning_doc,
    11: _migration_v11_dag,
    12: _migration_v12_audit,
    13: _migration_v13_econ,
    14: _migration_v14_econ_calibration,
    15: _migration_v15_harness,
    16: _migration_v16_data_telemetry,
    17: _migration_v17_agent_eval,
    18: _migration_v18_documents,
    19: _migration_v19_memo_owner,
    20: _migration_v20_dag_owner,
    21: _migration_v21_eval_owner,
    22: _migration_v22_watchlists,
    23: _migration_v23_portfolio,
    24: _migration_v24_execution,
    25: _migration_v25_intents,
    26: _migration_v26_review2,
    27: _migration_v27_stance,
    28: _migration_v28_shadow,
    29: _migration_v29_telegram,
    30: _migration_v30_skill_tombstones,
    31: _migration_v31_job_health,
    32: _migration_v32_ledger_indexes,
    33: _migration_v33_corporate_actions_and_edgar_cache,
    36: _migration_v36_personal_access_tokens,
    41: lambda conn: conn.execute("""
        CREATE TABLE nav_cash_flows (
            owner_user TEXT NOT NULL,
            date TEXT NOT NULL,
            household_flow REAL NOT NULL,
            active_flow REAL NOT NULL,
            reference TEXT NOT NULL,
            recorded_at REAL NOT NULL,
            PRIMARY KEY (owner_user, date),
            FOREIGN KEY (owner_user, date) REFERENCES nav_history(owner_user, date)
        ) STRICT
    """),
    42: _migration_v42_order_idea_provenance,
    47: lambda conn: apply_statements(conn, """
        CREATE TABLE memo_revisions (
            memo_id TEXT NOT NULL REFERENCES memos(id) ON DELETE CASCADE,
            revision INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            status TEXT NOT NULL,
            plan_id TEXT NOT NULL,
            saved_at TEXT NOT NULL,
            owner_user TEXT NOT NULL,
            doc TEXT NOT NULL,
            baseline INTEGER NOT NULL CHECK (baseline IN (0, 1)),
            PRIMARY KEY (memo_id, revision)
        ) STRICT;
        CREATE INDEX memo_revisions_ticker_date ON memo_revisions (symbol, saved_at);
        INSERT INTO memo_revisions
            (memo_id, revision, symbol, status, plan_id, saved_at, owner_user, doc, baseline)
        SELECT id, 1, UPPER(symbol), status, plan_id, COALESCE(NULLIF(updated_at, ''), created_at), owner_user, doc, 1
        FROM memos;
    """),
    # Earlier versions saved zone-less provider times as UTC. The original
    # offset cannot be recovered, so these rows retain day-level precision.
    51: lambda conn: conn.execute("UPDATE documents SET published_ts = '' WHERE published_ts <> ''"),
    54: _migration_v54_ext_plugins,
}


def migrate(conn: sqlite3.Connection) -> int:
    """Bring an open database up to CURRENT_SCHEMA_VERSION; returns the final version.

    No-op when already current. Steps live in :data:`_MIGRATIONS` so each
    version bump runs exactly once, oldest first.
    """
    version = get_schema_version(conn)
    if version > CURRENT_SCHEMA_VERSION:
        raise RuntimeError(
            f"database schema v{version} is newer than supported v{CURRENT_SCHEMA_VERSION}"
        )
    for next_version in range(version + 1, CURRENT_SCHEMA_VERSION + 1):
        handler = _MIGRATIONS.get(next_version)
        # SQLite DDL is transactional, but Python's sqlite3 legacy mode does not
        # open a transaction for it, so a crash between DROP and RENAME used to
        # persist (the v8 rebuild could lose every user). A savepoint per step makes
        # the handler and its version row one unit, and nests safely if the caller
        # already has a transaction open.
        savepoint = f"migration_v{next_version}"
        conn.execute(f"SAVEPOINT {savepoint}")
        try:
            if handler is not None:
                handler(conn)
            set_schema_version(conn, next_version)
            conn.execute(f"RELEASE {savepoint}")
        except BaseException:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")
            raise
    return get_schema_version(conn)


def init_schema(conn: sqlite3.Connection) -> None:
    """Create all tables (idempotent) then run pending migrations."""
    if conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'reader_schema_version'").fetchone():
        raise RuntimeError("The desk service requires its own database.")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='publications'").fetchone():
        raise RuntimeError("Use a separate Core database or migrate a copy of the combined desk first.")
    apply_statements(conn, _SCHEMA_VERSION_SQL)
    for name in _TABLE_DEFS:
        conn.execute(create_table_sql(name))
    migrate(conn)


def init_db(path: str | Path | DatabaseTarget | None = None) -> Path:
    """Convenience: ensure schema on ``path`` (or default); returns the path."""
    target = database_target(path)
    with connect(target) as conn:
        init_schema(conn)
    if target.path is None:
        raise ValueError(f"database target {target.describe()!r} has no file path")
    return target.path


# Schema is created once per database per process. `_connect_ready` used to run
# the whole DDL script plus a migration check on every call — pure overhead once
# the tables exist, and measurable now that there are a dozen of them.
_SCHEMA_READY: set[str] = set()
_SCHEMA_LOCK = threading.Lock()


def reset_schema_ready() -> None:
    """Forget that a database's schema was ensured (call after restoring a `.db` file).

    Without this, a restore in place kept the process's "already current" mark and skipped
    migrations on a database that may be older than the running build.
    """
    with _SCHEMA_LOCK:
        _SCHEMA_READY.clear()
    with _JOURNAL_LOCK:
        _JOURNAL_SET.clear()


@contextmanager
def _connect_ready(path: str | Path | DatabaseTarget | None = None) -> Iterator[sqlite3.Connection]:
    """Internal connect() that guarantees the schema exists first.

    The schema is ensured once per resolved target per process, so a per-test
    database still gets its own schema while a repeated helper call is just a
    connection.
    """
    target = database_target(path)
    key = target.describe()
    if key not in _SCHEMA_READY:
        with _SCHEMA_LOCK:
            if key not in _SCHEMA_READY:
                with connect(target) as conn:
                    init_schema(conn)
                _SCHEMA_READY.add(key)
    with connect(target) as conn:
        yield conn


def connect_ready(
    path: str | Path | DatabaseTarget | None = None,
) -> AbstractContextManager[sqlite3.Connection]:
    """Public alias for :func:`_connect_ready` — a connection with the schema ensured.

    Stores that own tables outside this module (the auth session store, for one)
    need a connection that is usable on a brand-new database, not just an open one.
    """
    return _connect_ready(path)


# ------------------------------------------------- legacy (JSON) imports ----

def legacy_import_done(conn: sqlite3.Connection, key: str) -> bool:
    """True when a one-time import identified by ``key`` already ran."""
    row = conn.execute(
        "SELECT 1 FROM legacy_imports WHERE key = :key", {"key": key}
    ).fetchone()
    return row is not None


def record_legacy_import(conn: sqlite3.Connection, key: str, rows: int) -> None:
    """Record that ``key`` was imported (idempotency ledger for JSON stores)."""
    conn.execute(
        "INSERT INTO legacy_imports (key, imported_at, rows) VALUES (:key, :at, :rows) "
        "ON CONFLICT(key) DO UPDATE SET imported_at = excluded.imported_at, rows = excluded.rows",
        {"key": key, "at": _iso(_utcnow()), "rows": int(rows)},
    )


def insert_many(
    conn: sqlite3.Connection,
    table: str,
    rows: list[Mapping[str, Any]],
    *,
    chunk: int = 500,
) -> int:
    """Bulk-insert mappings into ``table`` using named parameters.

    ``table`` and the column list come from the caller's own schema (module
    constants), never from user input. Rows are chunked so a large legacy
    import does not build one enormous statement.
    """
    if not rows:
        return 0
    columns = list(rows[0].keys())
    column_sql = ", ".join(columns)
    value_sql = ", ".join(f":{c}" for c in columns)
    statement = f"INSERT INTO {table} ({column_sql}) VALUES ({value_sql})"
    written = 0
    for start in range(0, len(rows), chunk):
        batch = rows[start : start + chunk]
        conn.executemany(statement, [{c: row.get(c) for c in columns} for row in batch])
        written += len(batch)
    return written


def _user_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


# ---------------------------------------------------------------- users ----

def create_user(
    email: str,
    password_hash: str,
    display_name: str | None = None,
    role: str = "owner",
    *,
    username: str | None = None,
    path: str | Path | None = None,
) -> dict[str, Any]:
    """Insert a user; raises ValueError when the email or username is taken.

    ``username`` defaults to the email: the v1 callers had no username column to
    fill, and the multi-user flow passes one explicitly.
    """
    email_clean = email.strip().lower()
    username_clean = (username or email).strip()
    now = _iso(_utcnow())
    try:
        with _connect_ready(path) as conn:
            conn.execute(
                "INSERT INTO users "
                "(id, username, email, display_name, password_hash, role, created_at, updated_at) "
                "VALUES (:id, :username, :email, :display_name, :password_hash, :role, :now, :now)",
                {
                    "id": uuid.uuid4().hex,
                    "username": username_clean,
                    "email": email_clean or None,
                    # v8 made display_name NOT NULL DEFAULT '', so an explicit None
                    # from the v1 signature must be coerced rather than inserted.
                    "display_name": display_name or "",
                    "password_hash": password_hash,
                    "role": role,
                    "now": now,
                },
            )
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"email already registered: {email}") from exc
    user = get_user_by_username(username_clean, path=path)
    assert user is not None
    return user


def get_user_by_email(email: str, *, path: str | Path | None = None) -> dict[str, Any] | None:
    """Fetch one user by exact (case-normalized) email, else None."""
    with _connect_ready(path) as conn:
        row = conn.execute(
            f"SELECT {_USER_COLUMNS} FROM users WHERE email = :email",
            {"email": email.strip().lower()},
        ).fetchone()
    return _user_dict(row) if row else None


def get_user(user_id: str, *, path: str | Path | None = None) -> dict[str, Any] | None:
    """Fetch one user by id, else None."""
    with _connect_ready(path) as conn:
        row = conn.execute(
            f"SELECT {_USER_COLUMNS} FROM users WHERE id = :id", {"id": user_id}
        ).fetchone()
    return _user_dict(row) if row else None


# 'owner' is the v1 role name and still counts as an admin, so a database created
# before v8 keeps working without rewriting anybody's row.
ADMIN_ROLES = ("admin", "owner")


def get_user_by_username(
    username: str, *, path: str | Path | None = None
) -> dict[str, Any] | None:
    """Fetch one user by username (case-insensitive), else None.

    Case-insensitive because a username is typed by hand at the login prompt and
    "Alice" versus "alice" should not become two accounts.
    """
    with _connect_ready(path) as conn:
        row = conn.execute(
            f"SELECT {_USER_COLUMNS} FROM users WHERE lower(username) = :username",
            {"username": username.strip().lower()},
        ).fetchone()
    return _user_dict(row) if row else None


def list_users(*, path: str | Path | None = None) -> list[dict[str, Any]]:
    """Every user: admins first, then alphabetical (stable for the admin UI)."""
    with _connect_ready(path) as conn:
        rows = conn.execute(
            f"SELECT {_USER_COLUMNS} FROM users ORDER BY "
            "CASE WHEN lower(role) IN ('admin', 'owner') THEN 0 ELSE 1 END, lower(username)"
        ).fetchall()
    return [_user_dict(row) for row in rows]


def count_admins(*, path: str | Path | None = None) -> int:
    """How many enabled admins exist — used to refuse removing the last way in."""
    with _connect_ready(path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM users "
            "WHERE lower(role) IN ('admin', 'owner') AND disabled = 0"
        ).fetchone()
    return int(row["n"])


def update_user(
    user_id: str,
    *,
    display_name: str | None = None,
    role: str | None = None,
    disabled: bool | None = None,
    must_change_password: bool | None = None,
    password_hash: str | None = None,
    touch_login: bool = False,
    path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Patch only the fields actually supplied; returns the new row, else None.

    Nothing is defaulted here on purpose: a caller omitting ``password_hash`` must
    not clear it.
    """
    sets: list[str] = []
    params: dict[str, Any] = {"id": user_id}
    if display_name is not None:
        sets.append("display_name = :display_name")
        params["display_name"] = display_name
    if role is not None:
        sets.append("role = :role")
        params["role"] = role
    if disabled is not None:
        sets.append("disabled = :disabled")
        params["disabled"] = 1 if disabled else 0
    if must_change_password is not None:
        sets.append("must_change_password = :must_change_password")
        params["must_change_password"] = 1 if must_change_password else 0
    if password_hash is not None:
        sets.append("password_hash = :password_hash")
        params["password_hash"] = password_hash
    params["now"] = _iso(_utcnow())
    sets.append("updated_at = :now")
    if touch_login:
        sets.append("last_login_at = :now")
    with _connect_ready(path) as conn:
        cur = conn.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = :id", params)
        if cur.rowcount == 0:
            return None
    return get_user(user_id, path=path)


def delete_user(user_id: str, *, path: str | Path | None = None) -> bool:
    """Delete one user and every session they hold; True when a row was removed."""
    with _connect_ready(path) as conn:
        conn.execute("DELETE FROM sessions WHERE user_id = :id", {"id": user_id})
        cur = conn.execute("DELETE FROM users WHERE id = :id", {"id": user_id})
    return cur.rowcount > 0


# ------------------------------------------------------------- sessions ----

def create_session(
    user_id: str,
    ttl_seconds: float,
    *,
    now: float | None = None,
    path: str | Path | None = None,
) -> str:
    """Create a session row for ``user_id``; returns the RAW token (client-facing).

    Only the sha256 hash is persisted. Raises IntegrityError when the user
    does not exist (FK enforcement). ``now`` (epoch seconds) overrides the wall
    clock — the auth store uses it so tests can travel in time.
    """
    raw_token, token_hash = auth.new_session_token()
    now_dt = _utcnow() if now is None else datetime.fromtimestamp(float(now), tz=timezone.utc)
    expires = now_dt + timedelta(seconds=ttl_seconds)
    with _connect_ready(path) as conn:
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES "
            "(:token_hash, :user_id, :created_at, :expires_at)",
            {
                "token_hash": token_hash,
                "user_id": user_id,
                "created_at": _iso(now_dt),
                "expires_at": _iso(expires),
            },
        )
    return raw_token


def validate_session(
    token: str,
    *,
    now: float | None = None,
    path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Resolve a raw session token to its user dict; None if unknown/expired.

    A disabled account fails closed here, so disabling somebody ends their
    sessions immediately rather than at the next login.
    """
    token_hash = auth.hash_token(token)
    user_cols = ", ".join(f"u.{c} AS {c}" for c in _USER_COLUMNS.split(", "))
    with _connect_ready(path) as conn:
        row = conn.execute(
            f"SELECT {user_cols}, s.expires_at AS expires_at FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash = :token_hash",
            {"token_hash": token_hash},
        ).fetchone()
    if row is None:
        return None
    try:
        expires_at = datetime.fromisoformat(row["expires_at"])
    except ValueError:
        log.warning("session row has unparsable expires_at; treating as expired")
        return None
    current = _utcnow() if now is None else datetime.fromtimestamp(float(now), tz=timezone.utc)
    if expires_at <= current:
        return None
    user = _user_dict({k: row[k] for k in row.keys() if k != "expires_at"})
    if int(user.get("disabled") or 0):
        return None
    return user


def purge_expired_sessions(*, now: float | None = None, path: str | Path | None = None) -> int:
    """Drop expired session rows; returns how many were removed."""
    current = _utcnow() if now is None else datetime.fromtimestamp(float(now), tz=timezone.utc)
    with _connect_ready(path) as conn:
        cur = conn.execute(
            "DELETE FROM sessions WHERE expires_at <= :now", {"now": _iso(current)}
        )
    return cur.rowcount


def revoke_session(token: str, *, path: str | Path | None = None) -> bool:
    """Delete the session matching a raw token; True when a row was removed."""
    token_hash = auth.hash_token(token)
    with _connect_ready(path) as conn:
        cur = conn.execute(
            "DELETE FROM sessions WHERE token_hash = :token_hash", {"token_hash": token_hash}
        )
    return cur.rowcount > 0


def revoke_all_for_user(user_id: str, *, path: str | Path | None = None) -> int:
    """Delete every session for a user (logout-everywhere); returns count."""
    with _connect_ready(path) as conn:
        cur = conn.execute(
            "DELETE FROM sessions WHERE user_id = :user_id", {"user_id": user_id}
        )
    return cur.rowcount


def revoke_other_sessions(
    user_id: str, keep_token: str, *, path: str | Path | None = None
) -> int:
    """Delete every session for a user except the one matching ``keep_token``."""
    keep_hash = auth.hash_token(keep_token)
    with _connect_ready(path) as conn:
        cur = conn.execute(
            "DELETE FROM sessions WHERE user_id = :user_id AND token_hash != :keep_hash",
            {"user_id": user_id, "keep_hash": keep_hash},
        )
    return cur.rowcount


# ------------------------------------------------------------- settings ----

def set_setting(key: str, value: Any, *, path: str | Path | None = None) -> None:
    """Upsert a namespaced JSON setting (e.g. key="agent.ui")."""
    payload = json.dumps(value, ensure_ascii=False, default=str)
    with _connect_ready(path) as conn:
        conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (:key, :value, :updated_at) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            {"key": key, "value": payload, "updated_at": _iso(_utcnow())},
        )


def get_setting(key: str, *, path: str | Path | None = None, default: Any = None) -> Any:
    """Read a namespaced JSON setting; ``default`` when absent/corrupt."""
    with _connect_ready(path) as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = :key", {"key": key}
        ).fetchone()
    if row is None or row["value"] is None:
        return default
    try:
        return json.loads(row["value"])
    except json.JSONDecodeError:
        log.warning("setting %r holds non-JSON value; returning default", key)
        return default
