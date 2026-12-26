"""Agent knowledge base (feature #25) + role-tagged episodic memory.

Persistent learnings shared across research sessions. The agent can save
insights with the `remember` tool; relevant learnings are injected into the
system prompt of later sessions so insights accumulate over time. Alongside it,
:class:`EpisodeStore` records what the bull/bear debate called, per symbol, so
future briefs can inject "your track record" context and the weekly scorecard
can measure it.

Storage
-------
Both stores used to be single JSON arrays under ``data_cache/agent/``
(``learnings.json``, ``episodes.json``) rewritten in full by every insert: each
new learning re-serialised the whole array, and every read parsed all of it just
to filter a handful of records. They now live in SQLite via :mod:`app.core.db`,
the app's transactional store:

``learnings``
    the record is flat and small, so *every* field is a real column and there is
    no blob at all. ``seq`` is the newest-inserted-first ordering key that
    reproduces the old "insert at the head of the array" order, and the
    symbol/strategy/kind/tag/owner filters keep running in Python over the
    selected columns — never by parsing a file.
``episodes``
    a *hybrid* row: the scalars the store reads and groups on (``ts``,
    ``kind``, ``stance``, ``session_id``, ``symbols``) are real columns, while
    the bulky ``ideas``/``roles``/``outcomes`` arrays live in the ``doc`` JSON
    column. Volumes are tiny (cap 300) and those arrays are only read by the
    per-role / per-outcome aggregations.

``seq`` is always assigned *inside* the INSERT (see
:data:`_LEARNING_SEQ_EXPR` / :data:`_EPISODE_SEQ_EXPR`), never by a preceding
``SELECT MAX(seq)``: a separate SELECT opens a read transaction, so two
concurrent writers could read the same value and then collide. Statements use
named parameters only, so :func:`app.core.db.adapt_sql` can move them to another
backend without touching this module.

A legacy JSON file is imported into a database exactly once, tracked in the
``legacy_imports`` ledger; a corrupt file logs and degrades to empty (it must
never block boot).

Constructor convention
----------------------
``KnowledgeStore()`` / ``EpisodeStore()``
    the application database (``AXIOM_DATABASE_URL``, else
    ``data_cache/axiom.db``), and the real ``data_cache/agent/learnings.json`` /
    ``episodes.json`` array is imported once.
``KnowledgeStore(path=<file>)`` / ``EpisodeStore(path=<file>)``
    an isolated database beside the given (legacy JSON) path — what the test
    suite builds: ``tmp_path / "learnings.json"`` resolves to
    ``tmp_path/axiom.db`` and imports nothing. The default path is **frozen at
    import** (:data:`_LEGACY_FILE` / :data:`_LEGACY_EPISODES_FILE`), so a test
    that monkeypatches ``DEFAULT_FILE`` and then passes that same path explicitly
    still gets an isolated store instead of the user's application database.

Constructing a store writes nothing: the database file, the schema and the
one-time legacy import all happen on first use.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..core import db
from ..core.accounts import (
    GLOBAL_OWNER,
    auth_enabled,
    can_manage,
    normalize_owner,
    owner_where,
)

log = logging.getLogger("axiom.agent.knowledge")

DEFAULT_FILE = Path(__file__).resolve().parent.parent.parent / "data_cache" / "agent" / "learnings.json"

# Frozen copy of DEFAULT_FILE, used to recognise "this is the default store" and
# as the legacy import source for it. It must NOT read the module global at call
# time: the test suite monkeypatches DEFAULT_FILE-style globals to a tmp path and
# then passes that very path explicitly, which must still mean *an isolated
# store* — comparing against the live global sent such a write to the real
# application database once already (see the plan-store migration).
_LEGACY_FILE = DEFAULT_FILE

ALLOWED_TAGS = frozenset(
    {"context", "data", "tool", "visual", "benchmark", "lint", "evidence"}
)
ALLOWED_KINDS = frozenset({"teach", "verifier", "auto", "legacy", "remember"})
ALLOWED_SEVERITIES = frozenset({"low", "med", "high"})

_LEARNING_CAP = 200

# Guards one-time schema/legacy setup: panel runs touch stores from threads.
_INIT_LOCK = threading.Lock()


# -------------------------------------------------------------- SQL glue ----

# The projected columns. ``doc`` holds caller-supplied extras only: a learning has
# no bulky body, so anything that is filtered, sorted or projected is a real column
# and listing parses at most a small object.
_LEARNING_COLUMNS = (
    "id",
    "ts",
    "text",
    "symbols",
    "strategies",
    "source_session",
    "kind",
    "tags",
    "origin",
    "severity",
    "owner",
    "owner_user",
    "doc",
)

# Anything a caller passes that is not one of these lands in ``doc``. ``seq`` is
# listed so a legacy record carrying the ordering key does not get filed as an
# extra, and ``owner_user`` so the memory-partition bucket (P1-4) is written to its
# column rather than duplicated into the blob.
_LEARNING_FIELD_KEYS = frozenset(_LEARNING_COLUMNS) | {"seq", "owner_user"}

# Newest-inserted first, exactly like the old "insert at index 0" array.
_LEARNING_SELECT_SQL = f"SELECT {', '.join(_LEARNING_COLUMNS)} FROM learnings ORDER BY seq DESC"

# ``seq`` is computed inside the INSERT rather than by a preceding SELECT: a
# separate SELECT opens a read transaction, so two concurrent writers can both
# read the same MAX(seq) before either writes and then collide (and a
# read-then-write upgrade can also fail with "database is locked"). Inline, the
# read and the write are one atomic statement SQLite serialises on the write
# lock. Mirrors ``app.agent.experiments._SEQ_EXPR`` / ``store._SESSION_SEQ_EXPR``.
_LEARNING_SEQ_EXPR = "(SELECT COALESCE(MAX(seq), 0) FROM learnings)"
_LEARNING_INSERT_SQL = (
    "INSERT INTO learnings (seq, id, ts, text, symbols, strategies, source_session, "
    f"kind, tags, origin, severity, owner, owner_user, doc) "
    f"VALUES ({_LEARNING_SEQ_EXPR} + 1, :id, :ts, "
    ":text, :symbols, :strategies, :source_session, :kind, :tags, :origin, "
    ":severity, :owner, :owner_user, :doc)"
)
# The eviction policy only needs the ordering key and the kind.
_LEARNING_ORDER_SQL = "SELECT id, seq, kind FROM learnings ORDER BY seq DESC"


def _finite(value: Any) -> float | None:
    """Coerce to a finite float (NaN/Inf → None) so stored JSON stays clean."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _text(value: Any, default: str = "") -> str:
    """Coerce a record value to the TEXT a STRICT column accepts."""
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


