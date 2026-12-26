"""Telegram conversations: a chat id is a session, with an explicit live window.

This is deliberately separate from `notify.py` (outbound messages) and `notify_poll.py` (the
transport). A Telegram update has three possible meanings — an approval callback, a slash command,
or a message to the agent — and keeping the routing here means the webhook and long polling cannot
drift apart.

Design decisions, borrowed from the way Hermes runs its gateway:

* **One session per chat**, keyed by `chat_id`. A message continues the live session; `/new` starts
  a fresh one; `/resume <id>` reattaches an older one. The agent session itself is the existing
  `kind="chat"` session, so the Research page, audit ledger and evidence view work unchanged.
* **A session is live for a bounded period** (`telegram_session_ttl_hours`, default 24 h). When it
  expires the next message starts a new session and says so, rather than silently mixing a new
  question into yesterday's context. `/resume` reopens the old one with a fresh window.
* **Every message is logged** in `telegram_messages` (direction, chat, update/message id, session,
  text, status). The inbound primary key is the Telegram update id, so a replayed update is handled
  once even if the offset write or the process dies at the wrong moment.
* **Authorization is the configured chat id.** An unknown chat is logged and ignored, never
  answered: a personal trading bot must not become an open research endpoint.
* **Commands never call the model.** `/new`, `/sessions`, `/status`, `/stop` and `/resume` are
  deterministic and instant, even while a slow local turn is running.
* **A turn runs off the polling thread**, serialized per chat. One long answer must not stop
  approval buttons or another chat from being handled, and two messages in the same chat must not
  race over one conversation.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .notify import telegram_send, telegram_typing

log = logging.getLogger("axiom.telegram")

MAX_CHUNK = 3500
MAX_LOG_CHARS = 20_000
HELP = """\
Axiom is connected. This is the same research agent as /chat, with the same tools and audit trail.

Commands:
/new or /reset  — start a fresh session
/sessions        — list this chat's sessions
/resume <id>     — continue an older session
/status          — the current session and its live window
/stop or /end    — end the current session
/id              — show this chat's Telegram ids
/help            — this message

