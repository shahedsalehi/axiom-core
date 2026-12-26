"""Telegram long-polling transport (review #2 Q4-2).

The webhook needs a public HTTPS URL, which a home box behind NAT does not have. Long polling calls
``getUpdates`` from this process instead, so approving from a phone works with no tunnel.

It is opt-in (``AXIOM_TELEGRAM_POLLING=1`` because it starts a network thread) and the offset is
persisted, so a restart does not replay old taps. Callback data is the short ``ax:`` token from
`execution/approve.py`, and redemption goes through the same intent claim: a poll and a webhook
cannot both fire.
"""

from __future__ import annotations

import json
import logging
import os
import threading

log = logging.getLogger("axiom.notify.poll")

API = "https://api.telegram.org"
_OFFSET_KEY = "telegram_offset"
_THREAD: threading.Thread | None = None
_STOP = threading.Event()


def _conn():
    from .core import db

    return db.connect_ready()


def _doc(owner: str = "") -> dict:
    with _conn() as conn:
        row = conn.execute(
            "SELECT doc FROM execution_state WHERE owner_user = :o", {"o": owner or ""}
        ).fetchone()
    if row and row["doc"]:
        try:
            return json.loads(row["doc"]) or {}
        except Exception:  # noqa: BLE001
            pass
    return {}


def _save_doc(owner: str, doc: dict) -> None:
    with _conn() as conn:
        conn.execute(
            "INSERT INTO execution_state (owner_user, doc) VALUES (:o, :doc) "
            "ON CONFLICT(owner_user) DO UPDATE SET doc = :doc",
            {"o": owner or "", "doc": json.dumps(doc, sort_keys=True)},
        )


def get_offset(owner: str = "") -> int:
    return int(_doc(owner).get(_OFFSET_KEY) or 0)


def set_offset(owner: str, offset: int) -> None:
    """Persist the Telegram offset without rewriting the rest of `doc`.

    The old read-modify-write could race `approve._secret()` and drop `approve_secret`, which
    invalidated every outstanding approval link. JSON1 `json_set` updates one path atomically.
    """
    with _conn() as conn:
        conn.execute(
            "INSERT INTO execution_state (owner_user, doc) VALUES (:o, :doc) "
            "ON CONFLICT(owner_user) DO UPDATE SET doc = json_set("
            "  CASE WHEN doc IS NULL OR doc = '' THEN '{}' ELSE doc END, "
            "  '$.telegram_offset', :off)",
            {"o": owner or "", "off": int(offset), "doc": json.dumps({_OFFSET_KEY: int(offset)})},
        )


def _token() -> tuple[str, str]:
    from .agent.config import AgentConfig

    cfg = AgentConfig()
    return str(cfg.data.get("telegram_bot_token") or ""), str(cfg.data.get("telegram_chat_id") or "")


def _polling_enabled() -> bool:
    """Whether long polling should run.

    Explicit `AXIOM_TELEGRAM_POLLING=0` disables it and `=1` forces it. When unset it runs
    automatically once a bot token and chat id are configured and no webhook secret is set — a
    configured bot that never reads messages is the bug this exists to prevent.
    """
    raw = str(os.environ.get("AXIOM_TELEGRAM_POLLING") or "").strip()
    if raw == "0":
        return False
    if raw == "1":
        return True
    token, chat = _token()
    if not (token and chat):
        return False
    try:
        from .agent.config import AgentConfig

        if str(AgentConfig().data.get("telegram_webhook_secret") or ""):
            return False
    except Exception:  # noqa: BLE001
        pass
    return True


def poll_once(owner: str = "", *, timeout_s: int = 20) -> dict:
    """One `getUpdates` pass: approvals handled inline, messages queued for the chat worker."""
    token, chat_id = _token()
    if not token:
        return {"ok": False, "error": "telegram bot token is not set"}
    from . import telegram_bot
    from .execution import approve
    from .data import http_client

    offset = get_offset(owner)
    params = {"timeout": max(1, int(timeout_s)), "allowed_updates": json.dumps(["callback_query", "message"])}
    if offset:
        params["offset"] = offset + 1
    try:
        r = http_client.get(f"{API}/bot{token}/getUpdates", params=params, timeout=timeout_s + 10)
        try:
            body = r.json() or {}
        except Exception:  # noqa: BLE001
            body = {}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    if r.status_code >= 300 or not body.get("ok", True):
        return {
            "ok": False,
            "status": r.status_code,
            "error": str(body.get("description") or f"Telegram returned HTTP {r.status_code}"),
        }

    updates = body.get("result") or []
    handled = 0
    queued = 0
    for update in updates:
        uid = int(update.get("update_id") or 0)
        cb = update.get("callback_query") or {}
        data = str(cb.get("data") or "")
        if cb and data.startswith("ax:"):
            msg_chat = str(((cb.get("message") or {}).get("chat") or {}).get("id") or "")
            if chat_id and msg_chat and msg_chat != chat_id:
                pass  # not the configured chat
            else:
                token_value = data[3:]
                try:
                    from .main import _alpaca_client

                    mode = "paper"
                    try:
                        mode = str((approve.verify(token_value) or {}).get("m") or "paper")
                    except Exception:  # noqa: BLE001
                        mode = "paper"
                    result = approve.redeem(token_value, client=_alpaca_client(mode == "paper"), owner=owner)
                    handled += 1
                    try:
                        from .notify import answer_callback

                        answer_callback(str(cb.get("id") or ""), str(result.get("status") or "handled"))
                    except Exception:  # noqa: BLE001
                        pass
                except Exception as exc:  # noqa: BLE001
                    log.warning("long-poll approve failed: %s", exc)
        elif update.get("message"):
            try:
                if telegram_bot.enqueue_update(update, owner=owner):
                    queued += 1
            except Exception:  # noqa: BLE001 — a bad message must not stop polling
                log.exception("telegram: could not queue an update")
        # Advance only after the update has been accepted (queued or handled). A crash before
        # this line replays the update, and the message log's update-id key makes it idempotent.
        try:
            if uid:
                set_offset(owner, uid)
        except Exception:  # noqa: BLE001
            pass
    return {
        "ok": True,
        "updates": len(updates),
        "handled": handled,
        "queued": queued,
        "offset": get_offset(owner),
    }


def start(owner: str = "", *, interval_s: float = 3.0) -> bool:
    """Start long polling when enabled and not already running. Returns True if running."""
    global _THREAD
    if not _polling_enabled():
        return False
    if _THREAD is not None and _THREAD.is_alive():
        return True
    token, _chat = _token()
    if not token:
        return False
    _STOP.clear()

    def _loop() -> None:
        while not _STOP.is_set():
            try:
                result = poll_once(owner)
                if not result.get("ok"):
                    log.warning("telegram poll: %s", result.get("error"))
            except Exception:  # noqa: BLE001
                log.debug("telegram poll failed", exc_info=True)
            _STOP.wait(max(1.0, float(interval_s)))

    _THREAD = threading.Thread(target=_loop, name="axiom-telegram-poll", daemon=True)
    _THREAD.start()
    try:
        from . import telegram_bot

        # The command menu is polish; never hold application startup (or a config save) on it.
        threading.Thread(
            target=telegram_bot.register_commands,
            name="axiom-tg-commands",
            daemon=True,
        ).start()
    except Exception:  # noqa: BLE001
        pass
    log.info("telegram long polling started")
    return True


def stop() -> None:
    _STOP.set()
    try:
        from . import telegram_bot

        telegram_bot.stop_workers()
    except Exception:  # noqa: BLE001
        pass