def _json_text(value: Any) -> str:
    """JSON text for an array column (never raises on odd values)."""
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_or(text: Any, fallback: Any) -> Any:
    """Parse a JSON column, falling back when it is absent or corrupt."""
    if not isinstance(text, str) or not text:
        return fallback
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return fallback


def _json_list(text: Any) -> list:
    """The list stored in a JSON array column (``[]`` when absent/corrupt)."""
    value = _json_or(text, [])
    return value if isinstance(value, list) else []


def _list_or_empty(value: Any) -> list:
    return value if isinstance(value, list) else []


# ------------------------------------------------- learnings row <-> dict ---


def _learning_columns(record: Any) -> dict[str, Any] | None:
    """Map a public/legacy learning record onto ``learnings`` columns.

    Anything that is not a column rides in ``doc``, so a caller-supplied extra (the
    verifier's ``metric_ungrounded_count``, say) is recorded rather than dropped.

    ``None`` for a record that cannot be a row (not a dict, or no id): the old
    JSON array could hold such an entry, a primary key cannot.
    """
    if not isinstance(record, dict):
        return None
    lid = str(record.get("id") or "").strip()
    if not lid:
        return None
    extras = {
        key: value for key, value in record.items() if key not in _LEARNING_FIELD_KEYS
    }
    return {
        "id": lid,
        "ts": _as_float(record.get("ts")),
        "text": _text(record.get("text")),
        "symbols": _json_text(_list_or_empty(record.get("symbols"))),
        "strategies": _json_text(_list_or_empty(record.get("strategies"))),
        "source_session": _text(record.get("source_session")),
        "kind": _text(record.get("kind"), "legacy"),
        "tags": _json_text(_list_or_empty(record.get("tags"))),
        "origin": _text(record.get("origin"), "remember"),
        "severity": _text(record.get("severity"), "med"),
        "owner": _text(record.get("owner"), "legacy"),
        # The memory partition bucket (P1-4), which is NOT the provenance `owner`
        # above. Empty means pre-partition heritage.
        "owner_user": _text(record.get("owner_user")),
        "doc": json.dumps(extras, ensure_ascii=False, default=str),
    }


def _row_to_learning(row: Any) -> dict[str, Any]:
    """Rebuild a learning record from its row — the shape ``add()`` returns.

    A record stored before a field existed reads back with the column's default
    (``kind='legacy'``, ``origin='remember'``, ``severity='med'``,
    ``owner='legacy'``, ``tags=[]``), which is exactly what every consumer's
    ``record.get(<field>, <default>)`` already resolved it to.

    Caller extras from ``doc`` are layered back on top, so a field the caller
    supplied comes back on the record exactly as it went in.
    """
    record = {
        "id": row["id"],
        "ts": row["ts"],
        "text": row["text"],
        "symbols": _json_list(row["symbols"]),
        "strategies": _json_list(row["strategies"]),
        "source_session": row["source_session"],
        "kind": row["kind"],
        "tags": _json_list(row["tags"]),
        "origin": row["origin"],
        "severity": row["severity"],
        "owner": row["owner"],
        # The memory-partition bucket (P1-4), exposed so the Research page can badge
        # a learning and offer "share" only while it is not already global. It is a
        # DIFFERENT field from ``owner`` above, which is provenance.
        "owner_user": row["owner_user"],
    }
    try:
        extras = json.loads(row["doc"]) if row["doc"] else {}
    except (KeyError, IndexError, TypeError, ValueError):
        # No doc column (a row selected before v10) or an unparsable blob: the
        # record is still usable, it just carries no extras.
        extras = {}
    if isinstance(extras, dict):
        record.update(extras)
    return record


