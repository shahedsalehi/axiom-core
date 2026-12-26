"""Signed approval tokens (review #2, Q0-1).

The first version signed the **whole idea** into the token, which Telegram rejects: `callback_data`
is capped at 64 bytes and an idea is far larger. It also burned the nonce *after* calling the OMS,
so a double tap could place two orders.

Now the token is short — a 10-character intent id plus a 16-character signature — and the payload
lives server-side in ``order_intents``. Redemption claims the intent atomically **before** doing
anything, so exactly one caller proceeds. The action, mode and computed size are all read from the
stored intent, not from the token, so a token cannot be edited into approving a different size.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time

from . import intents

log = logging.getLogger("axiom.execution.approve")

DEFAULT_TTL = 7200
PREFIX = "ax:"


def _conn():
    from ..core import db

    return db.connect_ready()


def _secret_for_read(owner: str = "") -> bytes | None:
    """The stored signing secret, or None. **Never writes.**

    `verify()` is reached by a GET preview (and by the Telegram transports), so it
    must not create state: lazily minting the secret there meant an unauthenticated
    page load wrote to `execution_state`. A missing secret also proves no token was
    ever minted for this owner, so refusing verification is the correct answer.
    """
    with _conn() as conn:
        row = conn.execute(
            "SELECT doc FROM execution_state WHERE owner_user = :owner", {"owner": owner or ""}
        ).fetchone()
    if not row or not row["doc"]:
        return None
    try:
        doc = json.loads(row["doc"]) or {}
    except Exception:  # noqa: BLE001 — an unparseable doc has no secret we can trust
        return None
    key = doc.get("approve_secret")
    if isinstance(key, str) and key:
        return key.encode("ascii")
    return None


#: Claim the secret path atomically, and ONLY when it is absent. The old
#: read-modify-write of the whole `doc` could clobber a concurrent
#: `notify_poll.set_offset`, which invalidated every outstanding approval link. This
#: mirrors that writer's `json_set` and never touches another key in the document.
_CLAIM_SECRET_SQL = (
    "INSERT INTO execution_state (owner_user, doc) "
    "VALUES (:owner, json_object('approve_secret', :key)) "
    "ON CONFLICT(owner_user) DO UPDATE SET doc = CASE "
    "  WHEN json_extract(doc, '$.approve_secret') IS NULL "
    "  THEN json_set(CASE WHEN doc IS NULL OR doc = '' THEN '{}' ELSE doc END, "
    "                '$.approve_secret', :key) "
    "  ELSE doc END"
)


def _secret(owner: str = "") -> bytes:
    """A per-owner signing secret, generated once and kept in ``execution_state.doc``."""
    existing = _secret_for_read(owner)
    if existing is not None:
        return existing
    candidate = secrets.token_hex(32)
    with _conn() as conn:
        conn.execute(_CLAIM_SECRET_SQL, {"owner": owner or "", "key": candidate})
    # Another process may have won the race; the statement only writes when the path
    # is empty, so re-reading yields whichever secret is actually stored.
    return _secret_for_read(owner) or candidate.encode("ascii")


def _sign_with(secret: bytes, intent_id: str, expires: float) -> str:
    msg = f"{intent_id}.{int(expires)}".encode("ascii")
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:16]


def _sign(owner: str, intent_id: str, expires: float) -> str:
    return _sign_with(_secret(owner), intent_id, expires)


def mint(
    action: str,
    payload: dict,
    *,
    owner: str = "",
    ttl: int = DEFAULT_TTL,
    mode: str = "paper",
    sized: dict | None = None,
    actor: str = "",
    reason: str = "",
) -> str:
    """Create an intent and return a short, signed token for a button.

    ``callback_data`` becomes ``"ax:" + token`` — 30 characters for a 10-character id, safely
    inside Telegram's 64-byte limit whatever the idea contains.
    """
    intent = intents.create(
        action,
        payload or {},
        owner=owner,
        mode=mode,
        sized=sized,
        ttl=ttl,
        actor=actor,
        reason=reason,
    )
    return f"{intent['id']}.{_sign(owner, intent['id'], intent['expires_at'])}"


def verify(token: str) -> dict | None:
    """Decode a token to its intent. None for malformed, tampered, expired or unknown tokens."""
    raw = str(token or "")
    if raw.startswith(PREFIX):
        raw = raw[len(PREFIX) :]
    try:
        intent_id, sig = raw.split(".", 1)
    except ValueError:
        return None
    intent = intents.get(intent_id)
    if intent is None:
        return None
    owner = str(intent.get("owner_user") or "")
    secret = _secret_for_read(owner)
    if secret is None:
        # No secret exists for this owner, so no token can ever have been signed.
        # (And verify() is a read path: it must not create one.)
        return None
    if not hmac.compare_digest(sig, _sign_with(secret, intent_id, float(intent.get("expires_at") or 0))):
        return None
    if float(intent.get("expires_at") or 0) < time.time():
        return None
    return {
        "id": intent_id,
        "a": intent.get("action"),
        "p": intent.get("payload") or {},
        "o": owner,
        "m": intent.get("mode") or "paper",
        "e": int(float(intent.get("expires_at") or 0)),
        "status": intent.get("status"),
        "intent": intent,
    }


def redeem(token: str, *, client, ledger=None, policy=None, dry_run: bool = False, owner: str = "") -> dict:
    """Claim an intent and run it. Exactly one caller wins a race; never raises."""
    from . import oms

    body = verify(token)
    if body is None:
        return {"status": "refused", "reason": "this link is invalid, expired or already used"}
    intent_id = body["id"]
    if not intents.claim(intent_id):
        current = intents.get(intent_id) or {}
        return {
            "status": "refused",
            "reason": f"already handled (status: {current.get('status') or 'unknown'})",
        }

    action = str(body.get("a") or "")
    mode = str(body.get("m") or "paper")
    intent = intents.get(intent_id) or {}
    payload = intent.get("payload") or {}

    if mode == "live":
        from . import state as exec_state

        armed, why = exec_state.armed(str(intent.get("owner_user") or owner or ""))
        if not armed:
            intents.finish(intent_id, "refused", {"reason": why})
            return {"status": "refused", "reason": f"live trading is not armed: {why}", "intent_id": intent_id}

    if dry_run:
        intents.queue(intent_id)
        return {
            "status": "dry_run",
            "action": action,
            "payload": payload,
            "mode": mode,
            "expires": body.get("e"),
            "intent_id": intent_id,
        }

    try:
        result = oms.execute_intent(intent, client=client, ledger=ledger, policy=policy)
    except Exception as exc:  # noqa: BLE001 — a failed intent must answer the button
        log.exception("intent %s failed", intent_id)
        intents.finish(intent_id, "refused", {"reason": f"{type(exc).__name__}: {exc}"})
        return {"status": "refused", "reason": f"{type(exc).__name__}: {exc}", "intent_id": intent_id}

    status = str(result.get("status") or "refused")
    if status == "queued":
        intents.queue(intent_id, str(result.get("reason") or "queued for the order window"))
    elif status in ("placed", "trimmed", "closed", "stop_moved", "recorded"):
        intents.finish(intent_id, "sent", result)
    elif status == "already_submitted":
        intents.finish(intent_id, "sent", result)
    elif status == "dry_run":
        intents.queue(intent_id)
    else:
        intents.finish(intent_id, "refused", result)
    return {**result, "action": action, "mode": mode, "intent_id": intent_id}


def cancel(intent_id: str, actor: str = "", owner: str = "") -> dict:
    """Cancel a pending/queued intent (a mistaken tap, before the window sends it)."""
    intent = intents.get(intent_id)
    if intent is None:
        return {"ok": False, "error": "no such intent"}
    if owner and str(intent.get("owner_user") or "") not in ("", owner):
        return {"ok": False, "error": "intent belongs to another owner"}
    if str(intent.get("status")) not in ("pending", "queued"):
        return {"ok": False, "error": f"cannot cancel an intent that is {intent.get('status')}"}
    intents.finish(intent_id, "cancelled", {"actor": actor})
    return {"ok": True, "intent_id": intent_id}
