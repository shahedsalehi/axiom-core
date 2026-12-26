"""Research memos — the compounding knowledge layer on top of trade ideas.

Every trade idea becomes a structured research memo: thesis → evidence trail →
catalysts → risks → sizing → status (watch → research → active → dropped).

Memos live in SQLite (the `memos` table) like every other metadata store now: the
fields a list or filter touches are columns and the free-form body is a `doc` blob.
A memo links to a plan by `plan_id` when one exists, but also works standalone per
symbol. The legacy one-file-per-memo directory is imported once, on first use.

Module-level functions (list_memos/get_memo/save_memo/update_memo_status/
research_health) are pure-ish: they never raise on missing files, missing
directories, or corrupt JSON — the API layer converts their results into
proper 404/400 responses.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .core import db

logger = logging.getLogger(__name__)

DEFAULT_ROOT = Path(__file__).resolve().parent.parent / "data_cache" / "agent" / "memos"

# Frozen at import. Tests rebind the module global and then pass that same path
# explicitly, and comparing an explicit argument against the *live* global is how a
# store concludes it is the default one and writes the real database.
_LEGACY_ROOT = DEFAULT_ROOT

# Guards the one-time schema + legacy import. Deliberately separate from the
# per-store lock save() holds while it opens a connection.
_INIT_LOCK = threading.Lock()

VALID_STATUSES = ("watch", "research", "active", "dropped")

_VALID_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CREATED_AT_RE = re.compile(r'"created_at"\s*:\s*"([^"]*)"')


def _valid_id(memo_id: str) -> bool:
    return bool(memo_id) and _VALID_ID_RE.match(str(memo_id)) is not None

STATUS_LABELS = {
    "watch": "Watch",
    "research": "Research",
    "active": "Active",
    "dropped": "Dropped",
}


def _now() -> float:
    return time.time()


def _stamp(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or _now()).strftime("%Y-%m-%d %H:%M:%S.%f")


# Columns promoted out of the memo body; everything else rides in `doc`.
_MEMO_COLUMN_KEYS = frozenset(
    {"id", "seq", "symbol", "status", "plan_id", "created_at", "updated_at", "owner_user"}
)
_REVISION_FIELDS = ("symbol", "status", "plan_id", "thesis", "evidence_trail", "catalysts", "risks", "sizing", "notes")


class MemoNotFound(LookupError):
    """The requested memo is outside the caller's scope."""


def _record_revision(conn: Any, values: dict[str, Any], *, baseline: bool = False) -> None:
    conn.execute(
        "INSERT INTO memo_revisions (memo_id, revision, symbol, status, plan_id, saved_at, owner_user, doc, baseline) "
        "VALUES (:id, (SELECT COALESCE(MAX(revision), 0) + 1 FROM memo_revisions WHERE memo_id = :id), "
        ":symbol, :status, :plan_id, :saved_at, :owner_user, :doc, :baseline)",
        {**values, "symbol": values["symbol"].upper(), "saved_at": values["updated_at"] or values["created_at"],
         "baseline": int(baseline)},
    )


def _to_columns(memo: dict) -> dict[str, Any]:
    """Split a memo into its columns plus the ``doc`` remainder."""
    rest = {k: v for k, v in memo.items() if k not in _MEMO_COLUMN_KEYS}
    return {
        "id": str(memo.get("id") or ""),
        "symbol": str(memo.get("symbol") or ""),
        "status": str(memo.get("status") or "watch"),
        "plan_id": str(memo.get("plan_id") or ""),
        "created_at": str(memo.get("created_at") or ""),
        "updated_at": str(memo.get("updated_at") or ""),
        "owner_user": str(memo.get("owner_user") or ""),
        "doc": json.dumps(rest, ensure_ascii=False, default=str),
    }


def _decode_doc(value: str) -> dict[str, Any]:
    try:
        body = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _to_public(row: Any) -> dict[str, Any]:
    """Rebuild a memo from its row — body first, then the columns win."""
    out = _decode_doc(row["doc"])
    for key in ("id", "symbol", "status", "plan_id", "created_at", "updated_at", "owner_user"):
        out[key] = row[key]
    return out