class KnowledgeStore:
    """SQLite-backed learning store (see the module docstring)."""

    def __init__(self, path: Path | None = None) -> None:
        explicit = None if path is None else Path(path)
        if explicit is not None and explicit != _LEGACY_FILE:
            # An explicit path isolates the store the way the JSON file did: the
            # database sits beside it (tests pass ``tmp_path / "learnings.json"``
            # and share ``tmp_path/axiom.db``), and no legacy file is imported.
            self.db_path: Path | None = explicit.parent / "axiom.db"
            self.legacy_path: Path | None = None
        else:
            # The application database (``AXIOM_DATABASE_URL``); the real
            # learnings.json is imported into it once.
            self.db_path = None
            self.legacy_path = _LEGACY_FILE
        # Historic name for the JSON file this store used to read/write.
        self.path: Path = explicit if explicit is not None else _LEGACY_FILE
        self._ready = False

    # ------------------------------------------------------------ lifecycle --

    @contextmanager
    def _open(self) -> Iterator[Any]:
        """Yield a connection, running one-time schema + legacy setup first."""
        if not self._ready:
            with _INIT_LOCK:
                if not self._ready:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                        self._import_legacy(conn)
                    self._ready = True
        with db.connect(self.db_path) as conn:
            yield conn

    # -------------------------------------------------------- legacy import --

    def _import_legacy(self, conn: Any) -> int:
        """Import the legacy JSON array once (ledger: ``legacy_imports``)."""
        path = self.legacy_path
        if path is None or not path.exists():
            return 0
        key = f"learnings:{path}"
        if db.legacy_import_done(conn, key):
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — a corrupt legacy file must not break boot
            log.warning("legacy learnings file %s is unreadable; skipping import", path)
            return 0
        records = raw if isinstance(raw, list) else []
        existing = {row["id"] for row in conn.execute("SELECT id FROM learnings")}
        rows: list[dict[str, Any]] = []
        # The JSON array is newest-first, so the earliest index gets the highest
        # seq: that reproduces the original array order for every reader.
        total = len(records)
        for index, record in enumerate(records):
            row = _learning_columns(record)
            if row is None:
                log.warning("legacy learnings file %s holds an entry without an id; skipping it", path)
                continue
            if row["id"] in existing:
                continue
            row["seq"] = total - index
            rows.append(row)
        try:
            written = db.insert_many(conn, "learnings", rows)
        except Exception:  # noqa: BLE001 — one bad legacy file must not block boot
            log.exception("legacy learnings import failed; continuing without it")
            return 0
        db.record_legacy_import(conn, key, written)
        if written:
            log.info("imported %d learning(s) from %s into SQLite", written, path)
        return written

    # ---------------------------------------------------------------- reads --

    @staticmethod
    def _records(conn: Any, scope: str | None = None) -> list[dict]:
        # ``scope`` is the memory partition (P1-4), filtered in SQL on ``owner_user``.
        # That column is deliberately not in the projection: the public record shape
        # is pinned by test_agent.py, and SQL can filter on a column it does not
        # select. Writes call this unscoped, so a save always sees every row.
        where, params = owner_where(scope)
        sql = _LEARNING_SELECT_SQL if not where else (
            f"SELECT {', '.join(_LEARNING_COLUMNS)} FROM learnings WHERE {where} "
            "ORDER BY seq DESC"
        )
        return [_row_to_learning(row) for row in conn.execute(sql, params).fetchall()]

    def _load(self, scope: str | None = None) -> list[dict]:
        """Every learning, newest-inserted first (the JSON array order).

        ``scope`` filters by memory partition (P1-4); the default reads everything,
        which is what every write path and every pre-existing caller wants.
        """
        with self._open() as conn:
            return self._records(conn, scope)

    def _save(self, items: list[dict]) -> None:
        """Replace the whole collection.

        The JSON store's document-level writer, kept because callers and tests
        treat ``_load``/``_save`` as this store's raw API; the store itself only
        ever writes single rows.
        """
        total = len(items)
        rows: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            row = _learning_columns(item)
            if row is None:
                log.warning("skipping a learning without an id during a full save")
                continue
            row["seq"] = total - index
            rows.append(row)
        with self._open() as conn:
            conn.execute("DELETE FROM learnings")
            db.insert_many(conn, "learnings", rows)

    # --------------------------------------------------------------- writes --

    def add(
        self,
        text: str,
        symbols: list[str] | None = None,
        strategies: list[str] | None = None,
        source_session: str = "",
        kind: str = "legacy",
        tags: list[str] | None = None,
        origin: str = "remember",
        severity: str = "med",
        owner: str = "legacy",
        scope: str | None = None,
        **extra: Any,
    ) -> dict:
        text = (text or "").strip()
        if not text:
            raise ValueError("Learning text cannot be empty.")
        kind = str(kind or "legacy").strip().lower()
        if kind == "remember":
            kind = "legacy"
        if kind not in ALLOWED_KINDS:
            raise ValueError(f"Unknown kind: {kind!r}. Allowed: {sorted(ALLOWED_KINDS)}")
        norm_tags: list[str] = []
        if tags:
            if not isinstance(tags, list):
                raise ValueError("tags must be a list")
            seen: set[str] = set()
            for t in tags:
                tl = str(t).strip().lower()
                if tl not in ALLOWED_TAGS:
                    raise ValueError(f"Unknown tag: {tl!r}. Allowed: {sorted(ALLOWED_TAGS)}")
                if tl not in seen:
                    seen.add(tl)
                    norm_tags.append(tl)
        severity = str(severity or "med").strip().lower()
        if severity not in ALLOWED_SEVERITIES:
            raise ValueError(f"Unknown severity: {severity!r}")
        origin = str(origin or "remember").strip().lower()
        owner = str(owner or "legacy").strip()
        item = {
            "id": str(uuid.uuid4())[:12],
            "ts": time.time(),
            "text": text[:1000],
            "symbols": [s for s in (symbols or []) if s],
            "strategies": [s for s in (strategies or []) if s],
            "source_session": source_session,
            "kind": kind,
            "tags": norm_tags,
            "origin": origin,
            "severity": severity,
            "owner": owner,
            # The memory-partition bucket (P1-4), a DIFFERENT field from the
            # provenance ``owner`` above. '' when the caller gives no scope, which
            # every reader treats as shared pre-partition heritage.
            "owner_user": _text(scope).strip().lower(),
        }
        # Caller extras are recorded rather than dropped (they ride in ``doc``, and
        # come back on the record). The named parameters always win, so an extra
        # cannot silently override a real field.
        for key, value in extra.items():
            item.setdefault(key, value)
        with self._open() as conn:
            # de-dup: identical text + same kind added within 30 days returns existing
            for existing in self._records(conn):
                if (
                    existing.get("text") == item["text"]
                    and existing.get("kind", "legacy") == item["kind"]
                    and abs(existing.get("ts", 0) - item["ts"]) < 30 * 86400
                ):
                    return existing
            row = _learning_columns(item)
            assert row is not None  # ``item`` always carries an id
            conn.execute(_LEARNING_INSERT_SQL, row)
            self._evict(conn)
        return item

    @staticmethod
    def _evict(conn: Any) -> None:
        """Apply the cap: keep 200, but never evict a ``teach`` while a legacy
        record survives — the evicted teach takes the newest kept legacy slot.

        This mirrors the JSON store's rule exactly. There, the new record was
        inserted at the head of the array, everything past ``_LEARNING_CAP`` was
        dropped, and when that dropped tail held a teach entry while the kept
        head held a legacy one, the teach was swapped into the (first) legacy
        slot instead of being lost. Like the JSON store, the swap can therefore
        displace the record that was just added — ``add()`` still returns it.
        """
        rows = conn.execute(_LEARNING_ORDER_SQL).fetchall()
        if len(rows) <= _LEARNING_CAP:
            return
        kept = rows[:_LEARNING_CAP]
        evicted = rows[_LEARNING_CAP:]
        evicted_teach = next((row for row in evicted if row["kind"] == "teach"), None)
        legacy = next((row for row in kept if row["kind"] == "legacy"), None)
        if evicted_teach is not None and legacy is not None:
            # The teach inherits the dropped record's slot (and its seq), so the
            # survivors keep exactly the order the JSON rewrite produced.
            conn.execute(
                "UPDATE learnings SET seq = :seq WHERE id = :id",
                {"seq": int(legacy["seq"]), "id": evicted_teach["id"]},
            )
            conn.execute("DELETE FROM learnings WHERE id = :id", {"id": legacy["id"]})
        # Everything below the kept window goes; a resurrected teach now sits
        # inside it, at the seq it inherited.
        conn.execute(
            "DELETE FROM learnings WHERE seq < :keep_from", {"keep_from": int(kept[-1]["seq"])}
        )

    def delete(
        self, lid: str, *, actor: str | None = None, is_admin: bool = False
    ) -> bool:
        """Delete a learning. ``False`` when the id does not exist.

        With auth on, a caller may only delete a record in their own bucket unless
        they are an admin (``PermissionError`` otherwise). Shared and heritage
        records are everyone's, so removing them is an admin action. With auth off
        this is the unguarded delete it has always been.
        """
        with self._open() as conn:
            row = conn.execute(
                "SELECT owner_user FROM learnings WHERE id = :id", {"id": lid}
            ).fetchone()
            if row is None:
                return False
            if auth_enabled() and not can_manage(row["owner_user"], actor, is_admin):
                raise PermissionError(
                    f"learning {lid!r} belongs to "
                    f"{normalize_owner(row['owner_user'])!r}, not {normalize_owner(actor)!r}"
                )
            cur = conn.execute("DELETE FROM learnings WHERE id = :id", {"id": lid})
        return cur.rowcount > 0

    def promote(
        self,
        lid: str,
        *,
        actor: str | None = None,
        is_admin: bool = False,
        reason: str = "",
    ) -> dict:
        """Move a learning into the shared ``global`` bucket (P1-4).

        The counterpart of partitioning a record on the way in: without this a
        bucket would be a one-way door with no way back to shared. A caller may
        promote a record they own, or any record when they are an admin; with auth
        off anyone may (local curation).

        Raises :class:`KeyError` when the id does not exist and
        :class:`PermissionError` when the guard refuses. The promotion is
        audit-logged with the actor and the reason.
        """
        with self._open() as conn:
            row = conn.execute(
                "SELECT owner_user FROM learnings WHERE id = :id", {"id": lid}
            ).fetchone()
            if row is None:
                raise KeyError(f"No such learning {lid!r}.")
            previous = normalize_owner(row["owner_user"])
            actor_norm = normalize_owner(actor) if actor else ""
            # Same policy as delete: your own bucket, or an admin. A shared or
            # heritage record is nobody's to re-scope by hand.
            if auth_enabled() and not can_manage(row["owner_user"], actor, is_admin):
                raise PermissionError(
                    f"learning {lid!r} belongs to {previous!r}, not {actor_norm!r}"
                )
            conn.execute(
                "UPDATE learnings SET owner_user = :owner WHERE id = :id",
                {"owner": GLOBAL_OWNER, "id": lid},
            )
        log.info(
            "promote: learning %s (%s) -> global by %s reason=%s",
            lid,
            previous,
            actor_norm,
            str(reason or "").strip()[:200],
        )
        return {"id": lid, "owner_user": GLOBAL_OWNER}

    def list(
        self,
        symbols: list[str] | None = None,
        strategies: list[str] | None = None,
        limit: int = 50,
        kind: str | None = None,
        tag: str | None = None,
        owner: str | None = None,
        scope: str | None = None,
    ) -> list[dict]:
        # ``owner`` filters PROVENANCE (teach/remember/legacy) and ``scope`` filters
        # the memory partition (P1-4). They are different fields on purpose --
        # AGENTS.md notes `learnings.owner` predates partitioning, which is exactly
        # why the bucket lives in `owner_user` and needed a different argument name.
        items = self._load(scope=scope)
        syms = {s.upper() for s in (symbols or [])}
        strats = set(strategies or [])
        if syms or strats:
            items = [
                i
                for i in items
                if (not syms or any(s.upper() in {x.upper() for x in i.get("symbols", [])} for s in syms))
                and (not strats or any(s in set(i.get("strategies", [])) for s in strats))
            ]
        if kind:
            kl = str(kind).strip().lower()
            items = [i for i in items if str(i.get("kind", "legacy")).lower() == kl]
        if tag:
            tl = str(tag).strip().lower()
            items = [i for i in items if tl in {str(t).lower() for t in (i.get("tags") or [])}]
        if owner:
            ol = str(owner).strip().lower()
            items = [i for i in items if str(i.get("owner", "legacy")).lower() == ol]
        return items[:limit]

    def relevant(
        self,
        symbols: list[str] | None = None,
        strategies: list[str] | None = None,
        limit: int = 6,
    ) -> list[str]:
        """Short text snippets to inject into a session's system prompt."""
        return [i["text"] for i in self.list(symbols, strategies, limit)]

    def ranked(
        self,
        query: str,
        symbols: list[str] | None = None,
        strategies: list[str] | None = None,
        limit: int = 8,
        owner: str | None = None,
        total_chars: int = 800,
        mode: str = "auto",
    ) -> list[dict]:
        """Teach-aware ranking over THIS store (P0-2 §5.4.2).

        Delegates to :mod:`app.agent.rag` so a caller and the runner share one
        scoring path; rows carry ``score`` + ``why``. Ranks over the full store (up
        to the soft cap), not the ``list()`` page. ``mode`` (P1-3) selects the
        ranking tier (auto|trigram|hybrid).

        NOT on the live path. The RAG endpoint and the runner call
        ``rag.rag_search``, which builds its corpus from all three stores. The only
        caller today is ``tests/test_rag.py``, which uses this to check the teach
        boost against a store it controls. It is kept as the store-level entry
        point rather than deleted -- that test is real coverage of the scoring, and
        this is a reasonable seam -- but do not assume the app routes through it.
        """
        from .rag import build_corpus, semantic_search

        # The soft cap is module-private as ``_LEARNING_CAP``; P0-2 wrote
        # ``KNOWLEDGE_CAP``, a name this store never had. ``delete()`` was also
        # re-added by the same hunk but already exists above, so it is not
        # duplicated here.
        corpus = build_corpus(knowledge=self.list(limit=_LEARNING_CAP))
        return semantic_search(
            query,
            corpus,
            top_k=limit,
            symbols=symbols,
            strategies=strategies,
            total_chars=total_chars,
            owner=owner,
            mode=mode,
        )