Or just type a question. A session stays live until its window expires; /status shows the time.
"""

_EXECUTOR: ThreadPoolExecutor | None = None
_EXECUTOR_LOCK = threading.Lock()
_CHAT_LOCKS: dict[str, threading.Lock] = {}
_CHAT_LOCKS_LOCK = threading.Lock()


# --------------------------------------------------------------------- storage --


def _conn():
    from .core import db

    return db.connect_ready()


def _now() -> float:
    return time.time()


def _ttl_seconds() -> float:
    try:
        from .agent.config import AgentConfig

        return float(AgentConfig().telegram_session_ttl_hours()) * 3600.0
    except Exception:  # noqa: BLE001 — a bad setting must not stop the bot
        return 24 * 3600.0


def _log_message(
    *,
    chat_id: str,
    direction: str,
    text: str,
    update_id: int | None = None,
    message_id: int | None = None,
    session_id: str = "",
    status: str = "received",
    error: str = "",
    key: str = "",
) -> bool:
    """Insert one transport message. Returns False when this update was already seen."""
    if not chat_id:
        return False
    msg_id = key or (
        f"in:{update_id}"
        if direction == "in" and update_id
        else f"{direction}:{chat_id}:{message_id or uuid.uuid4().hex}"
    )
    try:
        with _conn() as conn:
            cur = conn.execute(
                "INSERT INTO telegram_messages "
                "(id, chat_id, update_id, message_id, direction, session_id, text, status, error, created_at) "
                "VALUES (:id, :chat, :upd, :mid, :dir, :sid, :text, :status, :error, :at) "
                "ON CONFLICT(id) DO NOTHING",
                {
                    "id": msg_id,
                    "chat": str(chat_id),
                    "upd": int(update_id) if update_id else None,
                    "mid": int(message_id) if message_id else None,
                    "dir": str(direction),
                    "sid": str(session_id or ""),
                    "text": str(text or "")[:MAX_LOG_CHARS],
                    "status": str(status or ""),
                    "error": str(error or "")[:500],
                    "at": _now(),
                },
            )
            return cur.rowcount > 0
    except Exception:  # noqa: BLE001 — the transport must survive a logging failure
        log.exception("telegram: could not log a %s message for %s", direction, chat_id)
        return True


def recent_messages(*, chat_id: str = "", limit: int = 100) -> list[dict]:
    """The transport ledger, newest first. Used by the admin endpoint and tests."""
    try:
        with _conn() as conn:
            if chat_id:
                rows = conn.execute(
                    "SELECT * FROM telegram_messages WHERE chat_id = :c "
                    "ORDER BY created_at DESC LIMIT :n",
                    {"c": str(chat_id), "n": max(1, min(int(limit), 500))},
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM telegram_messages ORDER BY created_at DESC LIMIT :n",
                    {"n": max(1, min(int(limit), 500))},
                ).fetchall()
        return [dict(r) for r in rows]
    except Exception:  # noqa: BLE001
        return []


def log_outbound(
    chat_id: str,
    text: str,
    *,
    message_id: int | None = None,
    session_id: str = "",
    status: str = "sent",
    error: str = "",
) -> None:
    """Record a non-conversation Telegram message (a test or desk digest) in the transport ledger."""
    _log_message(
        chat_id=str(chat_id),
        direction="out",
        text=str(text or ""),
        message_id=message_id,
        session_id=session_id,
        status=status,
        error=error,
    )


BOT_COMMANDS = [
    {"command": "new", "description": "Start a fresh session"},
    {"command": "sessions", "description": "List this chat's sessions"},
    {"command": "resume", "description": "Continue an older session (/resume <id>)"},
    {"command": "status", "description": "Current session and live window"},
    {"command": "stop", "description": "End the current session"},
    {"command": "help", "description": "How to use the bot"},
    {"command": "id", "description": "Show the chat and user ids"},
]


def register_commands() -> dict:
    """Publish the command menu in Telegram (best effort; a restart may re-send it)."""
    try:
        from .agent.config import AgentConfig
        from .data import http_client

        token = str(AgentConfig().data.get("telegram_bot_token") or "")
        if not token:
            return {"ok": False, "error": "telegram bot token is not set"}
        response = http_client.post(
            f"https://api.telegram.org/bot{token}/setMyCommands",
            json={"commands": BOT_COMMANDS},
            timeout=10,
        )
        return {"ok": response.status_code < 300, "status": response.status_code}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _session_row(session_id: str) -> dict | None:
    try:
        with _conn() as conn:
            row = conn.execute(
                "SELECT * FROM telegram_sessions WHERE session_id = :s", {"s": str(session_id)}
            ).fetchone()
        return dict(row) if row else None
    except Exception:  # noqa: BLE001
        return None


def _latest_session(chat_id: str, *, status: str = "live") -> dict | None:
    try:
        with _conn() as conn:
            row = conn.execute(
                "SELECT * FROM telegram_sessions WHERE chat_id = :c AND status = :s "
                "ORDER BY started_at DESC LIMIT 1",
                {"c": str(chat_id), "s": str(status)},
            ).fetchone()
        return dict(row) if row else None
    except Exception:  # noqa: BLE001
        return None


def list_sessions(chat_id: str, limit: int = 10) -> list[dict]:
    try:
        with _conn() as conn:
            rows = conn.execute(
                "SELECT * FROM telegram_sessions WHERE chat_id = :c "
                "ORDER BY last_active_at DESC LIMIT :n",
                {"c": str(chat_id), "n": max(1, min(int(limit), 50))},
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception:  # noqa: BLE001
        return []


def _set_status(session_id: str, status: str, *, expires_at: float | None = None) -> None:
    try:
        with _conn() as conn:
            if expires_at is None:
                conn.execute(
                    "UPDATE telegram_sessions SET status = :s WHERE session_id = :id",
                    {"s": status, "id": str(session_id)},
                )
            else:
                conn.execute(
                    "UPDATE telegram_sessions SET status = :s, expires_at = :e WHERE session_id = :id",
                    {"s": status, "e": float(expires_at), "id": str(session_id)},
                )
    except Exception:  # noqa: BLE001
        log.debug("telegram: could not set %s -> %s", session_id, status, exc_info=True)


def _touch(session_id: str) -> None:
    try:
        with _conn() as conn:
            conn.execute(
                "UPDATE telegram_sessions SET last_active_at = :at WHERE session_id = :id",
                {"at": _now(), "id": str(session_id)},
            )
    except Exception:  # noqa: BLE001
        pass


def _update_title(session_id: str, seed_text: str = "") -> None:
    """Keep the mapping title useful, and replace the opening placeholder with the first question."""
    placeholders = {"", "Conversation", "Telegram conversation", "New Telegram conversation"}
    title = ""
    try:
        from .agent.store import session_store

        store = session_store()
        doc = store.get(session_id) or {}
        brief = dict(doc.get("brief") or {})
        title = str(brief.get("title") or "")
        if seed_text and title in placeholders:
            title = _derive_title(seed_text)
            brief["title"] = title
            store.update(session_id, title=title, brief=brief)
    except Exception:  # noqa: BLE001
        pass
    if not title:
        return
    try:
        with _conn() as conn:
            conn.execute(
                "UPDATE telegram_sessions SET title = :t WHERE session_id = :id",
                {"t": title[:200], "id": str(session_id)},
            )
    except Exception:  # noqa: BLE001
        pass


def _link_message(key: str, session_id: str) -> None:
    """Attach the inbound transport row to the session once the session is known."""
    if not key or not session_id:
        return
    try:
        with _conn() as conn:
            conn.execute(
                "UPDATE telegram_messages SET session_id = :s WHERE id = :id",
                {"s": str(session_id), "id": str(key)},
            )
    except Exception:  # noqa: BLE001
        pass


def _derive_title(text: str) -> str:
    clean = " ".join(str(text or "").split())
    if not clean:
        return "Telegram conversation"
    return clean[:80] if len(clean) <= 80 else clean[:77].rstrip() + "..."


def _create_session(chat_id: str, owner: str, first_message: str) -> dict | None:
    from .agent.chat import open_chat_session

    title = _derive_title(first_message)
    session_id = open_chat_session(title=title, first_message=first_message, actor=owner)
    if not session_id:
        return None
    now = _now()
    expires = now + _ttl_seconds()
    try:
        with _conn() as conn:
            conn.execute(
                "INSERT INTO telegram_sessions "
                "(session_id, chat_id, owner_user, title, started_at, last_active_at, expires_at, status) "
                "VALUES (:sid, :chat, :owner, :title, :start, :active, :expires, 'live') "
                "ON CONFLICT(session_id) DO UPDATE SET chat_id = :chat, status = 'live', expires_at = :expires",
                {
                    "sid": session_id,
                    "chat": str(chat_id),
                    "owner": str(owner or ""),
                    "title": title,
                    "start": now,
                    "active": now,
                    "expires": expires,
                },
            )
    except Exception:  # noqa: BLE001 — the turn can still run; continuity is the casualty
        log.exception("telegram: could not persist session %s for chat %s", session_id, chat_id)
    return _session_row(session_id) or {
        "session_id": session_id,
        "chat_id": str(chat_id),
        "title": title,
        "expires_at": expires,
        "status": "live",
    }


def _close_live(chat_id: str, status: str = "closed") -> dict | None:
    row = _latest_session(chat_id)
    if row:
        _set_status(row["session_id"], status, expires_at=0)
    return row


def _ensure_session(chat_id: str, owner: str, text: str) -> tuple[dict | None, str]:
    """Return the live session for this chat, creating one when needed.

    The second element is a one-line notice to send before the reply when a previous session just
    expired. It is empty for the normal continuation and for the very first message.
    """
    row = _latest_session(chat_id)
    if row:
        if float(row.get("expires_at") or 0) > _now():
            _touch(row["session_id"])
            return row, ""
        _set_status(row["session_id"], "expired", expires_at=float(row.get("expires_at") or 0))
        fresh = _create_session(chat_id, owner, text)
        if not fresh:
            return None, ""
        return fresh, (
            "The previous session expired ({}). Started a new one; /resume {} to continue the old "
            "conversation.".format(row["session_id"][:12], row["session_id"][:12])
        )
    fresh = _create_session(chat_id, owner, text)
    return fresh, ""


# ------------------------------------------------------------------- transport --


def _split(text: str, limit: int = MAX_CHUNK) -> list[str]:
    body = str(text or "").strip() or "(no reply)"
    chunks: list[str] = []
    while len(body) > limit:
        cut = body.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = body.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(body[:cut].rstrip())
        body = body[cut:].lstrip()
    if body:
        chunks.append(body)
    return chunks or ["(no reply)"]


def _send(
    chat_id: str,
    text: str,
    *,
    reply_to: int | None = None,
    session_id: str = "",
) -> dict:
    """Send a reply, split to Telegram's limit, and log every part."""
    chunks = _split(text)
    sent: list[int] = []
    for index, chunk in enumerate(chunks):
        result = telegram_send(
            chunk,
            chat_id=chat_id,
            reply_to_message_id=reply_to if index == 0 else None,
        )
        _log_message(
            chat_id=chat_id,
            direction="out",
            text=chunk,
            message_id=result.get("message_id"),
            session_id=session_id,
            status="sent" if result.get("ok") else "failed",
            error="" if result.get("ok") else str(result.get("error") or ""),
        )
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error") or "send failed", "sent": len(sent)}
        sent.append(int(result.get("message_id") or 0))
    return {"ok": True, "parts": len(sent), "message_ids": sent}