class MemoStore:
    """SQLite-backed research memos (the schema is owned by app.core.db)."""

    def __init__(self, root: Path | None = None, *, db_path: str | Path | None = None) -> None:
        if db_path is not None:
            self.db_path: Path | None = Path(db_path)
        elif root is not None and Path(root) != _LEGACY_ROOT:
            # An explicit root isolates the store: the database sits beside it.
            self.db_path = Path(root).parent / "axiom.db"
        else:
            self.db_path = None  # the application database
        is_default = root is None or Path(root) == _LEGACY_ROOT
        self.legacy_root: Path | None = _LEGACY_ROOT if is_default else None
        # Kept for callers that read it; the store no longer uses a directory.
        self.root = Path(root) if root is not None else _LEGACY_ROOT
        self._lock = threading.RLock()
        self._ready = False

    # ------------------------------------------------------------ lifecycle --

    @contextmanager
    def _open(self) -> Iterator[Any]:
        """Yield a connection, running the one-time schema + legacy setup first."""
        if not self._ready:
            with _INIT_LOCK:
                if not self._ready:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                        self._import_legacy(conn)
                    self._ready = True
        with db.connect(self.db_path) as conn:
            yield conn

    def _import_legacy(self, conn: Any) -> int:
        """Import the legacy one-file-per-memo directory once (ledger-keyed).

        A file that will not parse is logged and skipped rather than quarantined:
        renaming files during a migration is how the same data gets lost twice, and
        the value in an unparsable file is unrecoverable either way.
        """
        root = self.legacy_root
        if root is None or not root.exists():
            return 0
        key = f"memos:{root}"
        if db.legacy_import_done(conn, key):
            return 0
        rows: list[dict[str, Any]] = []
        for index, path in enumerate(sorted(root.glob("*.json"))):
            if ".corrupt-" in path.stem:
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 - one bad file must not block boot
                logger.warning("legacy memo %s is unreadable; skipping", path)
                continue
            if not isinstance(record, dict):
                continue
            columns = _to_columns(record)
            columns["id"] = columns["id"] or path.stem
            columns["seq"] = index + 1
            rows.append(columns)
        written = db.insert_many(conn, "memos", rows)
        for row in rows:
            _record_revision(conn, row, baseline=True)
        db.record_legacy_import(conn, key, written)
        if written:
            logger.info("imported %d memo(s) from %s into SQLite", written, root)
        return written

    def save(self, payload: dict, owner: str = "") -> dict:
        """Create or update a memo, idempotent by memo_id. Unknown ids create a
        fresh memo; a payload without an id gets a new one. Raises ValueError
        on an invalid id or an invalid status (the API maps it to a 400)."""
        payload = payload or {}
        memo_id = str(payload.get("id") or "").strip()
        if not memo_id:
            memo_id = uuid.uuid4().hex
        if not _valid_id(memo_id):
            raise ValueError(
                f"Invalid memo id {memo_id!r}. Allowed: letters, digits, '_' and '-' (1-64 characters)."
            )
        raw_status = str(payload.get("status") or "").strip()
        if raw_status and raw_status not in VALID_STATUSES:
            raise ValueError(f"Invalid status '{raw_status}'. Allowed: {', '.join(VALID_STATUSES)}.")
        return self._save(memo_id, payload, owner=owner) or {}

    def _save(self, memo_id: str, payload: dict, *, owner: str, create: bool = True) -> dict | None:
        from .core.accounts import owner_visible

        memo = {"id": memo_id}
        try:
            with self._lock, self._open() as conn:
                # Take the write lock before reading so two writers merge against the same revision order.
                conn.execute("UPDATE memos SET seq = seq WHERE id = :id", {"id": memo_id})
                row = conn.execute("SELECT * FROM memos WHERE id = :id", {"id": memo_id}).fetchone()
                if row is None and not create:
                    return None
                existing = _to_public(row) if row is not None else {}
                if existing and not owner_visible(existing["owner_user"], owner):
                    raise MemoNotFound(memo_id)
                memo = self._merge(memo_id, existing, payload, owner)
                values = _to_columns(memo)
                before, after = _memo_view(existing), _memo_view(memo)
                changed = not existing or any(before[key] != after[key] for key in _REVISION_FIELDS)
                conn.execute(
                    "INSERT INTO memos "
                    "(id, seq, symbol, status, plan_id, created_at, updated_at, owner_user, doc) VALUES "
                    "(:id, (SELECT COALESCE(MAX(seq), 0) FROM memos) + 1, :symbol, :status, "
                    ":plan_id, :created_at, :updated_at, :owner_user, :doc) "
                    "ON CONFLICT(id) DO UPDATE SET symbol = excluded.symbol, "
                    "status = excluded.status, plan_id = excluded.plan_id, "
                    "created_at = excluded.created_at, updated_at = excluded.updated_at, "
                    "owner_user = excluded.owner_user, doc = excluded.doc",
                    values,
                )
                if changed:
                    _record_revision(conn, values)
        except MemoNotFound:
            raise
        except Exception as exc:  # noqa: BLE001 - a store failure must not 500 the API
            memo.update(persisted=False, error="memo could not be persisted")
            logger.warning("memo save failed for id=%s: %s", memo_id, exc)
        return memo

    @staticmethod
    def _merge(memo_id: str, existing: dict, payload: dict, owner: str) -> dict:
        memo = {**existing, **{key: value for key, value in payload.items() if value is not None}}
        memo["id"] = memo_id
        memo["owner_user"] = existing["owner_user"] if existing else owner or ""
        memo["symbol"] = str(memo.get("symbol") or existing.get("symbol") or "").strip().upper()
        memo["status"] = str(payload.get("status") or "").strip() or existing.get("status") or "watch"
        evidence = memo.get("evidence_trail", [])
        memo["evidence_trail"] = evidence if isinstance(evidence, list) else [evidence]
        for key in ("thesis", "catalysts", "risks", "sizing", "notes", "plan_id"):
            memo[key] = str(memo.get(key) or "")
        now = _stamp()
        memo["created_at"] = existing.get("created_at") or now
        memo["updated_at"] = now
        return memo

    def get(self, memo_id: str) -> dict | None:
        if not _valid_id(memo_id):
            return None
        with self._open() as conn:
            row = conn.execute("SELECT * FROM memos WHERE id = :id", {"id": memo_id}).fetchone()
        return _to_public(row) if row is not None else None

    def list(self, limit: int = 200, scope: str | None = None) -> list[dict]:
        try:
            where = ""
            params: dict[str, Any] = {}
            if scope is not None:
                from .core.accounts import owner_where

                clause, extra = owner_where(scope, "owner_user")
                if clause:
                    where = f" WHERE {clause}"
                    params.update(extra)
            with self._open() as conn:
                rows = conn.execute(
                    f"SELECT * FROM memos{where} ORDER BY created_at DESC, seq DESC",
                    params,
                ).fetchall()
        except Exception:  # noqa: BLE001 - never raise on store failures
            return []
        out = [_memo_view(_to_public(row)) for row in rows]
        return out[:limit] if limit else out

    def delete(self, memo_id: str) -> bool:
        if not _valid_id(memo_id):
            return False
        try:
            with self._open() as conn:
                cur = conn.execute("DELETE FROM memos WHERE id = :id", {"id": memo_id})
        except Exception:  # noqa: BLE001
            return False
        return cur.rowcount > 0

    def revisions(self, symbol: str, *, scope: str, limit: int = 24) -> list[dict]:
        """Read the scoped history for the ticker, including older symbols on revised memos."""
        from .core.accounts import owner_where

        predicates = ["r.symbol = :symbol"]
        params = {"symbol": symbol.upper(), "limit": limit}
        for column in ("m.owner_user", "r.owner_user"):
            clause, bindings = owner_where(scope, column)
            if clause:
                predicates.append(clause)
                params.update(bindings)
        where = " AND ".join(predicates)
        with self._open() as conn:
            rows = conn.execute(
                "SELECT r.* FROM memo_revisions AS r JOIN memos AS m ON m.id = r.memo_id "
                f"WHERE {where} ORDER BY r.saved_at DESC, r.revision DESC, r.memo_id LIMIT :limit", params,
            ).fetchall()
        history = []
        for row in rows:
            body = _decode_doc(row["doc"])
            history.append({
                "memo_id": row["memo_id"], "revision": row["revision"], "saved_at": row["saved_at"],
                "baseline": bool(row["baseline"]), "status": row["status"], "symbol": row["symbol"],
                "thesis": body.get("thesis"), "catalysts": body.get("catalysts"),
            })
        return history

    def update_status(self, memo_id: str, status: str, *, owner: str = "") -> dict | None:
        """Status transition only; returns the updated memo or None when the
        memo does not exist (or the id is invalid). Invalid statuses are
        rejected (ValueError)."""
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status '{status}'. Allowed: {', '.join(VALID_STATUSES)}.")
        if not _valid_id(memo_id):
            return None
        return self._save(memo_id, {"status": status}, owner=owner, create=False)