_knowledge: KnowledgeStore | None = None


def knowledge_store() -> KnowledgeStore:
    global _knowledge
    if _knowledge is None:
        _knowledge = KnowledgeStore()
    return _knowledge


# ---------------------------------------------------------------------------
# EpisodeStore — role-tagged episodic memory (debate + risk_triad calls)
# ---------------------------------------------------------------------------

DEFAULT_EPISODES_FILE = DEFAULT_FILE.parent / "episodes.json"

# Frozen copy of DEFAULT_EPISODES_FILE: see _LEGACY_FILE.
_LEGACY_EPISODES_FILE = DEFAULT_EPISODES_FILE

_EPISODE_CAP = 300

_EPISODE_SEQ_EXPR = "(SELECT COALESCE(MAX(seq), 0) FROM episodes)"
_EPISODE_INSERT_SQL = (
    "INSERT INTO episodes (seq, id, ts, kind, stance, session_id, symbols, doc) "
    f"VALUES ({_EPISODE_SEQ_EXPR} + 1, :id, :ts, :kind, :stance, :session_id, "
    ":symbols, :doc)"
)
_EPISODE_SELECT_SQL = (
    "SELECT id, ts, kind, stance, session_id, symbols, doc FROM episodes ORDER BY seq DESC"
)
_EPISODE_ONE_SQL = "SELECT id, ts, kind, stance, session_id, symbols, doc FROM episodes WHERE id = :id"
# The de-dup scan only needs the identifying columns, never the blob.
_EPISODE_KEYS_SQL = "SELECT id, kind, symbols, session_id FROM episodes ORDER BY seq DESC"