class _Typing:
    """Best-effort typing indicator for the minutes a local model can take."""

    def __init__(self, chat_id: str):
        self.chat_id = chat_id
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self):
        if self.chat_id:
            try:
                telegram_typing(self.chat_id)
            except Exception:  # noqa: BLE001
                pass
            self._thread = threading.Thread(
                target=self._run, name="axiom-tg-typing", daemon=True
            )
            self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.wait(4.0):
            try:
                telegram_typing(self.chat_id)
            except Exception:  # noqa: BLE001
                return

    def __exit__(self, *exc: Any) -> None:
        self._stop.set()


def _turn(session_id: str, text: str):
    """The one model path. A thin seam so the transport is testable without an LLM."""
    from .agent.chat import chat_turn

    return chat_turn(session_id, text)


def _session_line(row: dict) -> str:
    expires = float(row.get("expires_at") or 0)
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(expires)) if expires else "—"
    return "Session {} — {} — live until {}.".format(
        str(row.get("session_id") or "")[:12], str(row.get("title") or "conversation")[:80], when
    )


def _command(text: str) -> tuple[str, str]:
    head, _, rest = str(text or "").strip().partition(" ")
    return head.split("@")[0].lower(), rest.strip()


def _reply_context(message: dict, user_text: str) -> str:
    """The message the user replied to, as a compact block for the model.

    Telegram delivers a swipe-reply as `reply_to_message` (and a partial quote as `message.quote`);
    neither is part of `message.text`. Without this the model sees "create a stop order" and has
    to guess which alert or answer it belongs to. The block is prose, not JSON, so it survives every
    provider's message shape and is visible in the chat transcript.
    """
    if not isinstance(message, dict):
        return ""
    reply = message.get("reply_to_message")
    quote = message.get("quote")
    quoted = ""
    sender = ""
    if isinstance(reply, dict):
        quoted = str(reply.get("text") or reply.get("caption") or "").strip()
        who = reply.get("from") if isinstance(reply.get("from"), dict) else {}
        sender = str(who.get("first_name") or who.get("username") or "").strip()
    if isinstance(quote, dict):
        partial = str(quote.get("text") or "").strip()
        if partial and partial not in quoted:
            quoted = partial
    if not quoted:
        return ""
    # If the client already pasted the quote into the text, do not repeat it.
    if quoted in user_text:
        return ""
    if len(quoted) > 4_000:
        quoted = quoted[:4_000] + "\n…[quoted message truncated]"
    label = f"{sender}'s message" if sender else "an earlier message"
    return f"[The user is replying to {label}]\n{quoted}\n[/replying]\n\n"


