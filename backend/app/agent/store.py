"""Persistent store for research sessions (SQLite: hybrid document + child logs).

Storage
-------
A session used to be one JSON document under ``data_cache/agent/sessions/``,
rewritten in full by every :meth:`SessionStore.append_event` — 4,340 whole
document rewrites, documents up to 335 KB, and a ``list()`` that parsed all
5.3 MB just to project a summary of 63 sessions.

Sessions now live in SQLite via :mod:`app.core.db`, split three ways:

``agent_sessions``
    one row per session. Everything :meth:`SessionStore.list` /
    :meth:`SessionStore.summary` filter, sort or project on is a real column
    (status, kind, parent, provider, plan_id, runs, created_at, updated_at, the
    brief's title/objective/symbols/strategies/schedule, the report and its
    240-char preview). The bulky remainder of the record — brief, report,
    tool_calls, replay, critique, pending, trade_plan, panel, provenance, lint,
    evidence_*, … — lives in the ``doc`` JSON column, so listing a session never
    reads a blob (``report_preview`` exists exactly so ``list()`` need not touch
    the full report).
``agent_session_events`` / ``agent_session_steps``
    append-only child tables. An append is a single INSERT, so it no longer
    rewrites the document, and :meth:`SessionStore.begin_run` clears the step
    log with a DELETE instead of a rewrite.
``replay`` / ``tool_calls``
    stay in ``doc``: they are replaced wholesale by
    :meth:`SessionStore.set_replay` / ``update()``, never appended to, so they
    are not the write-amplification path.

Every write for one logical operation happens inside a single
``db.connect(...)`` block, so a read-modify-write is one transaction: the old
JSON store's lost-update race (``atomic_write_text`` prevented corruption, not
lost updates) is gone. ``seq`` — the deterministic tiebreak for rows sharing an
``updated_at``, and the step position — is assigned *inside* the INSERT
statement (see :data:`_SESSION_SEQ_EXPR`), never by a preceding SELECT.

A legacy JSON directory is imported once per database, tracked in the
``legacy_imports`` ledger. Constructing the store does not touch the disk: the
schema and the import happen on first use (``_open``).

Constructor convention
----------------------
``SessionStore()``                    → the application database
                                        (``AXIOM_DATABASE_URL``), and the real
                                        ``data_cache/agent/sessions/`` JSON
                                        directory is imported once.
``SessionStore(root=<dir>)``          → an isolated database beside the given
                                        (legacy JSON) directory, importing
                                        nothing: tests use this so the suite can
                                        never pull the user's real sessions in.
``SessionStore(db_path=<file>)``      → the same isolation, named explicitly;
                                        pair it with ``legacy_root=<dir>`` to
                                        import a fixture directory.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.core import db
from app.core.accounts import owner_where
from app.core.config import REPLAY_MODES, load_settings
from app.core.events import bus

log = logging.getLogger("axiom.agent.store")

#: Per-entry cap for the legacy in-document conversation replay in ``standard``
#: mode. See :meth:`SessionStore.set_replay` and ``AXIOM_REPLAY_MODE``.
REPLAY_CAP_CHARS = 1200

# The legacy JSON directory: the one-time import source for the default store.
DEFAULT_ROOT = Path(__file__).resolve().parent.parent.parent / "data_cache" / "agent" / "sessions"

# Statuses that end a session's lifecycle (W5-A): firing "brief.completed" on
# these is best-effort and never blocks or breaks the run itself.
#
# `complete` is what chat wrote before P0 (research wrote `done`), so it is accepted as
# terminal for one release while the writer migrates to `done`. `interrupted` (P5) is a
# run whose lease died: terminal, and resumable — not "still running".
TERMINAL_STATUSES = frozenset({"done", "complete", "error", "failed", "cancelled", "interrupted"})

# Event-log pruning (#6): past 400 events the oldest half collapses into a count
# summary so the tail of detail survives for replay/debugging.
_MAX_EVENTS = 400
_KEEP_EVENTS = 200

# ``report_preview`` length — must match summary()'s slice.
_PREVIEW_CHARS = 240

# Guards one-time schema/legacy setup: panel runs touch stores from threads.
_INIT_LOCK = threading.Lock()

# Document keys promoted to real ``agent_sessions`` columns: they are the row's
# scalar state and are therefore not repeated in the ``doc`` blob.
#
# The reproducibility columns (``app_version``/``git_sha``/``prompt_bundle``) and the
# scheduler's ``last_run_at``/``last_run_provider`` were added by the v12 audit
# migration and are listed here so this store owns them like any other column.
# Without this they would be write-only from SQL's point of view: a value set on the
# document would sit harmlessly in ``doc`` while the real column kept its default,
# which reads back as "never ran" — the exact bug the column exists to prevent.
_COLUMN_KEYS = frozenset(
    {
        "id",
        "created_at",
        "updated_at",
        "status",
        "kind",
        "parent",
        "provider",
        "plan_id",
        "runs",
        "report",
        "app_version",
        "git_sha",
        "prompt_bundle",
        "last_run_at",
        "last_run_provider",
        # v15 (modular harness). `last_error` exists so a failed background run is a
        # SQL filter (`WHERE status='error' AND kind='morning'`), not a scan that has
        # to open every document to read its error event.
        "last_error",
        "last_error_at",
        "active_skills",
        "skill_set_hash",
        "run_lease",
    }
)

#: Columns that are ``REAL NOT NULL`` and must therefore be coerced, not passed
#: through (a missing value becomes 0 via ``_as_float``).
_FLOAT_COLUMN_KEYS = ("last_run_at", "last_error_at")

# Projections of ``brief`` kept as columns so list()/summary() never read a blob.
_BRIEF_COLUMNS = frozenset({"title", "objective", "symbols", "strategies", "schedule"})

# ``seq`` is computed inside the INSERT rather than by a preceding SELECT: a
# separate SELECT opens a read transaction, so two concurrent writers can both
# read the same MAX(seq) before either writes and then collide (and a
# read-then-write upgrade can also fail with "database is locked"). Inline, the
# read and the write are one atomic statement SQLite serialises on the write
# lock. Mirrors ``app.agent.experiments._SEQ_EXPR``.
_SESSION_SEQ_EXPR = "(SELECT COALESCE(MAX(seq), 0) FROM agent_sessions)"
_EVENT_SEQ_EXPR = (
    "(SELECT COALESCE(MAX(seq), 0) FROM agent_session_events WHERE session_id = :session_id)"
)
# Step positions are per session too, and the step's stable audit id is derived
# from that position (make_step_id) inside the same statement.
_STEP_SEQ_EXPR = (
    "(SELECT COALESCE(MAX(seq), 0) FROM agent_session_steps WHERE session_id = :session_id)"
)
_STEP_ID_EXPR = (
    "CASE WHEN :step_id <> '' THEN :step_id "
    f"ELSE :step_prefix || CAST({_STEP_SEQ_EXPR} + 1 AS TEXT) END"
)

_EVENT_INSERT_SQL = (
    "INSERT INTO agent_session_events (session_id, seq, ts, type, message) "
    f"VALUES (:session_id, {_EVENT_SEQ_EXPR} + 1, :ts, :type, :message)"
)
_STEP_INSERT_SQL = (
    "INSERT INTO agent_session_steps (session_id, seq, step_id, ts, tool, payload) "
    f"VALUES (:session_id, {_STEP_SEQ_EXPR} + 1, {_STEP_ID_EXPR}, :ts, :tool, :payload)"
)

# Columns ``list()`` needs: the summary projection, never ``doc`` or ``report``.
_SUMMARY_COLUMNS = (
    "id, seq, created_at, updated_at, status, kind, parent, provider, plan_id, runs, "
    "title, objective, symbols, strategies, schedule, report_preview, "
    "last_error, last_error_at, active_skills"
)

# Newest first, exactly like the old ts sort; ``seq`` breaks ties deterministically.
_LIST_ORDER = (
    "ORDER BY (CASE WHEN updated_at <> 0 THEN updated_at ELSE created_at END) DESC, seq DESC"
)
_LIST_SQL = f"SELECT {_SUMMARY_COLUMNS} FROM agent_sessions {_LIST_ORDER}"

# The scope predicate lives beside its Python twin (accounts.owner_visible) rather
# than once per store, so the two cannot drift. Re-exported under the local name so
# list() and the tests keep referring to one thing.
_owner_where = owner_where


def _set_clause(column: str, raw: str | None, prefix: str, params: dict) -> list[str]:
    """``column IN (:prefix_0, …)`` for a comma-separated filter value.

    ``column`` is always a module constant at the call site, never request input, and
    every *value* is a bound parameter — so ``status=a,b`` cannot alter the query.
    Empty/blank returns no clause, which keeps the unfiltered path byte-identical.
    """
    values = [v.strip() for v in str(raw or "").split(",") if v.strip()]
    if not values:
        return []
    names = []
    for i, value in enumerate(values):
        key = f"_{prefix}_{i}"
        params[key] = value
        names.append(f":{key}")
    return [f"{column} IN ({', '.join(names)})"]


def _pid_alive(pid: int) -> bool:
    """True when a process with ``pid`` exists (best-effort, never raises)."""
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            # Signal zero sends a console control event on Windows.
            import _winapi

            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
            try:
                return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
            finally:
                _winapi.CloseHandle(handle)
        os.kill(pid, 0)
    except PermissionError:
        # The process exists but is not ours — still alive.
        return True
    except (OSError, OverflowError):
        return False
    return True


def _lease_alive(lease: Mapping[str, Any], now: float | None = None) -> bool:
    """A lease is live when it has not expired and its process still exists.

    The pid check is what makes the lease meaningful rather than a timer: a crashed
    process's lease can still be inside its TTL, and only the pid distinguishes "a run is
    happening" from "a run stopped happening".
    """
    try:
        expires = float(lease.get("expires_at") or 0)
        pid = int(lease.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    moment = float(now if now is not None else time.time())
    if expires <= moment:
        return False
    return _pid_alive(pid)


def publish_brief_completed(session: dict) -> None:
    """Emit ``brief.completed`` for a terminal-status session (best-effort).

    Payload: ``{session_id, kind, title, status}``. Any failure is logged and
    swallowed — an event problem must never break a finished brief.
    """
    try:
        bus.publish(
            "brief.completed",
            {
                "session_id": str(session.get("id") or ""),
                "kind": str(session.get("kind") or "research"),
                "title": str((session.get("brief") or {}).get("title") or ""),
                "status": str(session.get("status") or ""),
            },
        )
    except Exception:  # noqa: BLE001 — event failure must never break the brief
        log.exception("Failed to publish brief.completed for session '%s'", session.get("id"))


# ---------------------------------------------------------------------------
# Audit trail: stable research IDs + evidence links (read-only, backward
# compatible — old sessions/plans without stamped ids get them derived).
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"https?://[^\s\"'<>\\]+")


def make_step_id(session_id: str, index: int) -> str:
    """Stable id for a tool step: R-{session8}-{n} (1-based position in steps)."""
    return "R-{}-{}".format(str(session_id)[:8], index)


def _step_id_prefix(session_id: str) -> str:
    """``make_step_id``'s prefix (``R-{session8}-``), kept in one place.

    The step INSERT derives an unstamped step's id from its seq in SQL, so the
    format has to be shared: index 0 is always a single character.
    """
    return make_step_id(session_id, 0)[:-1]


def make_idea_id(scope_id: str, n: int) -> str:
    """Stable id for a trade-plan idea: I-{scope8}-{n}. The scope is the session
    that produced the plan (or the plan id when the plan is standalone)."""
    return "I-{}-{}".format(str(scope_id)[:8], n)


def step_sources(step: dict, limit: int = 10) -> list[str]:
    """Source URLs referenced by a tool step (from its args + result summary),
    deduped in first-seen order."""
    text = json.dumps(step.get("args") or {}, default=str)
    text += " " + str(step.get("summary") or "")
    seen: set[str] = set()
    out: list[str] = []
    for u in _URL_RE.findall(text):
        u = u.rstrip(".,;)]}")
        if u not in seen:
            seen.add(u)
            out.append(u)
        if len(out) >= limit:
            break
    return out


def steps_with_ids(session: dict) -> list[dict]:
    """Session steps with step_id resolved — stamped at append time for new
    sessions, derived from position for older ones. Never raises: a session
    whose ``steps`` is missing or not a list yields [] (D3)."""
    sid = str(session.get("id") or "")
    steps = session.get("steps")
    if not isinstance(steps, list):
        return []
    out = []
    for i, st in enumerate(steps):
        s = dict(st)
        s["step_id"] = str(s.get("step_id") or make_step_id(sid, i + 1))
        s["index"] = i + 1
        out.append(s)
    return out


def link_idea_evidence(idea: dict, steps: list[dict], limit: int = 12) -> list[dict]:
    """Link a trade-plan idea to the tool steps that researched its symbol.
    A step counts when the idea's symbol appears (whole word) in its args."""
    sym = str(idea.get("symbol") or "").strip().upper()
    if not sym:
        return []
    pat = re.compile(r"(?<![A-Z0-9])" + re.escape(sym) + r"(?![A-Z0-9])", re.IGNORECASE)
    links = []
    for st in steps:
        args_text = json.dumps(st.get("args") or {}, default=str)
        if not pat.search(args_text):
            continue
        srcs = step_sources(st, limit=1)
        note = "{} {}".format(st.get("tool", "?"), "ok" if st.get("ok", True) else "failed")
        try:
            dur = float(st.get("duration_s") or 0)
            if dur >= 1:
                note += " in {}s".format(round(dur))
        except (TypeError, ValueError):
            pass
        links.append({
            "step_id": str(st.get("step_id") or ""),
            "tool": st.get("tool", ""),
            "source_url": srcs[0] if srcs else "",
            "note": note,
        })
        if len(links) >= limit:
            break
    return links