def _episode_columns(record: Any) -> dict[str, Any] | None:
    """Map a public/legacy episode record onto ``episodes`` columns.

    ``ideas``/``roles``/``outcomes`` are stored verbatim in ``doc`` (the store
    normalises them on the way in, the legacy import must not); ``None`` for a
    record that cannot be a row (not a dict, or no id).
    """
    if not isinstance(record, dict):
        return None
    eid = str(record.get("id") or "").strip()
    if not eid:
        return None
    symbols = record.get("symbols")
    doc = {
        "ideas": _list_or_empty(record.get("ideas")),
        "roles": _list_or_empty(record.get("roles")),
        "outcomes": _list_or_empty(record.get("outcomes")),
    }
    return {
        "id": eid,
        "ts": _as_float(record.get("ts")),
        "kind": _text(record.get("kind"), "debate"),
        "stance": _text(record.get("stance")),
        "session_id": _text(record.get("session_id")),
        "symbols": _json_text(symbols if isinstance(symbols, list) else []),
        "doc": _json_text(doc),
    }


def _row_to_episode(row: Any) -> dict[str, Any]:
    """Rebuild an episode record from its row (columns + the ``doc`` arrays)."""
    doc = _json_or(row["doc"], {})
    if not isinstance(doc, dict):
        doc = {}
    return {
        "id": row["id"],
        "ts": row["ts"],
        "kind": row["kind"],
        "symbols": _json_list(row["symbols"]),
        "stance": row["stance"],
        "ideas": _list_or_empty(doc.get("ideas")),
        "roles": _list_or_empty(doc.get("roles")),
        "session_id": row["session_id"],
        "outcomes": _list_or_empty(doc.get("outcomes")),
    }