def _handle_command(
    command: str,
    argument: str,
    *,
    chat_id: str,
    from_id: str,
    owner: str,
    reply_to: int,
    session_id: str = "",
) -> str:
    if command in ("/start", "/help"):
        row, _notice = _ensure_session(chat_id, owner, "Telegram conversation")
        help_text = HELP
        if row:
            help_text += "\n" + _session_line(row)
        _send(chat_id, help_text, reply_to=reply_to, session_id=(row or {}).get("session_id", ""))
        return "help"

    if command in ("/new", "/reset"):
        old = _close_live(chat_id, "closed")
        row = _create_session(chat_id, owner, "New Telegram conversation")
        if not row:
            _send(chat_id, "I could not start a session; the session store is unavailable.", reply_to=reply_to)
            return "error"
        note = _session_line(row)
        if old:
            note += " Previous session {} is closed; /resume {} to continue it.".format(
                old["session_id"][:12], old["session_id"][:12]
            )
        _send(chat_id, note, reply_to=reply_to, session_id=row["session_id"])
        return "new"

    if command == "/sessions":
        rows = list_sessions(chat_id)
        if not rows:
            _send(chat_id, "No sessions yet. Send a message or /new.", reply_to=reply_to)
            return "sessions"
        now = _now()
        lines = ["Your sessions (newest first):"]
        for row in rows:
            expires = float(row.get("expires_at") or 0)
            if row.get("status") == "live" and expires <= now:
                state = "expired"
            else:
                state = str(row.get("status") or "?")
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(row.get("last_active_at") or 0)))
            lines.append(
                "- {} · {} · last active {} · {}".format(
                    str(row.get("session_id") or "")[:12],
                    state,
                    when,
                    str(row.get("title") or "conversation")[:60],
                )
            )
        lines.append("Use /resume <id> to continue one.")
        _send(chat_id, "\n".join(lines), reply_to=reply_to)
        return "sessions"

    if command == "/resume":
        if not argument:
            _send(chat_id, "Use /resume <id>. /sessions lists the ids.", reply_to=reply_to)
            return "resume"
        prefix = argument.split()[0]
        matches = [r for r in list_sessions(chat_id, limit=50) if str(r.get("session_id") or "").startswith(prefix)]
        if not matches:
            _send(chat_id, f"No session starts with {prefix!r}. /sessions lists this chat's sessions.", reply_to=reply_to)
            return "resume"
        if len(matches) > 1:
            ids = ", ".join(str(r["session_id"])[:12] for r in matches[:8])
            _send(chat_id, f"That prefix is ambiguous: {ids}. Use more characters.", reply_to=reply_to)
            return "resume"
        row = matches[0]
        _close_live(chat_id, "closed")
        _set_status(row["session_id"], "live", expires_at=_now() + _ttl_seconds())
        _touch(row["session_id"])
        row = _session_row(row["session_id"]) or row
        _send(chat_id, "Resumed. " + _session_line(row), reply_to=reply_to, session_id=row["session_id"])
        return "resume"

    if command == "/status":
        row = _latest_session(chat_id) or (
            list_sessions(chat_id, limit=1)[0] if list_sessions(chat_id, limit=1) else None
        )
        if not row:
            _send(chat_id, "No session yet. Send a message or /new.", reply_to=reply_to)
            return "status"
        now = _now()
        state = row.get("status") or "?"
        if state == "live" and float(row.get("expires_at") or 0) <= now:
            state = "expired"
        count = 0
        try:
            with _conn() as conn:
                count = int(
                    conn.execute(
                        "SELECT COUNT(*) AS n FROM telegram_messages WHERE session_id = :s",
                        {"s": row["session_id"]},
                    ).fetchone()["n"]
                )
        except Exception:  # noqa: BLE001
            pass
        _send(
            chat_id,
            "{}\nStatus: {}\nTransport messages: {}".format(
                _session_line(row) if state == "live" else "Session {} — {}".format(
                    str(row["session_id"])[:12], row.get("title") or "conversation"
                ),
                state,
                count,
            ),
            reply_to=reply_to,
            session_id=row["session_id"],
        )
        return "status"

    if command in ("/stop", "/end"):
        row = _close_live(chat_id, "stopped")
        if row:
            _send(chat_id, "Session {} stopped. The next message starts a new one; /resume {} to continue this one.".format(
                row["session_id"][:12], row["session_id"][:12]
            ), reply_to=reply_to, session_id=row["session_id"])
        else:
            _send(chat_id, "There is no live session.", reply_to=reply_to)
        return "stop"

    if command == "/id":
        _send(chat_id, f"chat_id: {chat_id}\nfrom_id: {from_id}", reply_to=reply_to, session_id=session_id)
        return "id"

    _send(chat_id, f"Unknown command {command}.\n\n" + HELP, reply_to=reply_to)
    return "unknown"