_memos: MemoStore | None = None


def memo_store() -> MemoStore:
    global _memos
    if _memos is None:
        _memos = MemoStore()
    return _memos


def _store(root: Path | None = None) -> MemoStore:
    return MemoStore(root) if root is not None else memo_store()


def _memo_view(memo: dict) -> dict:
    """List/health-friendly projection with every expected field present."""
    return {
        "id": memo.get("id", ""),
        "symbol": memo.get("symbol", ""),
        "thesis": memo.get("thesis", ""),
        "evidence_trail": memo.get("evidence_trail") or [],
        "catalysts": memo.get("catalysts", ""),
        "risks": memo.get("risks", ""),
        "sizing": memo.get("sizing", ""),
        "status": memo.get("status", "watch"),
        "notes": memo.get("notes", ""),
        "plan_id": memo.get("plan_id", ""),
        "created_at": memo.get("created_at", ""),
        "updated_at": memo.get("updated_at", ""),
        "owner_user": memo.get("owner_user", ""),
    }


def list_memos(root: Path | None = None, scope: str | None = None) -> dict:
    """All memos visible to ``scope``, newest first: {memos: [...]}. Graceful empty."""
    try:
        return {"memos": _store(root).list(scope=scope)}
    except Exception:  # noqa: BLE001 — never raise on store failures
        return {"memos": []}