class EpisodeStore:
    """Role-tagged episodic memory of debate calls and their outcomes.

    One SQLite table next to the learnings (``data_cache/axiom.db`` by default,
    ``<path>/../axiom.db`` for an explicit ``path``). Records what the bull/bear
    debate called, per symbol, so future briefs can inject "your track record"
    context and the weekly scorecard can measure it.
    """

    def __init__(self, path: Path | None = None) -> None:
        explicit = None if path is None else Path(path)
        if explicit is not None and explicit != _LEGACY_EPISODES_FILE:
            # An explicit path isolates the store (tests pass
            # ``tmp_path / "episodes.json"`` and share ``tmp_path/axiom.db``).
            self.db_path: Path | None = explicit.parent / "axiom.db"
            self.legacy_path: Path | None = None
        else:
            self.db_path = None
            self.legacy_path = _LEGACY_EPISODES_FILE
        # Historic name for the JSON file this store used to read/write.
        self.path: Path = explicit if explicit is not None else _LEGACY_EPISODES_FILE
        self._ready = False

    # ------------------------------------------------------------ lifecycle --

    @contextmanager
    def _open(self) -> Iterator[Any]:
        """Yield a connection, running one-time schema + legacy setup first."""
        if not self._ready:
            with _INIT_LOCK:
                if not self._ready:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                        self._import_legacy(conn)
                    self._ready = True
        with db.connect(self.db_path) as conn:
            yield conn

    # -------------------------------------------------------- legacy import --

    def _import_legacy(self, conn: Any) -> int:
        """Import the legacy JSON array once (ledger: ``legacy_imports``)."""
        path = self.legacy_path
        if path is None or not path.exists():
            return 0
        key = f"episodes:{path}"
        if db.legacy_import_done(conn, key):
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — a corrupt legacy file must not break boot
            log.warning("legacy episode file %s is unreadable; skipping import", path)
            return 0
        records = raw if isinstance(raw, list) else []
        existing = {row["id"] for row in conn.execute("SELECT id FROM episodes")}
        rows: list[dict[str, Any]] = []
        # Newest-first array → the earliest index gets the highest seq.
        total = len(records)
        for index, record in enumerate(records):
            row = _episode_columns(record)
            if row is None:
                log.warning("legacy episode file %s holds an entry without an id; skipping it", path)
                continue
            if row["id"] in existing:
                continue
            row["seq"] = total - index
            rows.append(row)
        try:
            written = db.insert_many(conn, "episodes", rows)
        except Exception:  # noqa: BLE001 — one bad legacy file must not block boot
            log.exception("legacy episode import failed; continuing without it")
            return 0
        db.record_legacy_import(conn, key, written)
        if written:
            log.info("imported %d episode(s) from %s into SQLite", written, path)
        return written

    # ---------------------------------------------------------------- reads --

    @staticmethod
    def _records(conn: Any) -> list[dict]:
        return [_row_to_episode(row) for row in conn.execute(_EPISODE_SELECT_SQL).fetchall()]

    def _load(self) -> list[dict]:
        """Every episode, newest-inserted first (the JSON array order)."""
        with self._open() as conn:
            return self._records(conn)

    def _save(self, items: list[dict]) -> None:
        """Replace the whole collection (the JSON store's raw writer).

        Kept for the same reason as :meth:`KnowledgeStore._save`; storage
        failures are swallowed and logged, exactly like the atomic JSON write.
        """
        total = len(items)
        rows: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            row = _episode_columns(item)
            if row is None:
                continue
            row["seq"] = total - index
            rows.append(row)
        try:
            with self._open() as conn:
                conn.execute("DELETE FROM episodes")
                db.insert_many(conn, "episodes", rows)
        except Exception:  # noqa: BLE001 — a failed save must not break the caller
            log.exception("failed to rewrite the episode store")

    # --------------------------------------------------------------- writes --

    def add(
        self,
        *,
        ts: float,
        kind: str,
        symbols: list[str],
        stance: str = "",
        ideas: list[dict] | None = None,
        session_id: str = "",
        roles: list[dict] | None = None,
    ) -> dict:
        syms = [str(s).strip().upper() for s in (symbols or []) if str(s).strip()]
        # normalise roles (per-persona claims: {"role", "claim", "confidence"})
        norm_roles: list[dict] = []
        for r in (roles or []):
            if not isinstance(r, dict):
                continue
            role_name = str(r.get("role") or "").strip().lower()
            if not role_name:
                continue
            r_entry: dict[str, Any] = {"role": role_name}
            if r.get("claim") is not None:
                r_entry["claim"] = str(r["claim"]).strip()
            if r.get("confidence") is not None:
                conf_f = _finite(r["confidence"])
                if conf_f is not None:
                    r_entry["confidence"] = conf_f
                elif not isinstance(r["confidence"], (int, float)):
                    # keep non-numeric values verbatim; NaN/Inf numerics are dropped
                    r_entry["confidence"] = r["confidence"]
            norm_roles.append(r_entry)
        # normalise ideas
        norm_ideas: list[dict] = []
        for it in (ideas or []):
            if not isinstance(it, dict):
                continue
            sym = str(it.get("symbol") or "").strip().upper()
            if not sym:
                continue
            entry: dict[str, Any] = {"symbol": sym}
            side = it.get("side") if it.get("side") is not None else it.get("direction")
            if side is not None:
                entry["side"] = str(side).strip().lower()
            if it.get("stance") is not None:
                entry["stance"] = str(it["stance"]).strip()
            if it.get("risk_score") is not None:
                rs = _finite(it["risk_score"])
                if rs is not None:
                    entry["risk_score"] = rs
            if it.get("sizing") is not None:
                entry["sizing"] = str(it["sizing"]).strip()
            norm_ideas.append(entry)

        ts_value = time.time() if ts is None else float(ts)
        rec: dict[str, Any] = {
            "id": str(uuid.uuid4())[:12],
            "ts": ts_value,
            "kind": str(kind or "").strip() or "debate",
            "symbols": syms,
            "stance": str(stance or "").strip(),
            "ideas": norm_ideas,
            "roles": norm_roles,
            "session_id": str(session_id or "").strip(),
            "outcomes": [],
        }
        try:
            with self._open() as conn:
                existing = self._duplicate(conn, kind, set(syms), session_id)
                if existing is not None:
                    return existing
                row = _episode_columns(rec)
                assert row is not None  # ``rec`` always carries an id
                conn.execute(_EPISODE_INSERT_SQL, row)
                self._prune(conn)
        except Exception:  # noqa: BLE001 — episodic memory is best-effort
            log.exception("failed to record episode (kind=%r, session=%r)", kind, session_id)
        return rec

    @staticmethod
    def _duplicate(conn: Any, kind: Any, sym_set: set[str], session_id: Any) -> dict | None:
        """The existing record for an identical (kind, symbols, session_id) call.

        The symbol sets are compared in Python (the column holds a JSON array)
        and ``kind`` is compared with its raw value, exactly like the JSON store
        did over its parsed array.
        """
        wanted_session = str(session_id or "")
        for row in conn.execute(_EPISODE_KEYS_SQL).fetchall():
            if row["kind"] != kind:
                continue
            if {str(s).strip().upper() for s in _json_list(row["symbols"])} != sym_set:
                continue
            if str(row["session_id"] or "") != wanted_session:
                continue
            full = conn.execute(_EPISODE_ONE_SQL, {"id": row["id"]}).fetchone()
            return _row_to_episode(full) if full is not None else None
        return None

    @staticmethod
    def _prune(conn: Any) -> None:
        """Keep only the newest ``_EPISODE_CAP`` rows (the old list slice)."""
        conn.execute(
            "DELETE FROM episodes WHERE id NOT IN ("
            "SELECT id FROM episodes ORDER BY seq DESC LIMIT :cap)",
            {"cap": _EPISODE_CAP},
        )

    def update_outcome(self, eid: str, outcomes: list[dict], roles_correct: dict | None = None) -> bool:
        """Store realized outcomes on an episode.

        ``roles_correct`` (optional, shaped ``{"bull": True, "bear": False}``)
        merges per-role correctness onto the record's ``roles`` entries: the
        bull argues FOR the trades so it inherits the episode verdict, while
        the bear's correctness is the inverse. Legacy records without
        ``roles`` are left untouched.
        """
        try:
            with self._open() as conn:
                row = conn.execute(
                    "SELECT doc FROM episodes WHERE id = :id", {"id": str(eid)}
                ).fetchone()
                if row is None:
                    return False
                doc = _json_or(row["doc"], {})
                if not isinstance(doc, dict):
                    doc = {}
                norm: list[dict] = []
                for o in (outcomes or []):
                    if not isinstance(o, dict):
                        continue
                    sym = str(o.get("symbol") or "").strip().upper()
                    if not sym:
                        continue
                    entry: dict[str, Any] = {"symbol": sym}
                    side = o.get("side") if o.get("side") is not None else o.get("direction")
                    if side is not None:
                        entry["side"] = str(side).strip().lower()
                    rr = o.get("realized_return_pct")
                    if rr is None:
                        rr = o.get("realized_return")
                    if rr is None:
                        rr = o.get("return_pct")
                    if rr is not None:
                        rr_f = _finite(rr)
                        if rr_f is not None:
                            entry["realized_return_pct"] = rr_f
                    if o.get("correct") is not None:
                        entry["correct"] = bool(o["correct"])
                    elif o.get("hit") is not None:
                        entry["hit"] = bool(o["hit"])
                        entry["correct"] = bool(o["hit"])
                    # keep hit alias if correct exists
                    if "correct" in entry:
                        entry["hit"] = bool(entry["correct"])
                    norm.append(entry)
                doc["outcomes"] = norm
                if isinstance(roles_correct, dict):
                    try:
                        for r in doc.get("roles") or []:
                            if not isinstance(r, dict):
                                continue
                            role_name = str(r.get("role") or "").strip().lower()
                            val = roles_correct.get(role_name)
                            if val is not None:
                                r["correct"] = bool(val)
                    except Exception:  # noqa: BLE001
                        pass
                conn.execute(
                    "UPDATE episodes SET doc = :doc WHERE id = :id",
                    {"doc": _json_text(doc), "id": str(eid)},
                )
            return True
        except Exception:  # noqa: BLE001 — a broken episode must never break the caller
            log.exception("failed to update the outcome of episode %r", eid)
            return False

    def for_symbols(self, symbols: list[str], limit: int = 8) -> list[dict]:
        try:
            syms = {str(s).strip().upper() for s in (symbols or []) if str(s).strip()}
            if not syms:
                return []
            items = self._load()
            out: list[dict] = []
            for rec in items:
                try:
                    rec_syms = {str(s).strip().upper() for s in rec.get("symbols", [])}
                    # also check ideas symbols for robustness
                    for idea in rec.get("ideas") or []:
                        if isinstance(idea, dict) and idea.get("symbol"):
                            rec_syms.add(str(idea["symbol"]).strip().upper())
                    if rec_syms & syms:
                        out.append(rec)
                        if len(out) >= int(limit):
                            break
                except Exception:  # noqa: BLE001
                    continue
            return out
        except Exception:  # noqa: BLE001
            return []

    def context_block(self, symbols: list[str], limit: int = 6) -> str:
        try:
            eps = self.for_symbols(symbols, limit=limit)
            if not eps:
                return ""
            lines: list[str] = []
            for rec in eps:
                try:
                    ts = rec.get("ts")
                    try:
                        dt_str = time.strftime("%Y-%m-%d", time.gmtime(float(ts))) if ts else "unknown"
                    except Exception:  # noqa: BLE001
                        dt_str = str(ts)[:10] if ts else "unknown"
                    stance = str(rec.get("stance") or "").strip()
                    outcomes = rec.get("outcomes") or []
                    # outcome lookup by symbol
                    outcome_by_sym: dict[str, dict] = {}
                    for o in outcomes:
                        if isinstance(o, dict) and o.get("symbol"):
                            outcome_by_sym[str(o["symbol"]).strip().upper()] = o
                    # emit one line per idea if ideas exist, else per symbol
                    ideas = rec.get("ideas") or []
                    if ideas:
                        for idea in ideas:
                            if not isinstance(idea, dict):
                                continue
                            sym = str(idea.get("symbol") or "").strip().upper()
                            if not sym:
                                continue
                            # filter to requested symbols when provided
                            req = {str(s).strip().upper() for s in (symbols or []) if str(s).strip()}
                            if req and sym not in req:
                                continue
                            side = str(idea.get("side") or idea.get("stance") or "").strip().lower()
                            if not side:
                                side = stance.lower() if stance else "long"
                            stance_part = f" (debate stance: {stance})" if stance else ""
                            # also include idea stance if present
                            idea_stance = str(idea.get("stance") or "").strip()
                            if idea_stance and idea_stance.lower() != stance.lower():
                                stance_part = f" (debate stance: {idea_stance})"
                            out = outcome_by_sym.get(sym)
                            if out is not None:
                                rr = out.get("realized_return_pct")
                                # format return
                                if isinstance(rr, (int, float)):
                                    rr_str = f"{rr:+.1f}%"
                                else:
                                    rr_str = "N/A"
                                # decide HIT/MISS: prefer correct/hit, else infer from return vs side
                                correct = out.get("correct")
                                if correct is None:
                                    correct = out.get("hit")
                                if correct is None and isinstance(rr, (int, float)):
                                    is_long = side not in ("short", "bear", "sell")
                                    correct = (rr > 0) if is_long else (rr > 0)
                                    # in episodic memory outcomes hold the raw
                                    # realized_return_pct, so a positive value is
                                    # a HIT for a short thesis too: rr > 0 either way
                                hit_label = "HIT" if correct else "MISS" if correct is not None else "N/A"
                                # phrasing: for MISS on short we add "vs short thesis"
                                vs_part = ""
                                if hit_label == "MISS" and side == "short":
                                    vs_part = " vs short thesis"
                                lines.append(f"- {dt_str} {sym} {side}{stance_part} → {rr_str}{vs_part} ({hit_label})")
                            else:
                                lines.append(f"- {dt_str} {sym} {side}{stance_part} (no outcome yet)")
                            if len(lines) >= int(limit):
                                break
                    else:
                        # no ideas — emit per symbol
                        for sym in rec.get("symbols", []):
                            s = str(sym).strip().upper()
                            if not s:
                                continue
                            req = {str(x).strip().upper() for x in (symbols or []) if str(x).strip()}
                            if req and s not in req:
                                continue
                            out = outcome_by_sym.get(s)
                            if out is not None:
                                rr = out.get("realized_return_pct")
                                rr_str = f"{rr:+.1f}%" if isinstance(rr, (int, float)) else "N/A"
                                correct = out.get("correct")
                                if correct is None:
                                    correct = out.get("hit")
                                hit_label = "HIT" if correct else "MISS" if correct is not None else "N/A"
                                lines.append(f"- {dt_str} {s} {stance} → {rr_str} ({hit_label})")
                            else:
                                lines.append(f"- {dt_str} {s} {stance} (no outcome yet)")
                    if len(lines) >= int(limit):
                        break
                except Exception:  # noqa: BLE001
                    continue
            if not lines:
                return ""
            return "\n".join(lines[: int(limit)])
        except Exception:  # noqa: BLE001
            return ""

    def role_context(self, role: str, symbols: list[str], limit: int = 8) -> str:
        """Markdown block of THIS persona's track record, newest first.

        Shows evaluated calls as
        ``- 2026-08-18 NVDA long — claimed "..." (conf 7) → MISS (-3.1%)``
        lines. When any episode for this role has a scored outcome, only
        scored episodes are shown; otherwise recent unscored calls are listed
        without a HIT/MISS suffix. Returns "" when nothing matches; never
        raises.
        """
        try:
            rl = str(role or "").strip().lower()
            if not rl:
                return ""
            req = {str(s).strip().upper() for s in (symbols or []) if str(s).strip()}
            matched: list[tuple[dict, dict]] = []
            for rec in self._load():
                try:
                    if req:
                        rec_syms = {str(s).strip().upper() for s in rec.get("symbols", [])}
                        for idea in rec.get("ideas") or []:
                            if isinstance(idea, dict) and idea.get("symbol"):
                                rec_syms.add(str(idea["symbol"]).strip().upper())
                        if not (rec_syms & req):
                            continue
                    entry = None
                    for r in rec.get("roles") or []:
                        if isinstance(r, dict) and str(r.get("role") or "").strip().lower() == rl:
                            entry = r
                            break
                    if entry is None:
                        continue
                    matched.append((rec, entry))
                except Exception:  # noqa: BLE001
                    continue
            if not matched:
                return ""

            def _side_of(rec: dict) -> str:
                for i in rec.get("ideas") or []:
                    if isinstance(i, dict):
                        sd = str(i.get("side") or i.get("direction") or "").strip().lower()
                        if sd:
                            return sd
                st = str(rec.get("stance") or "").strip().lower()
                if st.startswith("bull"):
                    return "long"
                if st.startswith("bear"):
                    return "short"
                return ""

            def _first_return(rec: dict) -> float | None:
                for o in rec.get("outcomes") or []:
                    if isinstance(o, dict) and isinstance(o.get("realized_return_pct"), (int, float)):
                        return float(o["realized_return_pct"])
                return None

            evaluated = [(rec, e) for rec, e in matched if e.get("correct") is not None]
            chosen = evaluated if evaluated else matched
            if evaluated:
                hits = sum(1 for _, e in chosen if bool(e.get("correct")))
                misses = len(chosen) - hits
            else:
                hits = misses = 0
            if evaluated:
                header = (
                    "Your past {n} calls as the {role} researcher: {h} hits, {m} misses.".format(
                        n=len(chosen), role=rl, h=hits, m=misses
                    )
                )
            else:
                header = "Your past {n} calls as the {role} researcher:".format(n=len(chosen), role=rl)
            lines = [header]
            shown = 0
            for rec, entry in chosen:
                if shown >= int(limit):
                    break
                try:
                    ts = rec.get("ts")
                    try:
                        dt_str = time.strftime("%Y-%m-%d", time.gmtime(float(ts))) if ts else "unknown"
                    except Exception:  # noqa: BLE001
                        dt_str = str(ts)[:10] if ts else "unknown"
                    syms_str = ", ".join(str(s).upper() for s in (rec.get("symbols") or [])[:4]) or "?"
                    side = _side_of(rec)
                    head_part = syms_str + ((" " + side) if side else "")
                    conf_part = ""
                    conf = entry.get("confidence")
                    if conf is not None:
                        try:
                            cf = float(conf)
                            conf_val = str(int(cf)) if abs(cf - round(cf)) < 1e-9 else "{:.1f}".format(cf)
                            conf_part = " (conf {})".format(conf_val)
                        except (TypeError, ValueError):
                            conf_part = ""
                    claim = str(entry.get("claim") or "").strip()
                    claim_part = ' — claimed "{}"'.format(claim) if claim else ""
                    line = "- {} {}{}{}".format(dt_str, head_part, claim_part, conf_part)
                    if entry.get("correct") is not None:
                        rr = _first_return(rec)
                        rr_str = "{:+.1f}%".format(rr) if rr is not None else "N/A"
                        line += " → {} ({})".format("HIT" if bool(entry["correct"]) else "MISS", rr_str)
                    lines.append(line)
                    shown += 1
                except Exception:  # noqa: BLE001
                    continue
            if len(lines) <= 1:
                return ""
            return "\n".join(lines[: int(limit) + 1])
        except Exception:  # noqa: BLE001
            return ""

    def stats(self, symbols: list[str] | None = None, days: int = 90) -> dict:
        try:
            now = time.time()
            cutoff = now - float(days) * 86400
            items = self._load()
            # filter by age
            recent = []
            for rec in items:
                try:
                    ts = float(rec.get("ts", 0))
                    if ts < cutoff:
                        continue
                    recent.append(rec)
                except Exception:  # noqa: BLE001
                    continue
            # filter by symbols if provided
            if symbols:
                syms = {str(s).strip().upper() for s in symbols if str(s).strip()}
                if syms:
                    filtered: list[dict] = []
                    for rec in recent:
                        try:
                            rec_syms = {str(s).strip().upper() for s in rec.get("symbols", [])}
                            for idea in rec.get("ideas") or []:
                                if isinstance(idea, dict) and idea.get("symbol"):
                                    rec_syms.add(str(idea["symbol"]).strip().upper())
                            # also outcomes symbols
                            for o in rec.get("outcomes") or []:
                                if isinstance(o, dict) and o.get("symbol"):
                                    rec_syms.add(str(o["symbol"]).strip().upper())
                            if rec_syms & syms:
                                filtered.append(rec)
                        except Exception:  # noqa: BLE001
                            continue
                    recent = filtered
            # count HIT/MISS over episodes WITH outcomes (per-outcome counting)
            n = 0
            hits = 0
            misses = 0
            for rec in recent:
                try:
                    outcomes = rec.get("outcomes") or []
                    if not outcomes:
                        continue
                    for o in outcomes:
                        if not isinstance(o, dict):
                            continue
                        correct = o.get("correct")
                        if correct is None:
                            correct = o.get("hit")
                        if correct is None:
                            continue
                        n += 1
                        if bool(correct):
                            hits += 1
                        else:
                            misses += 1
                except Exception:  # noqa: BLE001
                    continue
            hit_rate: float | None = None
            if n > 0:
                try:
                    hit_rate = round(hits / n, 4)
                except Exception:  # noqa: BLE001
                    hit_rate = None
            return {"n": int(n), "hits": int(hits), "misses": int(misses), "hit_rate": hit_rate}
        except Exception:  # noqa: BLE001
            return {"n": 0, "hits": 0, "misses": 0, "hit_rate": None}

    def stats_by_role(self, days: int = 90) -> dict:
        """Per-persona accuracy over role entries with outcomes in the window.

        Returns ``{"bull": {"n", "hits", "misses", "hit_rate"}, "bear": {...}}``;
        ``hit_rate`` is None when the bucket is empty. Never raises.
        """
        empty = {"n": 0, "hits": 0, "misses": 0, "hit_rate": None}
        out: dict[str, dict] = {"bull": dict(empty), "bear": dict(empty)}
        try:
            now = time.time()
            cutoff = now - float(days) * 86400
            for rec in self._load():
                try:
                    ts = float(rec.get("ts", 0))
                    if ts < cutoff:
                        continue
                    for r in rec.get("roles") or []:
                        if not isinstance(r, dict):
                            continue
                        role_name = str(r.get("role") or "").strip().lower()
                        if role_name not in out:
                            continue
                        correct = r.get("correct")
                        if correct is None:
                            continue
                        out[role_name]["n"] += 1
                        if bool(correct):
                            out[role_name]["hits"] += 1
                        else:
                            out[role_name]["misses"] += 1
                except Exception:  # noqa: BLE001
                    continue
            for bucket in out.values():
                if bucket["n"] > 0:
                    try:
                        bucket["hit_rate"] = round(bucket["hits"] / bucket["n"], 4)
                    except Exception:  # noqa: BLE001
                        bucket["hit_rate"] = None
            return out
        except Exception:  # noqa: BLE001
            return {"bull": dict(empty), "bear": dict(empty)}


_episodes: EpisodeStore | None = None


def episode_store(path: Path | None = None) -> EpisodeStore:
    global _episodes
    if _episodes is None or path is not None:
        _episodes = EpisodeStore(path=path) if path is not None else EpisodeStore()
    return _episodes
