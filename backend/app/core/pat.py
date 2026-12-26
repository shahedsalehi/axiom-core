"""Scoped Personal Access Tokens (PATs) for CLI and remote MCP clients (v1.0)."""

from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from pathlib import Path
from typing import Any

from . import db

PAT_PREFIX = "ax_pat_"


def _hash_pat(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def create_pat(
    user_id: str,
    username: str,
    role: str,
    name: str,
    *,
    scopes: str = "read",
    ttl_days: int = 90,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Create a new scoped PAT; returns the plaintext ``token`` once."""
    pat_id = f"pat_{uuid.uuid4().hex[:12]}"
    raw_token = f"{PAT_PREFIX}{secrets.token_urlsafe(32)}"
    now = time.time()
    expires_at = now + max(1, int(ttl_days)) * 86400.0
    clean_scopes = ",".join(s.strip().lower() for s in str(scopes or "read").split(",") if s.strip()) or "read"
    with db.connect_ready(db_path) as conn:
        conn.execute(
            "INSERT INTO personal_access_tokens "
            "(id, user_id, username, role, name, token_hash, scopes, expires_at, created_at) "
            "VALUES (:id, :uid, :uname, :role, :name, :th, :sc, :exp, :now)",
            {
                "id": pat_id,
                "uid": str(user_id),
                "uname": str(username),
                "role": str(role or "member"),
                "name": str(name or "cli")[:80],
                "th": _hash_pat(raw_token),
                "sc": clean_scopes,
                "exp": expires_at,
                "now": now,
            },
        )
    return {
        "id": pat_id,
        "name": str(name or "cli")[:80],
        "username": str(username),
        "role": str(role or "member"),
        "scopes": clean_scopes,
        "expires_at": expires_at,
        "created_at": now,
        "token": raw_token,
    }


def validate_pat(raw_token: str, *, db_path: str | Path | None = None) -> dict[str, Any] | None:
    """Validate a raw ``ax_pat_...`` token; returns user dict or None if revoked/expired."""
    tok = str(raw_token or "").strip()
    if not tok.startswith(PAT_PREFIX):
        return None
    now = time.time()
    with db.connect_ready(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM personal_access_tokens WHERE token_hash = :th LIMIT 1",
            {"th": _hash_pat(tok)},
        ).fetchone()
        if row is None:
            return None
        if float(row["revoked_at"] or 0.0) > 0 or float(row["expires_at"] or 0.0) <= now:
            return None
        conn.execute(
            "UPDATE personal_access_tokens SET last_used_at = :now WHERE id = :id",
            {"now": now, "id": row["id"]},
        )
    return {
        "id": row["user_id"],
        "username": row["username"],
        "role": row["role"],
        "pat_id": row["id"],
        "pat_scopes": row["scopes"],
        "must_change_password": 0,
    }


def list_pats(user_id: str, *, db_path: str | Path | None = None) -> list[dict[str, Any]]:
    with db.connect_ready(db_path) as conn:
        rows = conn.execute(
            "SELECT id, user_id, username, role, name, scopes, expires_at, last_used_at, created_at, revoked_at "
            "FROM personal_access_tokens WHERE user_id = :uid ORDER BY created_at DESC",
            {"uid": str(user_id)},
        ).fetchall()
    return [{k: r[k] for k in r.keys()} for r in rows]


def revoke_pat(pat_id: str, user_id: str, *, db_path: str | Path | None = None) -> bool:
    with db.connect_ready(db_path) as conn:
        cur = conn.execute(
            "UPDATE personal_access_tokens SET revoked_at = :now WHERE id = :id AND user_id = :uid AND revoked_at = 0",
            {"now": time.time(), "id": str(pat_id), "uid": str(user_id)},
        )
    return cur.rowcount > 0