def annotate_ideas(ideas, scope_id: str, steps: list[dict] | None = None) -> list[dict]:
    """Return copies of trade-plan ideas with stable idea_id + evidence links.
    Existing ids/links are kept (idempotent); missing ones are derived so old
    plans/sessions without IDs still get a full audit view."""
    steps = steps or []
    out = []
    for i, idea in enumerate(ideas or []):
        if not isinstance(idea, dict):
            continue
        d = dict(idea)
        d["idea_id"] = str(d.get("idea_id") or make_idea_id(scope_id, i + 1))
        ev = d.get("evidence")
        if not (isinstance(ev, list) and ev):
            d["evidence"] = link_idea_evidence(d, steps)
        out.append(d)
    return out


# ------------------------------------------------------- document <-> row ---

def _text(value: Any, default: str = "") -> str:
    """Coerce a document value to the TEXT a STRICT column accepts."""
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return str(value)


def _as_float(value: Any, default: float = 0.0) -> float:
    """Finite REAL for a STRICT column (NaN/Inf/unparsable degrade to default)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number in (float("inf"), float("-inf")):
        return default
    return number


def _as_int(value: Any, default: int = 0) -> int:
    """INTEGER for a STRICT column (bools/floats/strings accepted)."""
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _json_text(value: Any) -> str:
    """JSON text for a column, exactly as the JSON store serialised documents."""
    return json.dumps(value, default=str)


def _json_or(text: Any, fallback: Any) -> Any:
    """Parse a JSON column, falling back when it is absent or corrupt."""
    if not isinstance(text, str) or not text:
        return fallback
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return fallback


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _split_doc(session: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict], list[dict]]:
    """Split a session document into (row columns, events, steps).

    The row's columns include the ``doc`` remainder, so the three parts cover
    the whole document: ``columns`` + ``events`` + ``steps`` round-trips through
    :func:`_row_to_doc` back to what was split.
    """
    brief = session.get("brief") if isinstance(session.get("brief"), dict) else {}
    schedule = session.get("schedule") if isinstance(session.get("schedule"), dict) else {}
    if not schedule:
        # create() mirrors brief.schedule into the top level; fall back to the
        # brief for a document that only carries it there.
        schedule = brief.get("schedule") if isinstance(brief.get("schedule"), dict) else {}
    report = session.get("report")
    report = report if isinstance(report, str) else _text(report)
    columns: dict[str, Any] = {
        "id": _text(session.get("id")),
        "created_at": _as_float(session.get("created_at")),
        "updated_at": _as_float(session.get("updated_at")),
        "status": _text(session.get("status"), "queued"),
        "kind": _text(session.get("kind"), "research"),
        "parent": _text(session.get("parent")),
        # The partition bucket (P1-4). '' means pre-partition heritage and is what
        # every row written before this feature holds.
        "owner_user": _text(session.get("owner_user")),
        "provider": _text(session.get("provider")),
        "plan_id": _text(session.get("plan_id")),
        "runs": _as_int(session.get("runs")),
        "report": report,
        "report_preview": report[:_PREVIEW_CHARS],
        "title": _text(brief.get("title"), "Untitled research"),
        "objective": _text(brief.get("objective")),
        "symbols": _json_text(brief.get("symbols") if isinstance(brief.get("symbols"), list) else []),
        "strategies": _json_text(
            brief.get("strategies") if isinstance(brief.get("strategies"), list) else []
        ),
        "schedule": _json_text(schedule),
        # v12 audit columns: reproducibility + the scheduler's persisted last run.
        "app_version": _text(session.get("app_version")),
        "git_sha": _text(session.get("git_sha")),
        "prompt_bundle": _text(session.get("prompt_bundle")),
        "last_run_at": _as_float(session.get("last_run_at")),
        "last_run_provider": _text(session.get("last_run_provider")),
        # v15: why the last run failed, and which skills were active.
        "last_error": _text(session.get("last_error")),
        "last_error_at": _as_float(session.get("last_error_at")),
        "active_skills": _json_text(
            session.get("active_skills")
            if isinstance(session.get("active_skills"), list)
            else []
        ),
        "skill_set_hash": _text(session.get("skill_set_hash")),
        "run_lease": _text(session.get("run_lease")),
        "doc": "",
    }
    rest = {
        key: value
        for key, value in session.items()
        if key not in _COLUMN_KEYS and key not in ("events", "steps")
    }
    columns["doc"] = _json_text(rest)
    events = [_event_params(e) for e in _as_list(session.get("events")) if isinstance(e, dict)]
    steps = [_step_params(s) for s in _as_list(session.get("steps")) if isinstance(s, dict)]
    return columns, events, steps


def _row_to_doc(row: Any, events: list[dict], steps: list[dict]) -> dict:
    """Rebuild the full document from its row + child rows."""
    data = _json_or(row["doc"], {})
    if not isinstance(data, dict):
        data = {}
    brief = data.get("brief") if isinstance(data.get("brief"), dict) else {}
    doc: dict[str, Any] = {
        "id": row["id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "status": row["status"],
        "brief": brief,
        "provider": row["provider"],
        "report": row["report"],
        "events": events,
        "steps": steps,
        "tool_calls": data.get("tool_calls", []),
        "replay": data.get("replay", []),
        "critique": data.get("critique"),
        "pending": data.get("pending"),
        "trade_plan": data.get("trade_plan", []),
        "plan_id": row["plan_id"],
        "runs": row["runs"],
        "schedule": data.get("schedule", brief.get("schedule", {})),
        "kind": row["kind"],
        "parent": row["parent"],
        # Carried on the document so update()/_write_doc cannot silently reset the
        # partition bucket to '' (the whole row is rewritten on write).
        "owner_user": row["owner_user"],
        # v12 audit columns (see _COLUMN_KEYS).
        "app_version": row["app_version"],
        "git_sha": row["git_sha"],
        "prompt_bundle": row["prompt_bundle"],
        "last_run_at": row["last_run_at"],
        "last_run_provider": row["last_run_provider"],
        "last_error": row["last_error"],
        "last_error_at": row["last_error_at"],
        "active_skills": _json_or(row["active_skills"], []),
        "skill_set_hash": row["skill_set_hash"],
        "run_lease": row["run_lease"],
    }
    # Anything else the document carried (panel, provenance, lint, evidence_*,
    # role/model/panel_label, episode_id, debate, …) rides in the doc blob.
    for key, value in data.items():
        if key not in doc:
            doc[key] = value
    return doc


def _summary_doc(row: Any) -> dict:
    """The subset of a document :meth:`SessionStore.summary` needs, from columns.

    Built so ``list()`` can project a summary without reading ``doc``/``report``.
    """
    return {
        "id": row["id"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "runs": row["runs"],
        "plan_id": row["plan_id"],
        "provider": row["provider"],
        "kind": row["kind"],
        "parent": row["parent"],
        "report": row["report_preview"],
        "brief": {
            "title": row["title"],
            "objective": row["objective"],
            "symbols": _json_or(row["symbols"], []),
            "strategies": _json_or(row["strategies"], []),
            "schedule": _json_or(row["schedule"], {}),
        },
        "last_error": row["last_error"],
        "last_error_at": row["last_error_at"],
        "active_skills": _json_or(row["active_skills"], []),
    }


def _event_params(event: Mapping[str, Any]) -> dict[str, Any]:
    """Columns for one event row (``{type, message, ts}``)."""
    return {
        "ts": _as_float(event.get("ts")),
        "type": _text(event.get("type")),
        "message": _text(event.get("message")),
    }


def _row_to_event(row: Any) -> dict:
    return {"type": row["type"], "message": row["message"], "ts": row["ts"]}


def _step_params(step: Mapping[str, Any]) -> dict[str, Any]:
    """Columns for one step row; the payload is the complete step as JSON.

    A step has no fixed shape (args, summary, ok, duration_s, shared_from, …),
    so the payload is authoritative and the typed columns exist for ordering and
    SQL filtering. An unstamped ``step_id`` is left out of the payload: the
    INSERT derives it from the step's seq, and :func:`_row_to_step` adds it back
    exactly where the old ``setdefault`` put it.
    """
    data = dict(step)
    provided = "step_id" in data
    return {
        "step_id": _text(data.get("step_id")) if provided else "",
        "ts": _as_float(data.get("time", data.get("ts"))),
        "tool": _text(data.get("tool")),
        "payload": _json_text(data),
    }


def _row_to_step(row: Any) -> dict:
    step = _json_or(row["payload"], None)
    if not isinstance(step, dict):
        step = {}
    step.setdefault("step_id", _text(row["step_id"]))
    return step


def _touched_columns(fields: Mapping[str, Any]) -> set[str]:
    """Columns an UPDATE must write for the given changed field names.

    Only the touched columns are written, so a ``report`` change does not
    re-serialise a 335 KB ``doc`` blob (and vice versa).
    """
    out = {"updated_at"}
    for name in fields:
        if name in _COLUMN_KEYS:
            out.add(name)
        else:
            # Everything not promoted lives in the doc blob.
            out.add("doc")
        if name == "brief":
            out.update(_BRIEF_COLUMNS)
        elif name in _BRIEF_COLUMNS:
            out.add(name)
        if name == "report":
            out.add("report_preview")  # list()'s projection must stay in sync
    return out


def _put_session(conn: Any, columns: Mapping[str, Any], *, touch: set[str] | None = None) -> None:
    """Upsert one ``agent_sessions`` row, assigning ``seq`` atomically.

    With ``touch`` only those columns are written when the row already exists;
    without it the whole row is written.
    """
    row = {name: value for name, value in columns.items() if name != "seq"}
    names = list(row)
    statement = (
        f"INSERT INTO agent_sessions (seq, {', '.join(names)}) "
        f"VALUES ({_SESSION_SEQ_EXPR} + 1, {', '.join(f':{n}' for n in names)})"
    )
    if touch is None:
        changed = [n for n in names if n != "id"]
    else:
        changed = [n for n in names if n in touch]
    if changed:
        statement += " ON CONFLICT(id) DO UPDATE SET " + ", ".join(
            f"{n} = excluded.{n}" for n in changed
        )
    else:
        statement += " ON CONFLICT(id) DO NOTHING"
    conn.execute(statement, row)


def _insert_events(conn: Any, session_id: str, events: list[dict]) -> int:
    """Append event rows, one statement each so ``seq`` stays gap-free."""
    for event in events:
        conn.execute(_EVENT_INSERT_SQL, {"session_id": session_id, **event})
    return len(events)


def _insert_steps(conn: Any, session_id: str, steps: list[dict]) -> int:
    """Append step rows, one statement each so ``seq`` stays gap-free."""
    prefix = _step_id_prefix(session_id)
    for step in steps:
        conn.execute(_STEP_INSERT_SQL, {"session_id": session_id, "step_prefix": prefix, **step})
    return len(steps)


class SessionStore:
    """SQLite-backed research-session store (see the module docstring)."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        db_path: str | Path | None = None,
        legacy_root: str | Path | None = None,
    ) -> None:
        explicit_root = None if root is None else Path(root)
        if db_path is not None:
            self.db_path: Path | None = Path(db_path)
        elif explicit_root is not None:
            # An explicit root isolates the store the way the JSON store's
            # directory did: the database sits beside it (tests pass
            # ``tmp_path / "sessions"`` and share ``tmp_path/axiom.db``).
            self.db_path = explicit_root.parent / "axiom.db"
        else:
            self.db_path = None  # the application database
        if legacy_root is not None:
            self.legacy_root: Path | None = Path(legacy_root)
        elif explicit_root is None:
            self.legacy_root = Path(DEFAULT_ROOT)
        else:
            # An isolated store imports nothing unless told where to look, so a
            # test can never pull the user's real sessions into a tmp database.
            self.legacy_root = None
        # Historic name for the JSON directory this store reads legacy documents
        # from (None when isolated without an explicit legacy_root).
        self.root: Path | None = self.legacy_root or explicit_root
        self._ready = False

    # ------------------------------------------------------------ lifecycle --

    @contextmanager
    def _open(self) -> Iterator[Any]:
        """Yield a connection, running the one-time schema + import first.

        Constructing the store writes nothing: the database file, the schema and
        the legacy import only happen on first use.
        """
        if not self._ready:
            with _INIT_LOCK:
                if not self._ready:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                        self._import_legacy(conn)
                    self._ready = True
        with db.connect(self.db_path) as conn:
            yield conn

    def fingerprint(self) -> tuple[int, float, int]:
        """``(session count, newest updated_at, newest seq)`` — cheap change
        detector for caches (``app.explain`` uses it to invalidate its idea
        collection; there are no JSON files left to stat)."""
        with self._open() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), 0) AS m, "
                "COALESCE(MAX(seq), 0) AS s FROM agent_sessions"
            ).fetchone()
        return int(row["n"]), float(row["m"]), int(row["s"])

    # --------------------------------------------------------- legacy import --

    def _import_legacy(self, conn: Any) -> int:
        """Import a legacy JSON directory once (ledger: ``legacy_imports``).

        One ledger key per file: a re-run skips what already landed, a corrupt
        file logs and is skipped (never blocks boot), and a repaired file is
        imported the next time.
        """
        root = self.legacy_root
        if root is None:
            return 0
        try:
            paths = sorted(Path(root).glob("*.json"))
        except OSError:
            log.warning("legacy session directory %s is unreadable; skipping import", root)
            return 0
        total = 0
        for path in paths:
            key = f"agent_sessions:{path}"
            if db.legacy_import_done(conn, key):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 — a corrupt legacy file must not break startup
                log.warning("legacy session file %s is unreadable; skipping import", path)
                continue
            if not isinstance(raw, dict):
                log.warning("legacy session file %s holds no document; skipping import", path)
                continue
            try:
                written = self._import_document(conn, raw)
            except Exception:  # noqa: BLE001 — one bad document must not block boot
                log.exception("legacy session file %s failed to import; continuing", path)
                continue
            db.record_legacy_import(conn, key, written)
            total += written
        if total:
            log.info("imported %d research session(s) from %s into SQLite", total, root)
        return total

    def _import_document(self, conn: Any, raw: Mapping[str, Any]) -> int:
        """Insert one legacy document (session row + event/step rows)."""
        sid = _text(raw.get("id"))
        if not sid:
            log.warning("legacy session document without an id; skipping import")
            return 0
        if self._exists(conn, sid):
            return 0
        row = dict(raw)
        row.setdefault("status", "queued")
        row.setdefault("kind", "research")
        columns, events, steps = _split_doc(row)
        _put_session(conn, columns)
        if events:
            _insert_events(conn, sid, events)
        if steps:
            _insert_steps(conn, sid, steps)
        return 1

    # ----------------------------------------------------------------- reads --

    @staticmethod
    def _row(conn: Any, sid: str) -> Any:
        return conn.execute(
            "SELECT * FROM agent_sessions WHERE id = :id", {"id": sid}
        ).fetchone()

    @staticmethod
    def _exists(conn: Any, sid: str) -> bool:
        return (
            conn.execute("SELECT 1 FROM agent_sessions WHERE id = :id", {"id": sid}).fetchone()
            is not None
        )

    @staticmethod
    def _events(conn: Any, sid: str) -> list[dict]:
        rows = conn.execute(
            "SELECT type, message, ts FROM agent_session_events "
            "WHERE session_id = :session_id ORDER BY seq",
            {"session_id": sid},
        ).fetchall()
        return [_row_to_event(row) for row in rows]

    @staticmethod
    def _steps(conn: Any, sid: str) -> list[dict]:
        rows = conn.execute(
            "SELECT step_id, ts, tool, payload FROM agent_session_steps "
            "WHERE session_id = :session_id ORDER BY seq",
            {"session_id": sid},
        ).fetchall()
        return [_row_to_step(row) for row in rows]

    def _read_doc(self, conn: Any, sid: str) -> dict:
        """The whole document for ``sid`` (raises KeyError when absent)."""
        row = self._row(conn, sid)
        if row is None:
            raise KeyError(f"No such session '{sid}'.")
        return _row_to_doc(row, self._events(conn, sid), self._steps(conn, sid))

    def _load(self, sid: str) -> dict:
        """Internal whole-document read (raises KeyError when absent)."""
        with self._open() as conn:
            return self._read_doc(conn, sid)

    def list(
        self,
        owner: str | None = None,
        *,
        status: str | None = None,
        kind: str | None = None,
        limit: int | None = None,
        created_since: float | None = None,
        created_before: float | None = None,
    ) -> list[dict]:
        """Newest-first session summaries — only the summary columns are read.

        ``owner`` scopes the result (P1-4): ``None``/``"*"`` is everything (the
        endpoint default and admin sweeps), a username is that user's own rows plus
        shared and pre-partition ones, and ``"global"`` is shared only. The filter
        is SQL on ``owner_user``, so listing still reads no document.

        ``status`` / ``kind`` accept one value or a comma-separated set
        (``status="error,failed"``), and are filtered **in SQL**: "show me the failed
        morning brief" used to require opening every session to read its error event.
        """
        where, params = _owner_where(owner)
        clauses: list[str] = []
        if where:
            clauses.append(where)
        clauses += _set_clause("status", status, "status", params)
        clauses += _set_clause("kind", kind, "kind", params)
        if created_since is not None:
            clauses.append("created_at >= :created_since")
            params["created_since"] = created_since
        if created_before is not None:
            clauses.append("created_at < :created_before")
            params["created_before"] = created_before
        sql = _LIST_SQL
        if clauses:
            sql = (
                f"SELECT {_SUMMARY_COLUMNS} FROM agent_sessions "
                f"WHERE {' AND '.join(clauses)} {_LIST_ORDER}"
            )
        if limit is not None:
            sql += " LIMIT :limit"
            params["limit"] = max(1, int(limit))
        with self._open() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self.summary(_summary_doc(row)) for row in rows]

    def summary(self, d: dict) -> dict:
        b = d.get("brief", {})
        return {
            "id": d.get("id"),
            "status": d.get("status"),
            "created_at": d.get("created_at"),
            "updated_at": d.get("updated_at"),
            "title": b.get("title", "Untitled research"),
            "objective": b.get("objective", ""),
            "symbols": b.get("symbols", []),
            "strategies": b.get("strategies", []),
            "runs": d.get("runs", 0),
            "report_preview": (d.get("report") or "")[:240],
            "plan_id": d.get("plan_id", ""),
            "schedule": b.get("schedule", {}),
            "provider": d.get("provider", ""),
            "kind": d.get("kind", "research"),   # research | panel | panel_member (#4)
            "parent": d.get("parent", ""),       # panel session id for member runs (#4)
            # v15: a failed run's reason without opening the document, and the skill
            # set that was in force (so the list can badge it).
            "last_error": d.get("last_error", ""),
            "last_error_at": d.get("last_error_at", 0),
            "active_skills": d.get("active_skills", []),
        }

    def get(self, sid: str) -> dict | None:
        try:
            with self._open() as conn:
                return self._read_doc(conn, sid)
        except Exception:  # noqa: BLE001 — a corrupt doc must read as missing, never 500
            return None

    def get_summary(self, sid: str) -> dict:
        return self.summary(self._load(sid))

    def get_events(self, sid: str) -> list[dict]:
        with self._open() as conn:
            if not self._exists(conn, sid):
                raise KeyError(f"No such session '{sid}'.")
            return self._events(conn, sid)

    # ---------------------------------------------------------------- writes --

    def create(self, brief: dict[str, Any], owner: str | None = None) -> str:
        sid = str(uuid.uuid4())[:12]
        session = {
            "id": sid,
            "created_at": time.time(),
            "updated_at": time.time(),
            "status": "queued",  # queued | running | done | error | cancelled
            "brief": brief,
            "provider": "",
            "report": "",
            "events": [],  # [{ts, type, message}]
            "steps": [],  # [{ts, tool, args, result_summary}]
            "tool_calls": [],  # [{tool_name, arguments, result_summary, timestamp}] (#24 provenance)
            "replay": [],  # [{role, content, ts}] what the model actually saw
            "critique": None,  # {risks, caveats, strengths, score, verdict} (#20)
            "pending": None,  # {name, args, requested_at} awaiting HITL approval (#21)
            "trade_plan": [],  # parsed ## TRADE PLAN ideas (#43)
            "plan_id": "",  # linked plan auto-published to /plans when it has ideas
            "runs": 0,
            "schedule": brief.get("schedule", {}),
            "kind": brief.get("kind", "research"),  # research | panel | panel_member (#4)
            "parent": brief.get("parent", ""),
            # Memory partition bucket (P1-4). Left '' when no owner is given, which
            # both the SQL filter and accounts.normalize_owner read as "legacy
            # heritage" -- so creating a session without an owner is unchanged.
            "owner_user": _text(owner).strip().lower(),
        }
        with self._open() as conn:
            self._write_doc(conn, session)
        return sid

    def _write_doc(self, conn: Any, session: Mapping[str, Any]) -> None:
        """Write one whole document: row + child logs.

        The private counterpart of :meth:`_load` (and what :meth:`create` uses).
        The append paths deliberately do NOT go through it: rewriting the whole
        document is exactly the write amplification this store removed.
        """
        doc = dict(session)
        doc["updated_at"] = time.time()
        columns, events, steps = _split_doc(doc)
        _put_session(conn, columns)
        self._sync_children(conn, columns["id"], events, steps)

    def _save(self, session: dict) -> None:
        """Internal whole-document write (pairs with :meth:`_load`)."""
        with self._open() as conn:
            self._write_doc(conn, session)

    @staticmethod
    def _sync_children(conn: Any, sid: str, events: list[dict], steps: list[dict]) -> None:
        conn.execute(
            "DELETE FROM agent_session_events WHERE session_id = :session_id",
            {"session_id": sid},
        )
        conn.execute(
            "DELETE FROM agent_session_steps WHERE session_id = :session_id",
            {"session_id": sid},
        )
        if events:
            _insert_events(conn, sid, events)
        if steps:
            _insert_steps(conn, sid, steps)

    def update(self, sid: str, **fields) -> None:
        with self._open() as conn:
            session = self._read_doc(conn, sid)
            if "trade_plan" in fields and isinstance(fields.get("trade_plan"), list):
                # Audit trail: stamp stable idea ids + evidence links from the steps
                # this session has already recorded (idempotent; keeps existing ids).
                fields["trade_plan"] = annotate_ideas(
                    fields["trade_plan"], sid, steps_with_ids(session)
                )
            session.update(fields)
            session["updated_at"] = time.time()
            columns, events, steps = _split_doc(session)
            _put_session(conn, columns, touch=_touched_columns(fields))
            if {"events", "steps"} & set(fields):
                self._sync_children(conn, sid, events, steps)

    def append_event(self, sid: str, etype: str, message: str, step: dict | None = None) -> None:
        """Append one event (single INSERT — the document is never rewritten)."""
        with self._open() as conn:
            row = conn.execute(
                "SELECT runs FROM agent_sessions WHERE id = :id", {"id": sid}
            ).fetchone()
            if row is None:
                raise KeyError(f"No such session '{sid}'.")
            now = time.time()
            _insert_events(
                conn, sid, [_event_params({"type": etype, "message": message, "ts": now})]
            )
            self._prune_events(conn, sid)
            runs = _as_int(row["runs"])
            if step is not None:
                _insert_steps(conn, sid, [_step_params(dict(step))])
                if not runs:
                    # Mirrors the old `d["runs"] = d.get("runs", 0) or len(steps)`.
                    runs = int(
                        conn.execute(
                            "SELECT COUNT(*) AS c FROM agent_session_steps "
                            "WHERE session_id = :session_id",
                            {"session_id": sid},
                        ).fetchone()["c"]
                    )
            if etype in ("report",):
                text = _text(message)
                conn.execute(
                    "UPDATE agent_sessions SET report = :report, report_preview = :preview, "
                    "runs = :runs, updated_at = :now WHERE id = :id",
                    {"report": text, "preview": text[:_PREVIEW_CHARS], "runs": runs, "now": now,
                     "id": sid},
                )
            else:
                conn.execute(
                    "UPDATE agent_sessions SET runs = :runs, updated_at = :now WHERE id = :id",
                    {"runs": runs, "now": now, "id": sid},
                )

    @staticmethod
    def _prune_events(conn: Any, sid: str) -> None:
        """Collapse the oldest half of a long event log into a count summary (#6)."""
        rows = conn.execute(
            "SELECT seq, ts, type FROM agent_session_events "
            "WHERE session_id = :session_id ORDER BY seq",
            {"session_id": sid},
        ).fetchall()
        if len(rows) <= _MAX_EVENTS:
            return
        old, kept = rows[:-_KEEP_EVENTS], rows[-_KEEP_EVENTS:]
        counts: dict[str, int] = {}
        for event in old:
            counts[event["type"]] = counts.get(event["type"], 0) + 1
        summary = ", ".join(f"{k}×{v}" for k, v in sorted(counts.items()))
        keep_from = int(kept[0]["seq"])
        conn.execute(
            "DELETE FROM agent_session_events WHERE session_id = :session_id AND seq < :keep_from",
            {"session_id": sid, "keep_from": keep_from},
        )
        conn.execute(
            "INSERT INTO agent_session_events (session_id, seq, ts, type, message) "
            "VALUES (:session_id, :seq, :ts, :type, :message)",
            {
                "session_id": sid,
                "seq": keep_from - 1,  # the gap left by the deleted head → summary first
                "ts": _as_float(old[0]["ts"]),
                "type": "summary",
                "message": f"Earlier history pruned: {summary}",
            },
        )

    def append_step(self, sid: str, step: dict) -> None:
        with self._open() as conn:
            if not self._exists(conn, sid):
                raise KeyError(f"No such session '{sid}'.")
            _insert_steps(conn, sid, [_step_params(dict(step))])
            conn.execute(
                "UPDATE agent_sessions SET updated_at = :now WHERE id = :id",
                {"now": time.time(), "id": sid},
            )

    def set_replay(self, sid: str, messages: list[dict], *, mode: str = "") -> None:
        """Persist what the model saw (conversation replay, feature #19).

        Each entry is ``{role, content}``.

        **This is now the legacy copy, and its fidelity is a setting.** The audit
        ledger (``audit_llm_calls``) holds the authoritative, untruncated
        conversation, so ``replay`` is a convenience for the session page rather
        than the record of truth. ``AXIOM_REPLAY_MODE`` decides what it costs:

        ``standard``
            cap each entry at :data:`REPLAY_CAP_CHARS` (the historical behaviour).
        ``full``
            store every message verbatim — maximum fidelity in the document, at the
            price of rewriting a large blob on each turn.
        ``off``
            don't write it at all. The session page falls back to the audit
            console, and the write amplification disappears entirely.

        Note the cost this trades against: a write here rewrites the session's
        ``doc`` column in full, so on a long session it is the most expensive thing
        the runner does per turn.
        """
        resolved = (mode or load_settings().replay_mode or "standard").strip().lower()
        if resolved not in REPLAY_MODES:
            resolved = "standard"
        if resolved == "off":
            return
        out = []
        for m in messages:
            content = m.get("content") or ""
            role = m.get("role", "user")
            if resolved == "standard" and len(content) > REPLAY_CAP_CHARS:
                content = content[:REPLAY_CAP_CHARS] + "...[truncated]"
            out.append({"role": role, "content": content})
        with self._open() as conn:
            session = self._read_doc(conn, sid)
            session["replay"] = out
            session["updated_at"] = time.time()
            columns, _, _ = _split_doc(session)
            _put_session(conn, columns, touch={"doc", "updated_at"})

    def begin_run(self, sid: str) -> str:
        """Mark a new run: bump the counter, reset the step log, take the lease.

        Returns the lease token. The token matters on refresh and release: a process that
        lost its slot must not be able to extend (or clear) the run that replaced it.
        """
        token = self.set_lease(sid)
        with self._open() as conn:
            if not self._exists(conn, sid):
                raise KeyError(f"No such session '{sid}'.")
            conn.execute(
                "UPDATE agent_sessions SET runs = runs + 1, updated_at = :now WHERE id = :id",
                {"now": time.time(), "id": sid},
            )
            conn.execute(
                "DELETE FROM agent_session_steps WHERE session_id = :session_id",
                {"session_id": sid},
            )
        return token

    # ------------------------------------------------------------ run leases --
    #
    # A lease is what makes "this run is alive" a fact instead of an assumption. Without
    # one, a backend that died mid-run leaves `running` in the row forever, and the next
    # boot has to guess (it used to mark *everything* running as interrupted, including a
    # run another worker was genuinely executing).
    #
    # Single-process by design (see AGENTS.md): a live lease is one whose pid is this
    # process. At boot, no run in this process exists yet, so any lease found is from a
    # previous life and its session is interrupted.

    LEASE_TTL_SECONDS = 900

    def set_lease(self, sid: str) -> str:
        """Write a fresh lease for ``sid``; returns its token."""
        token = uuid.uuid4().hex
        now = time.time()
        lease = {
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "token": token,
            "started_at": now,
            "expires_at": now + self.LEASE_TTL_SECONDS,
        }
        with self._open() as conn:
            if not self._exists(conn, sid):
                raise KeyError(f"No such session '{sid}'.")
            conn.execute(
                "UPDATE agent_sessions SET run_lease = :lease, updated_at = :now WHERE id = :id",
                {"lease": json.dumps(lease), "now": now, "id": sid},
            )
        return token

    def refresh_lease(self, sid: str, token: str = "") -> bool:
        """Extend a lease. False when the token no longer owns it (it was superseded)."""
        with self._open() as conn:
            row = conn.execute(
                "SELECT run_lease FROM agent_sessions WHERE id = :id", {"id": sid}
            ).fetchone()
            if row is None:
                return False
            lease = _json_or(row["run_lease"], {})
            if token and str(lease.get("token") or "") != token:
                return False
            now = time.time()
            lease["expires_at"] = now + self.LEASE_TTL_SECONDS
            conn.execute(
                "UPDATE agent_sessions SET run_lease = :lease WHERE id = :id",
                {"lease": json.dumps(lease), "id": sid},
            )
        return True

    def clear_lease(self, sid: str, token: str = "") -> None:
        """Release a lease. A blank token clears unconditionally (terminal status)."""
        with self._open() as conn:
            if token:
                row = conn.execute(
                    "SELECT run_lease FROM agent_sessions WHERE id = :id", {"id": sid}
                ).fetchone()
                lease = _json_or(row["run_lease"], {}) if row is not None else {}
                if str(lease.get("token") or "") != token:
                    return
            conn.execute(
                "UPDATE agent_sessions SET run_lease = '' WHERE id = :id", {"id": sid}
            )

    def get_lease(self, sid: str) -> dict:
        with self._open() as conn:
            row = conn.execute(
                "SELECT run_lease FROM agent_sessions WHERE id = :id", {"id": sid}
            ).fetchone()
        lease = _json_or(row["run_lease"], {}) if row is not None else {}
        return lease if isinstance(lease, dict) else {}

    def set_status(self, sid: str, status: str, provider: str = "", error: str = "") -> None:
        """Set the lifecycle status, optionally recording why it failed.

        ``error`` is the durable half of a failure: the session's ``error`` *event* is
        pruned with the event log, while ``last_error`` is a column, so
        ``list(status="error")`` can answer "which brief failed, and why" without
        opening every document.
        """
        with self._open() as conn:
            session = self._read_doc(conn, sid)
            session["status"] = status
            touch = {"status", "updated_at"}
            if provider:
                session["provider"] = provider
                touch.add("provider")
            if error:
                session["last_error"] = str(error)
                session["last_error_at"] = time.time()
                touch |= {"last_error", "last_error_at"}
            if status in TERMINAL_STATUSES:
                # A finished run cannot own a lease; leaving it behind would make the
                # next boot treat a done session as a crashed one.
                session["run_lease"] = ""
                touch.add("run_lease")
            session["updated_at"] = time.time()
            columns, _, _ = _split_doc(session)
            _put_session(conn, columns, touch=touch)
        if status in TERMINAL_STATUSES:
            publish_brief_completed(session)

    def delete(self, sid: str) -> bool:
        with self._open() as conn:
            cur = conn.execute("DELETE FROM agent_sessions WHERE id = :id", {"id": sid})
        return cur.rowcount > 0

    # ------------------------------------------------- v12 audit columns ------

    def stamp_provenance(
        self,
        sid: str,
        *,
        app_version: str = "",
        git_sha: str = "",
        prompt_bundle: str = "",
    ) -> None:
        """Record which build and which prompt set produced this session.

        Written through targeted columns rather than the whole document, so a
        provenance stamp cannot rewrite (or race with) a concurrent report update.
        Blank values are skipped, so a caller with nothing to say leaves the row
        alone rather than clearing a previous stamp.
        """
        fields: dict[str, Any] = {}
        for column, value in (
            ("app_version", app_version),
            ("git_sha", git_sha),
            ("prompt_bundle", prompt_bundle),
        ):
            if value:
                fields[column] = _text(value)
        if fields:
            self._write_columns(sid, fields)

    def touch_run(self, sid: str, *, provider: str = "", at: float | None = None) -> None:
        """Record that a scheduled run actually started at ``at``.

        The scheduler used to keep this only in memory, so every backend restart
        made every scheduled brief look due and re-run it immediately — a duplicate
        spend on each deploy. Persisted, a restart resumes the real cadence.

        Deliberately does **not** bump ``updated_at``: a re-run is not a new session,
        and bumping it would shuffle the session list (which sorts on that column)
        every time a schedule fired.
        """
        fields: dict[str, Any] = {"last_run_at": _as_float(at, time.time())}
        if provider:
            fields["last_run_provider"] = _text(provider)
        self._write_columns(sid, fields, bump_updated=False)

    def _write_columns(
        self, sid: str, fields: Mapping[str, Any], *, bump_updated: bool = True
    ) -> None:
        """Update specific columns **and the doc blob**, so a read stays coherent.

        The doc blob is the document's source of truth for everything not in
        ``_COLUMN_KEYS``, and ``get()`` rebuilds the document from the row. Updating
        a column without refreshing the blob therefore leaves a *single store
        instance* reading a stale value from its own copy — which looks like the
        write silently failed. Only the touched columns are written, so this stays
        cheap even on a large session.
        """
        with self._open() as conn:
            session = self._read_doc(conn, sid)
            session.update(fields)
            if bump_updated:
                session["updated_at"] = time.time()
            columns, _, _ = _split_doc(session)
            touch = set(fields)
            if bump_updated:
                touch.add("updated_at")
            _put_session(conn, columns, touch=touch)

    def last_run_at(self, sid: str) -> float:
        """When this session last actually ran (0.0 when it never has)."""
        with self._open() as conn:
            row = conn.execute(
                "SELECT last_run_at FROM agent_sessions WHERE id = :id", {"id": sid}
            ).fetchone()
        return _as_float(row["last_run_at"]) if row else 0.0

    def last_run_map(self) -> dict[str, float]:
        """``{session_id: last_run_at}`` for every session in one query.

        The scheduler polls every minutely; one aggregate read beats a query per
        scheduled session, and it is what lets the poll be restart-safe.
        """
        with self._open() as conn:
            rows = conn.execute(
                "SELECT id, last_run_at FROM agent_sessions WHERE last_run_at > 0"
            ).fetchall()
        return {row["id"]: _as_float(row["last_run_at"]) for row in rows}

    def recover_stale(self) -> list[str]:
        """Mark sessions left 'running'/'queued' (from a crash/restart) as
        'interrupted' so they can be re-run manually (#4)."""
        with self._open() as conn:
            stale = conn.execute(
                "SELECT id, run_lease FROM agent_sessions "
                "WHERE status IN ('running', 'queued', 'awaiting_approval') ORDER BY seq"
            ).fetchall()
            if not stale:
                return []
            now = time.time()
            recovered: list[str] = []
            for row in stale:
                sid = row["id"]
                lease = _json_or(row["run_lease"], {})
                # A lease that is still alive belongs to a running worker; stealing it
                # would interrupt a real run. In this single-process app a boot-time lease
                # is always from a previous life, so this branch is a guard for a future
                # multi-worker deployment, not a no-op.
                if isinstance(lease, dict) and _lease_alive(lease, now):
                    continue
                # Deliberately no updated_at bump: the JSON store rewrote the raw
                # document here too, leaving updated_at untouched.
                conn.execute(
                    "UPDATE agent_sessions SET status = 'interrupted', run_lease = '' "
                    "WHERE id = :id",
                    {"id": sid},
                )
                _insert_events(
                    conn,
                    sid,
                    [
                        _event_params(
                            {
                                "type": "error",
                                "message": (
                                    "Session was interrupted by a server restart; "
                                    "re-run or resume to continue."
                                ),
                                "ts": now,
                            }
                        )
                    ],
                )
                recovered.append(sid)
        return recovered


_session_store: SessionStore | None = None


def session_store() -> SessionStore:
    global _session_store
    if _session_store is None:
        _session_store = SessionStore()
    return _session_store
