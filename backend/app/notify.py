"""Notifications: the zero-open-app path (plan §3.9, P3-3).

Telegram is the default because setup is one bot token plus a chat id (no HTTPS endpoint, no
tunnel), and its inline keyboard gives a real Approve/Skip button. Discord/Slack/generic
webhooks and ntfy.sh work too. Everything goes through ``data.http_client``, so every outbound
message is in the audit ledger, and a notification failure never fails the caller.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("axiom.notify")

CHANNELS = ("telegram", "discord", "webhook", "ntfy", "none")
TELEGRAM_API = "https://api.telegram.org"


def config() -> dict:
    """Current notification settings (secrets are never echoed)."""
    try:
        from .agent.config import AgentConfig

        cfg = AgentConfig()
        return {
            "channel": str(cfg.data.get("notify_channel") or "none").lower(),
            "telegram_bot_token_set": bool(cfg.data.get("telegram_bot_token")),
            "telegram_chat_id": str(cfg.data.get("telegram_chat_id") or ""),
            "webhook_set": bool(cfg.data.get("notify_webhook_url")),
            "ntfy_topic": str(cfg.data.get("notify_ntfy_topic") or ""),
        }
    except Exception:  # noqa: BLE001
        return {"channel": "none", "telegram_bot_token_set": False, "telegram_chat_id": "", "webhook_set": False, "ntfy_topic": ""}


def configured() -> bool:
    """True when the selected channel has what it needs."""
    try:
        from .agent.config import AgentConfig

        cfg = AgentConfig()
        channel = str(cfg.data.get("notify_channel") or "none").lower()
        if channel == "telegram":
            return bool(cfg.data.get("telegram_bot_token") and cfg.data.get("telegram_chat_id"))
        if channel in ("discord", "webhook"):
            return bool(cfg.data.get("notify_webhook_url"))
        if channel == "ntfy":
            return bool(cfg.data.get("notify_ntfy_topic"))
        return False
    except Exception:  # noqa: BLE001
        return False


def _markup(actions: list[dict] | None) -> dict | None:
    """Telegram inline keyboard: one row of buttons, each with a callback payload.

    ``callback_data`` is capped at 64 bytes by Telegram; a longer value is dropped here rather
    than rejected at send time (review #2 F1). The tokens are ~30 characters, so this is a guard
    against a future payload, not a workaround.
    """
    if not actions:
        return None
    row = []
    for action in actions[:3]:
        data = str(action.get("data") or "")
        if len(data.encode("utf-8")) > 64:
            log.warning("dropping a button: callback_data is %d bytes (limit 64)", len(data.encode("utf-8")))
            continue
        row.append({"text": str(action.get("label") or "Open")[:30], "callback_data": data})
    return {"inline_keyboard": [row]} if row else None


def _http_detail(response) -> str:
    """The provider's own reason for a failed send, redacted and bounded.

    Telegram answers ``{"description": "Bad Request: chat not found"}``; discarding that body is
    why Settings could only say "could not send the test message" and the real cause was invisible.
    """
    detail = ""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 — a non-JSON error page is still useful text
        body = None
    if isinstance(body, dict):
        detail = str(body.get("description") or body.get("message") or body.get("error") or "")
    if not detail:
        detail = str(getattr(response, "text", "") or "")
    try:
        from .core.redact import redact_text

        detail = redact_text(detail)
    except Exception:  # noqa: BLE001 — redaction must not hide the error entirely
        pass
    return detail[:300].strip()


def _result(chosen: str, response) -> dict[str, Any]:
    """Turn an HTTP response into `{ok, channel, status}` plus the provider's reason on failure."""
    status = int(getattr(response, "status_code", 0) or 0)
    if status >= 300 or status == 0:
        detail = _http_detail(response)
        log.warning("notification failed via %s: HTTP %s %s", chosen, status, detail)
        return {
            "ok": False,
            "channel": chosen,
            "status": status,
            "error": detail or f"the provider returned HTTP {status}",
        }
    result: dict[str, Any] = {"ok": True, "channel": chosen, "status": status}
    if chosen == "telegram":
        try:
            result["message_id"] = int(
                ((response.json() or {}).get("result") or {}).get("message_id") or 0
            )
        except Exception:  # noqa: BLE001
            result["message_id"] = 0
    return result


def send(
    title: str,
    message: str = "",
    *,
    level: str = "info",
    channel: str | None = None,
    actions: list[dict] | None = None,
) -> dict[str, Any]:
    """Send one notification. Returns `{ok, channel, error?}`; never raises.

    ``actions`` renders as Telegram inline buttons (used by the digest: Approve/Skip).
    """
    from .agent.config import AgentConfig

    cfg = AgentConfig()
    chosen = str(channel or cfg.data.get("notify_channel") or "none").lower()
    text = str(title or "").strip()
    if message:
        text = f"{text}\n\n{message}" if text else str(message)
    if not text:
        return {"ok": False, "channel": chosen, "error": "nothing to send"}
    if chosen == "none":
        return {"ok": False, "channel": "none", "error": "no notification channel is configured"}

    try:
        from .data import http_client
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "channel": chosen, "error": str(exc)}

    try:
        if chosen == "telegram":
            token = str(cfg.data.get("telegram_bot_token") or "")
            chat_id = str(cfg.data.get("telegram_chat_id") or "")
            if not (token and chat_id):
                return {"ok": False, "channel": chosen, "error": "telegram bot token / chat id are not set"}
            body: dict[str, Any] = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
            markup = _markup(actions)
            if markup:
                body["reply_markup"] = markup
            r = http_client.post(f"{TELEGRAM_API}/bot{token}/sendMessage", json=body, timeout=15)
            result = _result(chosen, r)
            # The notification is not a chat session, but it is still a Telegram message: put it
            # in the transport ledger so "all messages" means all of them.
            try:
                from . import telegram_bot

                telegram_bot.log_outbound(
                    chat_id,
                    text,
                    message_id=result.get("message_id"),
                    status="sent" if result.get("ok") else "failed",
                    error="" if result.get("ok") else str(result.get("error") or ""),
                )
            except Exception:  # noqa: BLE001 — logging must not fail a notification
                pass
            return result

        if chosen in ("discord", "webhook"):
            url = str(cfg.data.get("notify_webhook_url") or "")
            if not url:
                return {"ok": False, "channel": chosen, "error": "no webhook URL is set"}
            if "discord.com" in url or "discordapp.com" in url:
                payload = {"content": text[:1900], "username": "Axiom"}
            else:
                payload = {"title": title, "message": message, "text": text}
            r = http_client.post(url, json=payload, timeout=15)
            return _result(chosen, r)

        if chosen == "ntfy":
            topic = str(cfg.data.get("notify_ntfy_topic") or "").strip()
            if not topic:
                return {"ok": False, "channel": chosen, "error": "no ntfy topic is set"}
            r = http_client.post(
                f"https://ntfy.sh/{topic}",
                data=text.encode("utf-8"),
                headers={"Title": title[:100], "Priority": "high" if level == "critical" else "default"},
                timeout=15,
            )
            return _result(chosen, r)

        return {"ok": False, "channel": chosen, "error": f"unknown channel {chosen!r}"}
    except Exception as exc:  # noqa: BLE001 — a notification may never break a run
        log.warning("notification failed via %s: %s", chosen, exc)
        return {"ok": False, "channel": chosen, "error": f"{type(exc).__name__}: {exc}"}