def get_memo(memo_id: str, root: Path | None = None) -> dict | None:
    """Single memo by id, or None when missing/corrupt — never raises."""
    try:
        return _store(root).get(str(memo_id))
    except Exception:  # noqa: BLE001
        return None


def save_memo(payload: dict, root: Path | None = None, owner: str = "") -> dict:
    """Create/update a memo, idempotent by memo_id. Invalid ids/statuses are
    rejected with ValueError (mapped to 400 by the API). Never raises on
    missing directories or persistence failures."""
    try:
        return _store(root).save(payload or {}, owner=owner)
    except (ValueError, MemoNotFound):
        raise
    except Exception:  # noqa: BLE001 — return the (best-effort) memo shape
        memo_id = str((payload or {}).get("id") or "") or uuid.uuid4().hex
        return _memo_view(
            {
                "id": memo_id,
                "symbol": str((payload or {}).get("symbol") or ""),
                "status": str((payload or {}).get("status") or "watch"),
                "updated_at": _stamp(),
                "persisted": False,
            }
        )


def update_memo_status(memo_id: str, status: str, root: Path | None = None, *, owner: str = "") -> dict | None:
    """Status transition only. None when the memo is missing; ValueError on an
    invalid status — never raises on missing files."""
    try:
        return _store(root).update_status(str(memo_id), str(status), owner=owner)
    except ValueError:
        raise
    except MemoNotFound:
        return None
    except Exception:  # noqa: BLE001
        return None


def _is_stale(memo: dict, days: int = 7, now: datetime | None = None) -> bool:
    """True when the memo was last updated >= `days` days ago. Unparseable or
    missing timestamps are treated as not stale (defensive)."""
    raw = str(memo.get("updated_at") or "")
    if not raw:
        return False
    updated: datetime | None = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            updated = datetime.strptime(raw, fmt)
            break
        except ValueError:
            continue
    if updated is None:
        try:
            updated = datetime.fromisoformat(raw)
        except ValueError:
            return False
    delta = (now or datetime.now()) - updated
    return delta.days >= days


def _is_pending(memo: dict) -> list[str]:
    """Which required fields are missing (incomplete memo)."""
    missing: list[str] = []
    if not str(memo.get("thesis") or "").strip():
        missing.append("thesis")
    if not str(memo.get("risks") or "").strip():
        missing.append("risks")
    return missing


def research_health(root: Path | None = None) -> dict:
    """Research-health dashboard (#5): total memos, counts by status, stale
    memos (not updated in >= 7 days), and incomplete (pending) memos. Pure
    calculation over the store — never raises, graceful empty."""
    try:
        memos = _store(root).list(limit=1000)
    except Exception:  # noqa: BLE001
        memos = []
    total = len(memos)
    by_status: dict[str, int] = {}
    stale: list[dict] = []
    pending: list[dict] = []
    for m in memos:
        status = m.get("status", "watch")
        by_status[status] = by_status.get(status, 0) + 1
        if _is_stale(m):
            stale.append(
                {
                    "id": m.get("id", ""),
                    "symbol": m.get("symbol", ""),
                    "status": status,
                    "updated_at": m.get("updated_at", ""),
                }
            )
        missing = _is_pending(m)
        if missing:
            pending.append(
                {
                    "id": m.get("id", ""),
                    "symbol": m.get("symbol", ""),
                    "status": status,
                    "missing": missing,
                }
            )
    note = (
        "Memos not updated in the last 7 days are stale; memos missing a thesis "
        "or risks are flagged as pending completion."
    )
    if not total:
        note = "No research memos yet — create one to start building the knowledge base."
    return {
        "total": total,
        "by_status": by_status,
        "stale": stale,
        "pending": pending,
        "note": note,
    }
