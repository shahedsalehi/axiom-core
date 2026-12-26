"""What we actually fetched, kept with its publication date.

News feeds serve the present. Without an archive, a run dated last month can only be told
"withheld" - honest, but useless. This store is the other half: every headline we fetch is
saved with the day it was published, so a historical run can read what was public then.

* One row per document, keyed by a hash of (source, url, title, published_at), so a refetch is
  an upsert rather than a duplicate.
* `published_at` is the feed's own date, never the fetch time. An item with no parseable date
  is not stored: an undated document cannot be used point-in-time.
* Bodies are capped. The archive is a research input, not a web cache.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from ..core import db

log = logging.getLogger("axiom.data.documents")

MAX_TITLE = 400
MAX_SUMMARY = 2000
MAX_BODY = 20000
_lock = threading.Lock()
_ready_targets: set[str] = set()


def _sha(source: str, url: str, title: str, published_at: str) -> str:
    raw = "|".join((source or "", url or "", title or "", published_at or ""))
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:24]


def _published(value: Any) -> str:
    """The feed date as YYYY-MM-DD, or '' when it is not a date we can trust."""
    text = str(value or "").strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        head = text[:10]
        try:
            time.strptime(head, "%Y-%m-%d")
            return head
        except ValueError:
            return ""
    return ""


def _published_ts(value: Any) -> str:
    """Keep exact publication time only when the source provided its time zone."""
    date_part = _published(value)
    if not date_part:
        return ""
    text = str(value or "").strip()
    if len(text) <= 10:
        return date_part
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return date_part
        return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except ValueError:
        return date_part


def publication_cutoff(value: str) -> str:
    """Return a canonical date or zoned time, rejecting ambiguous cutoffs."""
    text = value.strip()
    if len(text) == 10:
        return date.fromisoformat(text).isoformat()
    timestamp = _published_ts(text)
    if "T" not in timestamp:
        raise ValueError("Use YYYY-MM-DD or an ISO publication cutoff with a time zone.")
    return timestamp


def published_by(value: Any, cutoff: str) -> bool:
    timestamp = _published_ts(value)
    if not timestamp:
        return False
    if "T" not in cutoff:
        return _published(value) <= cutoff
    return timestamp <= cutoff if "T" in timestamp else timestamp < _undated_day_boundary(cutoff)


def _undated_day_boundary(cutoff: str) -> str:
    # A source that supplied only the day could be as far west as UTC−12.
    return (datetime.fromisoformat(cutoff) - timedelta(hours=12)).date().isoformat()


def _window(as_of: str | None) -> tuple[str, dict]:
    if as_of is None:
        return "", {}
    cutoff = publication_cutoff(as_of)
    if "T" not in cutoff:
        return "published_at <= :day", {"day": cutoff}
    return ("((LENGTH(published_ts) > 10 AND published_ts <= :instant) "
            "OR (LENGTH(published_ts) <= 10 AND published_at < :day))",
            {"day": _undated_day_boundary(cutoff), "instant": cutoff})


class DocumentStore:
    """The archive. Safe to call from any thread; every method is fail-soft on read."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else None

    @contextmanager
    def _open(self) -> Iterator[Any]:
        target = db.database_target(self.db_path).describe()
        if target not in _ready_targets:
            with _lock:
                if target not in _ready_targets:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                    _ready_targets.add(target)
        with db.connect(self.db_path) as conn:
            yield conn

    def save(self, items: list[dict], symbol: str = "") -> int:
        """Store headlines. Returns how many NEW documents were inserted.

        A refetch of the same story is an upsert, so counting loop iterations
        reported the same "saved" number on every run and made a no-op backfill
        look productive. The before/after count is one query per batch.
        """
        saved = 0
        try:
            with self._open() as conn:
                try:
                    before = int(conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"] or 0)
                except Exception:  # noqa: BLE001 — a count is advisory only
                    before = 0
                for item in items or []:
                    published = _published(item.get("date"))
                    if not published:
                        continue
                    title = str(item.get("title") or "").strip()[:MAX_TITLE]
                    if not title:
                        continue
                    url = str(item.get("link") or item.get("url") or "")[:1000]
                    source = str(item.get("provider") or item.get("source") or "")[:40]
                    summary = str(item.get("summary") or "").strip()[:MAX_SUMMARY]
                    # Tag a row to the symbol only when the item is actually ABOUT it. A
                    # general market wrap fetched while asking for SPY is not an SPY document;
                    # tagging it would make the symbol filter lie.
                    related = {part.strip().upper() for part in str(item.get("related") or "").split(",")}
                    row_symbol = (symbol or "").upper() if (symbol or "").upper() in related else ""
                    body = str(item.get("body") or item.get("text") or "").strip()[:MAX_BODY]
                    pub_ts = _published_ts(item.get("date"))
                    conn.execute(
                        """
                        INSERT INTO documents
                            (sha, source, symbol, published_at, published_ts, fetched_at, url, title, summary, body)
                        VALUES
                            (:sha, :source, :symbol, :published, :published_ts, :fetched, :url, :title, :summary, :body)
                        ON CONFLICT(sha) DO UPDATE SET
                            fetched_at = excluded.fetched_at,
                            symbol = CASE WHEN excluded.symbol <> '' THEN excluded.symbol ELSE documents.symbol END,
                            published_ts = CASE WHEN excluded.published_ts <> '' THEN excluded.published_ts ELSE documents.published_ts END,
                            summary = CASE WHEN excluded.summary <> '' THEN excluded.summary ELSE documents.summary END,
                            body = CASE WHEN excluded.body <> '' THEN excluded.body ELSE documents.body END
                        """,
                        {
                            "sha": _sha(source, url, title, published),
                            "source": source,
                            "symbol": row_symbol[:20],
                            "published": published,
                            "published_ts": pub_ts,
                            "fetched": time.time(),
                            "url": url,
                            "title": title,
                            "summary": summary,
                            "body": body,
                        },
                    )
                    saved += 1
                try:
                    after = int(conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"] or 0)
                    saved = max(0, after - before)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001 - an archive write must not fail a fetch
            log.debug("could not save documents: %s", exc)
        return saved

    def search(
        self,
        *,
        symbol: str = "",
        as_of: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Documents published on or before ``as_of``, newest first.

        An unparseable ``as_of`` returns nothing rather than every document: dropping the
        date filter would hand a back-dated run today's news and label it historical.
        """
        try:
            window, params = _window(as_of or None)
        except ValueError:
            return []
        clauses = [window] if window else []
        params["limit"] = max(1, min(int(limit), 200))
        if symbol:
            clauses.append("(symbol = :symbol OR symbol = '')")
            params["symbol"] = symbol.upper()
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        try:
            with self._open() as conn:
                rows = conn.execute(
                    f"""
                    SELECT sha, source, symbol, published_at, published_ts, fetched_at, url, title, summary, body
                    FROM documents{where}
                    ORDER BY published_at DESC, fetched_at DESC
                    LIMIT :limit
                    """,
                    params,
                ).fetchall()
            return [{**dict(row), "summary": "", "body": ""} if window else dict(row) for row in rows]
        except Exception as exc:  # noqa: BLE001
            log.debug("could not read the document archive: %s", exc)
            return []

    def count(self, as_of: str | None = None) -> int:
        try:
            window, params = _window(as_of or None)
            where = " WHERE " + window if window else ""
            with self._open() as conn:
                row = conn.execute(f"SELECT COUNT(*) AS n FROM documents{where}", params).fetchone()
            return int(row["n"] or 0)
        except Exception:  # noqa: BLE001
            return 0


def document_store() -> DocumentStore:
    return DocumentStore()


__all__ = ["DocumentStore", "document_store"]