def send_test() -> dict:
    """Settings → Notifications → "send test"."""
    return send("Axiom is connected", "This is a test notification from your trading desk.", level="info")


def telegram_send(
    text: str,
    *,
    chat_id: str | None = None,
    reply_to_message_id: int | None = None,
) -> dict[str, Any]:
    """Send one Telegram message and return the provider's message id.

    The chat bot and the notification digest both go through here so a reply is audited exactly
    like every other outbound call and a failure carries Telegram's own reason.
    """
    try:
        from .agent.config import AgentConfig
        from .data import http_client

        cfg = AgentConfig()
        token = str(cfg.data.get("telegram_bot_token") or "")
        target = str(chat_id or cfg.data.get("telegram_chat_id") or "")
        if not token:
            return {"ok": False, "channel": "telegram", "error": "telegram bot token is not set"}
        if not target:
            return {"ok": False, "channel": "telegram", "error": "telegram chat id is not set"}
        body: dict[str, Any] = {
            "chat_id": target,
            "text": str(text or "")[:4000],
            "disable_web_page_preview": True,
        }
        if reply_to_message_id:
            body["reply_to_message_id"] = int(reply_to_message_id)
            body["allow_sending_without_reply"] = True
        response = http_client.post(f"{TELEGRAM_API}/bot{token}/sendMessage", json=body, timeout=20)
        result = _result("telegram", response)
        if result.get("ok"):
            try:
                result["message_id"] = int(
                    ((response.json() or {}).get("result") or {}).get("message_id") or 0
                )
            except Exception:  # noqa: BLE001 — a sent message without an id is still sent
                result["message_id"] = 0
        return result
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram send failed: %s", exc)
        return {"ok": False, "channel": "telegram", "error": f"{type(exc).__name__}: {exc}"}


def telegram_typing(chat_id: str) -> dict:
    """Best-effort typing indicator while a slow local model works."""
    try:
        from .agent.config import AgentConfig
        from .data import http_client

        token = str(AgentConfig().data.get("telegram_bot_token") or "")
        if not token or not chat_id:
            return {"ok": False, "error": "telegram is not configured"}
        response = http_client.post(
            f"{TELEGRAM_API}/bot{token}/sendChatAction",
            json={"chat_id": str(chat_id), "action": "typing"},
            timeout=10,
        )
        return _result("telegram", response)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def answer_callback(callback_id: str, text: str = "") -> dict:
    """Stop the Telegram spinner behind an inline button and show a short result."""
    try:
        from .agent.config import AgentConfig

        token = str(AgentConfig().data.get("telegram_bot_token") or "")
    except Exception:  # noqa: BLE001
        token = ""
    if not token or not callback_id:
        return {"ok": False, "error": "no telegram token or callback id"}
    try:
        from .data import http_client

        r = http_client.post(
            f"{TELEGRAM_API}/bot{token}/answerCallbackQuery",
            json={"callback_query_id": callback_id, "text": str(text or "")[:200]},
            timeout=10,
        )
        return {"ok": r.status_code < 300, "status": r.status_code}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def digest(title: str, lines: list[str], *, actions: list[dict] | None = None, channel: str | None = None) -> dict:
    """The Desk Run digest: a short list, sent as one message."""
    return send(title, "\n".join(str(line) for line in lines if line)[:3500], actions=actions, channel=channel)
