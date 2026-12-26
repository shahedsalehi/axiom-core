"""Shareable report links (feature #32).

Stores a snapshot of a finished research session (title, report, critique,
provider) under a random id so it can be shared with a plain link. The share
page renders it read-only.

Storage
-------
Shares live in SQLite (``shares``) via :mod:`app.core.db`, the app's
transactional store. ``id``/``seq``/``ts``/``title``/``provider`` are real
columns and the bulky remainder (``report``, ``critique``) sits in the ``doc``
JSON column. A legacy ``data_cache/agent/shares/*.json`` directory is imported
once, on first use, into the application database and recorded in
``legacy_imports``. An explicitly isolated store (tests pass their own ``root``)
imports nothing.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..core import db

log = logging.getLogger("axiom.agent.shares")

DEFAULT_ROOT = Path(__file__).resolve().parent.parent.parent / "data_cache" / "agent" / "shares"

# Frozen at import. Tests monkeypatch ``DEFAULT_ROOT`` and then pass that same
# path explicitly; comparing an explicit argument against the *live* global would
# make such a store believe it is the default one and write the real database.
_LEGACY_ROOT = DEFAULT_ROOT

# Promoted to columns; everything else in a share lives in the ``doc`` blob.
_COLUMN_KEYS = frozenset({"id", "seq", "ts", "title", "provider"})

_INIT_LOCK = threading.Lock()


class ShareStore:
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
        # Kept for callers that read it; the store itself no longer uses a
        # directory of JSON files.
        self.root = Path(root) if root is not None else _LEGACY_ROOT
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

    def _import_legacy(self, conn: Any) -> int:
        """Import a legacy one-file-per-share directory once (ledger-keyed)."""
        root = self.legacy_root
        if root is None or not root.exists():
            return 0
        key = f"shares:{root}"
        if db.legacy_import_done(conn, key):
            return 0
        rows: list[dict[str, Any]] = []
        files = sorted(root.glob("*.json"))
        for index, path in enumerate(files):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 - a corrupt legacy file must not break boot
                log.warning("legacy share %s is unreadable; skipping", path)
                continue
            if not isinstance(record, dict):
                continue
            columns = _to_columns(record)
            columns["id"] = columns["id"] or path.stem
            columns["seq"] = index + 1
            rows.append(columns)
        written = db.insert_many(conn, "shares", rows)
        db.record_legacy_import(conn, key, written)
        if written:
            log.info("imported %d share(s) from %s into SQLite", written, root)
        return written

    # --------------------------------------------------------------- public --

    def create(
        self,
        title: str,
        report: str,
        critique: dict | None = None,
        provider: str = "",
        *,
        ttl_seconds: int | None = None,
    ) -> dict:
        """Snapshot a report and return the stored share record."""
        now = time.time()
        share: dict[str, Any] = {
            "id": secrets.token_urlsafe(24),
            "ts": now,
            "title": (title or "Research report")[:200],
            "report": (report or "")[:20000],
            "critique": critique or None,
            "provider": provider,
        }
        if ttl_seconds is not None and int(ttl_seconds) > 0:
            share["expires_at"] = now + int(ttl_seconds)
        with self._open() as conn:
            conn.execute(
                "INSERT INTO shares (id, seq, ts, title, provider, doc) VALUES "
                "(:id, (SELECT COALESCE(MAX(seq), 0) FROM shares) + 1, :ts, :title, :provider, :doc)",
                _to_columns(share),
            )
        return share

    def get(self, share_id: str) -> dict | None:
        """Fetch one share, or None when it does not exist or has expired."""
        with self._open() as conn:
            row = conn.execute(
                "SELECT * FROM shares WHERE id = :id", {"id": share_id}
            ).fetchone()
        if row is None:
            return None
        public = _to_public(row)
        exp = public.pop("_expires_at", None)
        if exp is not None and float(exp) <= time.time():
            return None
        return public

    def delete(self, share_id: str) -> bool:
        """Delete one share; True when a row was removed."""
        with self._open() as conn:
            cur = conn.execute("DELETE FROM shares WHERE id = :id", {"id": share_id})
        return cur.rowcount > 0


def _json_or(text: Any, fallback: Any) -> Any:
    """Parse a JSON column, falling back when it is absent or corrupt."""
    if not isinstance(text, str) or not text:
        return fallback
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return fallback


def _to_columns(share: Any) -> dict[str, Any]:
    """Split a share record into its columns plus the ``doc`` remainder."""
    record = share if isinstance(share, dict) else {}
    rest = {k: v for k, v in record.items() if k not in _COLUMN_KEYS}
    return {
        "id": str(record.get("id") or ""),
        "ts": float(record.get("ts") or 0.0),
        "title": str(record.get("title") or ""),
        "provider": str(record.get("provider") or ""),
        "doc": json.dumps(rest, default=str),
    }


def _to_public(row: Any) -> dict[str, Any]:
    """Rebuild the public share record (same keys, same order, as the JSON one)."""
    data = _json_or(row["doc"], {})
    if not isinstance(data, dict):
        data = {}
    out: dict[str, Any] = {
        "id": row["id"],
        "ts": row["ts"],
        "title": row["title"],
        "report": data.get("report") or "",
        "critique": data.get("critique"),
        "provider": row["provider"],
    }
    if "expires_at" in data and data["expires_at"] is not None:
        out["_expires_at"] = data["expires_at"]
    return out


_share_store: ShareStore | None = None


def share_store() -> ShareStore:
    global _share_store
    if _share_store is None:
        _share_store = ShareStore()
    return _share_store