# ------------------------------------------------------------------- routing --


def _authorized(chat_id: str, from_id: str) -> bool:
    try:
        from .agent.config import AgentConfig

        data = AgentConfig().data
        configured = str(data.get("telegram_chat_id") or "").strip()
        if not configured or str(chat_id) != configured:
            return False
        allowed = str(data.get("telegram_allowed_user_ids") or "").strip()
        if not allowed:
            return True
        ids = {part for part in re.split(r"[\s,]+", allowed) if part}
        return str(from_id) in ids
    except Exception:  # noqa: BLE001 — an unreadable config is not an authorization
        return False


def handle_update(update: dict, *, owner: str = "") -> dict:
    """Handle one Telegram update synchronously. Safe to call twice with the same update."""
    if not isinstance(update, dict):
        return {"status": "ignored", "reason": "not an object"}
    message = update.get("message") or {}
    if not isinstance(message, dict) or not message:
        return {"status": "ignored", "reason": "not a message"}

    chat_id = str(((message.get("chat") or {}).get("id")) or "")
    from_id = str(((message.get("from") or {}).get("id")) or "")
    message_id = int(message.get("message_id") or 0) or None
    update_id = int(update.get("update_id") or 0) or None
    text = str(message.get("text") or "")
    if not chat_id:
        return {"status": "ignored", "reason": "no chat id"}

    authorized = _authorized(chat_id, from_id)
    log_key = f"in:{update_id}" if update_id else f"in:{chat_id}:{message_id or uuid.uuid4().hex}"
    inserted = _log_message(
        chat_id=chat_id,
        direction="in",
        text=text if authorized else "",
        update_id=update_id,
        message_id=message_id,
        status="received" if authorized else "ignored",
        error="" if authorized else "unauthorized chat or sender",
        key=log_key,
    )
    if not inserted:
        return {"status": "duplicate", "chat_id": chat_id, "update_id": update_id}
    if not authorized:
        return {"status": "ignored", "reason": "unauthorized"}

    if not text.strip():
        _send(chat_id, "I can only read text messages right now.", reply_to=message_id)
        return {"status": "handled", "kind": "unsupported"}

    if text.lstrip().startswith("/"):
        command, argument = _command(text)
        current = _latest_session(chat_id)
        kind = _handle_command(
            command,
            argument,
            chat_id=chat_id,
            from_id=from_id,
            owner=owner,
            reply_to=message_id or 0,
            session_id=(current or {}).get("session_id", ""),
        )
        live = _latest_session(chat_id)
        if live:
            _link_message(log_key, live["session_id"])
        return {"status": "handled", "kind": kind, "chat_id": chat_id}

    row, notice = _ensure_session(chat_id, owner, text)
    if not row:
        _send(
            chat_id,
            "I could not open a session. Check the agent/session store, then try again.",
            reply_to=message_id,
        )
        return {"status": "error", "reason": "no session"}

    _link_message(log_key, row["session_id"])
    if notice:
        _send(chat_id, notice, reply_to=message_id, session_id=row["session_id"])
    # A Telegram reply/quote lives outside `text`; hand the model the context it is answering.
    turn_text = _reply_context(message, text) + text
    with _Typing(chat_id):
        try:
            turn = _turn(row["session_id"], turn_text)
        except Exception as exc:  # noqa: BLE001 — the bot answers with the failure
            log.exception("telegram: turn crashed for %s", row["session_id"])
            _send(
                chat_id,
                "I hit an error while working on that: {}: {}".format(type(exc).__name__, exc),
                reply_to=message_id,
                session_id=row["session_id"],
            )
            return {"status": "error", "reason": str(exc)}

    reply = str(getattr(turn, "reply", "") or "")
    error = str(getattr(turn, "error", "") or "")
    if not reply:
        reply = "I could not answer that. {}".format(error or "The model returned an empty reply.")
    _send(chat_id, reply, reply_to=message_id, session_id=row["session_id"])
    _touch(row["session_id"])
    _update_title(row["session_id"], text)
    return {
        "status": "handled",
        "kind": "turn",
        "chat_id": chat_id,
        "session_id": row["session_id"],
        "ok": bool(getattr(turn, "ok", False)),
    }


