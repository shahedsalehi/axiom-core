"""Order intents: what a tap creates (review #2, Q0-1/Q1-4).

An approval is not an order. It is an **intent**: the idea (or verdict), the size computed at the
moment you read it, who approved it and why. The intent is what the button carries — a 10-character
id — because Telegram caps `callback_data` at 64 bytes and an idea does not fit.

The lifecycle is what makes the daily loop honest:

    pending ──claim──▶ processing ──▶ sent | refused | stale
       │
       └──(market closed)──▶ queued ──order window──▶ sent | stale | refused

``claim()`` is a single atomic UPDATE, so a double tap gets one winner. An intent past
``expires_at`` is ``expired`` and cannot be sent.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

log = logging.getLogger("axiom.execution.intents")

TERMINAL = ("sent", "refused", "stale", "expired", "cancelled")
OPEN_STATES = ("pending", "queued", "processing")

#: Telegram's callback_data limit. The token must stay under it with the "ax:" prefix.
CALLBACK_LIMIT = 64


def _conn():
    from ..core import db

    return db.connect_ready()


def _row(row) -> dict | None:
    if row is None:
        return None
    out = {key: row[key] for key in row.keys()}
    for key in ("payload", "sized", "result", "doc"):
        try:
            out[key] = json.loads(out.get(key) or "{}")
        except Exception:  # noqa: BLE001
            out[key] = {}
    return out


def new_id() -> str:
    return uuid.uuid4().hex[:10]


def create(
    action: str,
    payload: dict,
    *,
    owner: str = "",
    mode: str = "paper",
    sized: dict | None = None,
    ttl: int = 7200,
    actor: str = "",
    reason: str = "",
    status: str = "pending",
) -> dict:
    """Record an intent and return it (with its id)."""
    iid = new_id()
    now = time.time()
    with _conn() as conn:
        conn.execute(
            "INSERT INTO order_intents (id, owner_user, created_at, expires_at, action, mode, "
            "payload, sized, status, actor, reason, result, doc) VALUES "
            "(:id, :owner, :at, :exp, :action, :mode, :payload, :sized, :status, :actor, :reason, '{}', '{}')",
            {
                "id": iid,
                "owner": owner or "",
                "at": now,
                "exp": now + max(60, int(ttl or 7200)),
                "action": str(action),
                "mode": str(mode or "paper"),
                "payload": json.dumps(payload or {}, sort_keys=True, default=str),
                "sized": json.dumps(sized or {}, sort_keys=True, default=str),
                "status": status,
                "actor": actor or "",
                "reason": str(reason or "")[:500],
            },
        )
    return get(iid) or {}


def get(intent_id: str) -> dict | None:
    with _conn() as conn:
        row = conn.execute("SELECT * FROM order_intents WHERE id = :id", {"id": intent_id}).fetchone()
    return _row(row)


def list(status: str | None = None, *, owner: str = "", limit: int = 100) -> list[dict]:
    clauses: list[str] = []
    params: dict[str, Any] = {"limit": int(limit)}
    if status:
        clauses.append("status = :status")
        params["status"] = status
    if owner:
        clauses.append("owner_user = :owner")
        params["owner"] = owner
    sql = "SELECT * FROM order_intents"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC LIMIT :limit"
    with _conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_row(r) for r in rows]


def claim(intent_id: str) -> bool:
    """Atomically take ownership of an intent. True for exactly one caller.

    ``pending`` and ``queued`` are claimable; ``processing`` is not, so a double tap loses and the
    OMS sees one order. The expiry is enforced here as well as in the reader: a token whose intent
    expired cannot be claimed.
    """
    now = time.time()
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE order_intents SET status = 'processing', claimed_at = :at, "
            "nonce_burned_at = :at WHERE id = :id AND status IN ('pending', 'queued') "
            "AND expires_at > :at",
            {"id": intent_id, "at": now},
        )
        return cur.rowcount == 1


def finish(intent_id: str, status: str, result: dict | None = None) -> dict | None:
    with _conn() as conn:
        conn.execute(
            "UPDATE order_intents SET status = :status, result = :result, "
            "sent_at = CASE WHEN :status = 'sent' THEN :at ELSE sent_at END WHERE id = :id",
            {
                "id": intent_id,
                "status": str(status),
                "result": json.dumps(result or {}, sort_keys=True, default=str),
                "at": time.time(),
            },
        )
    return get(intent_id)


def queue(intent_id: str, note: str = "") -> dict | None:
    """Park a claimed intent for the order window (market closed)."""
    with _conn() as conn:
        conn.execute(
            "UPDATE order_intents SET status = 'queued', claimed_at = NULL, "
            "reason = CASE WHEN :note = '' THEN reason ELSE :note END WHERE id = :id",
            {"id": intent_id, "note": str(note or "")[:500]},
        )
    return get(intent_id)


def expire(now: float | None = None) -> list[str]:
    """Mark pending/queued intents past their expiry as ``expired``. Returns their ids."""
    moment = float(now if now is not None else time.time())
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id FROM order_intents WHERE status IN ('pending', 'queued') AND expires_at <= :now",
            {"now": moment},
        ).fetchall()
        ids = [r["id"] for r in rows]
        for iid in ids:
            conn.execute(
                "UPDATE order_intents SET status = 'expired' WHERE id = :id AND status IN ('pending','queued')",
                {"id": iid},
            )
    return ids


def queued(owner: str = "") -> list[dict]:
    """Intents waiting for the order window (oldest first, so a swap keeps its order)."""
    clause = "status = 'queued'"
    params: dict[str, Any] = {}
    if owner:
        clause += " AND owner_user = :owner"
        params["owner"] = owner
    with _conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM order_intents WHERE {clause} AND expires_at > :now ORDER BY created_at",
            {"now": time.time(), **params},
        ).fetchall()
    return [_row(r) for r in rows]


def count_today(owner: str = "") -> int:
    """Intents created today (the pace signal's denominator, not the trades themselves).

    Local midnight, matching `execution.state.note_order`. The UTC boundary meant a 20:00
    Toronto order counted against tomorrow's limit.
    """
    t = time.localtime()
    start = int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))
    clause = "created_at >= :start"
    params: dict[str, Any] = {"start": start}
    if owner:
        clause += " AND owner_user = :owner"
        params["owner"] = owner
    with _conn() as conn:
        row = conn.execute(f"SELECT COUNT(*) AS n FROM order_intents WHERE {clause}", params).fetchone()
    return int(row["n"] or 0)


def reap_stuck(*, max_age_s: float = 900.0, now: float | None = None) -> list[str]:
    """Reclaim intents stranded in ``processing`` after a crash or timeout."""
    moment = float(now if now is not None else time.time())
    cutoff = moment - max(0.0, float(max_age_s))
    reason_doc = json.dumps({"reason": "reaped after process restart or timeout"})
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id FROM order_intents WHERE status = 'processing' "
            "AND (claimed_at IS NULL OR claimed_at <= :cutoff)",
            {"cutoff": cutoff},
        ).fetchall()
        ids = [r["id"] for r in rows]
        for iid in ids:
            conn.execute(
                "UPDATE order_intents SET status = 'refused', result = :result "
                "WHERE id = :id AND status = 'processing'",
                {"id": iid, "result": reason_doc},
            )
    return ids