def _lock_for(chat_id: str) -> threading.Lock:
    with _CHAT_LOCKS_LOCK:
        lock = _CHAT_LOCKS.get(chat_id)
        if lock is None:
            lock = threading.Lock()
            _CHAT_LOCKS[chat_id] = lock
        return lock


def _executor() -> ThreadPoolExecutor:
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix="axiom-telegram")
        return _EXECUTOR


def enqueue_update(update: dict, *, owner: str = "") -> bool:
    """Run one update off the polling thread, serialized per chat."""
    chat_id = str((((update or {}).get("message") or {}).get("chat") or {}).get("id") or "")
    lock = _lock_for(chat_id or "unknown")

    def run() -> None:
        with lock:
            try:
                handle_update(update, owner=owner)
            except Exception as exc:  # noqa: BLE001
                log.exception("telegram: update handler crashed")
                if chat_id:
                    try:
                        _send(chat_id, f"I hit an internal error: {type(exc).__name__}: {exc}")
                    except Exception:  # noqa: BLE001
                        pass

    try:
        _executor().submit(run)
        return True
    except RuntimeError:  # executor already shut down
        log.warning("telegram: update dropped because the worker pool is closed")
        return False


def stop_workers() -> None:
    """Shut the worker pool down on application shutdown. In-flight turns are daemon work."""
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        executor, _EXECUTOR = _EXECUTOR, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)
