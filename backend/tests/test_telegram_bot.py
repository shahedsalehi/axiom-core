"""Telegram conversations: sessions, commands, the message ledger and polling routing.

The bot is tested without a model: `_turn` is the single seam to the chat loop, so these tests
exercise the transport, authorization, idempotency and session lifecycle deterministically.
"""

from __future__ import annotations

import time

import pytest

from app import notify_poll, telegram_bot
from app.agent.chat import ChatTurn
from app.agent.config import AgentConfig


def _update(
    text: str = "Hi",
    *,
    chat: str = "42",
    from_id: str = "7",
    message_id: int = 1,
    update_id: int = 1,
) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "text": text,
            "chat": {"id": int(chat), "type": "private"},
            "from": {"id": int(from_id)},
        },
    }


@pytest.fixture
def sent(monkeypatch):
    calls: list[dict] = []
    turns: list[tuple[str, str]] = []

    def fake_send(text, chat_id=None, reply_to_message_id=None):
        calls.append({"text": text, "chat_id": chat_id, "reply_to": reply_to_message_id})
        return {"ok": True, "message_id": len(calls), "status": 200}

    def fake_turn(session_id, text):
        turns.append((session_id, text))
        return ChatTurn(session_id=session_id, reply=f"pong: {text}", rounds=1)

    monkeypatch.setattr(telegram_bot, "telegram_send", fake_send)
    monkeypatch.setattr(telegram_bot, "telegram_typing", lambda chat_id: {"ok": True})
    monkeypatch.setattr(telegram_bot, "_turn", fake_turn)
    cfg = AgentConfig()
    cfg.update(
        {
            "telegram_bot_token": "T0K",
            "telegram_chat_id": "42",
            "telegram_session_ttl_hours": 24,
        }
    )
    return {"calls": calls, "turns": turns}


def test_a_message_starts_a_session_and_gets_a_reply(sent):
    result = telegram_bot.handle_update(_update("Hi"))
    assert result["status"] == "handled" and result["kind"] == "turn"
    assert sent["turns"] and sent["turns"][0][1] == "Hi"
    assert any("pong: Hi" in c["text"] for c in sent["calls"])

    sessions = telegram_bot.list_sessions("42")
    assert len(sessions) == 1
    assert sessions[0]["status"] == "live"

    messages = telegram_bot.recent_messages(chat_id="42")
    assert {m["direction"] for m in messages} == {"in", "out"}
    inbound = [m for m in messages if m["direction"] == "in"][0]
    assert inbound["text"] == "Hi" and inbound["status"] == "received"
    assert inbound["session_id"] == sessions[0]["session_id"]


def test_a_reply_hands_the_quoted_alert_to_the_model(sent):
    """A swipe-reply carries the alert in `reply_to_message`, not in `message.text`."""
    update = _update("Please create a stop order", message_id=100, update_id=9)
    update["message"]["reply_to_message"] = {
        "message_id": 90,
        "text": (
            "Axiom: position without a stop\n\nThese positions have a planned stop but no "
            "live stop order at the broker: USO"
        ),
        "from": {"id": 1, "first_name": "Axiom"},
    }

    result = telegram_bot.handle_update(update)

    assert result["status"] == "handled"
    prompt = sent["turns"][0][1]
    assert "replying to Axiom's message" in prompt
    assert "position without a stop" in prompt and "USO" in prompt
    assert prompt.rstrip().endswith("Please create a stop order")
    # The message log keeps what the user typed, not the enriched prompt.
    inbound = [m for m in telegram_bot.recent_messages(chat_id="42") if m["direction"] == "in"][-1]
    assert inbound["text"] == "Please create a stop order"


def test_a_partial_quote_is_included_in_the_prompt(sent):
    update = _update("what does that mean?", message_id=101, update_id=10)
    update["message"]["quote"] = {"text": "satellite would be 43.3% of NAV", "is_manual": True}

    telegram_bot.handle_update(update)

    prompt = sent["turns"][0][1]
    assert "43.3% of NAV" in prompt
    assert prompt.rstrip().endswith("what does that mean?")


def test_the_same_update_is_handled_once(sent):
    first = telegram_bot.handle_update(_update("Hi", update_id=11))
    second = telegram_bot.handle_update(_update("Hi", update_id=11))
    assert first["status"] == "handled"
    assert second["status"] == "duplicate"
    assert len([c for c in sent["calls"] if c["text"].startswith("pong")]) == 1
    assert len(telegram_bot.recent_messages(chat_id="42")) == 2  # one in, one out


def test_an_expired_session_starts_a_new_one_and_can_be_resumed(sent):
    telegram_bot.handle_update(_update("first", update_id=1))
    old = telegram_bot.list_sessions("42")[0]
    with telegram_bot._conn() as conn:
        conn.execute(
            "UPDATE telegram_sessions SET expires_at = :e WHERE session_id = :s",
            {"e": time.time() - 1, "s": old["session_id"]},
        )

    result = telegram_bot.handle_update(_update("second", update_id=2))
    assert result["session_id"] != old["session_id"]
    assert any("expired" in c["text"] for c in sent["calls"])
    assert any(s["status"] == "expired" for s in telegram_bot.list_sessions("42"))

    resumed = telegram_bot.handle_update(
        _update(f"/resume {old['session_id'][:12]}", update_id=3)
    )
    assert resumed["kind"] == "resume"
    live = telegram_bot._latest_session("42")
    assert live and live["session_id"] == old["session_id"]

    telegram_bot.handle_update(_update("third", update_id=4))
    assert sent["turns"][-1][0] == old["session_id"]


def test_new_sessions_status_and_stop_are_deterministic_commands(sent):
    telegram_bot.handle_update(_update("/new", update_id=1))
    first = telegram_bot._latest_session("42")
    assert first is not None

    telegram_bot.handle_update(_update("/new", update_id=2))
    sessions = telegram_bot.list_sessions("42")
    assert len(sessions) == 2
    assert any(s["status"] == "closed" for s in sessions)

    telegram_bot.handle_update(_update("/status", update_id=3))
    assert any("Status: live" in c["text"] for c in sent["calls"])

    telegram_bot.handle_update(_update("/stop", update_id=4))
    assert telegram_bot._latest_session("42") is None
    assert any(s["status"] == "stopped" for s in telegram_bot.list_sessions("42"))

    telegram_bot.handle_update(_update("/sessions", update_id=5))
    assert any("Your sessions" in c["text"] for c in sent["calls"])


def test_an_unauthorized_chat_is_logged_and_never_answered(sent):
    result = telegram_bot.handle_update(_update("secret", chat="999", update_id=77))
    assert result["status"] == "ignored"
    assert sent["calls"] == []
    logged = telegram_bot.recent_messages(chat_id="999")
    assert logged and logged[0]["status"] == "ignored"
    assert logged[0]["text"] == ""  # do not retain an unknown chat's content


def test_a_long_reply_is_split_across_messages(sent, monkeypatch):
    monkeypatch.setattr(
        telegram_bot,
        "_turn",
        lambda sid, text: ChatTurn(session_id=sid, reply="x" * 8200, rounds=1),
    )
    telegram_bot.handle_update(_update("long", update_id=1))
    replies = [c for c in sent["calls"] if c["text"].startswith("x")]
    assert len(replies) == 3
    assert all(len(c["text"]) <= telegram_bot.MAX_CHUNK for c in replies)


def test_poll_once_queues_a_message_and_advances_the_offset(monkeypatch):
    from app.data import http_client

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "ok": True,
                "result": [
                    {
                        "update_id": 51,
                        "message": {
                            "message_id": 9,
                            "text": "hello",
                            "chat": {"id": 42},
                            "from": {"id": 7},
                        },
                    }
                ],
            }

    seen: list[dict] = []
    monkeypatch.setattr(notify_poll, "_token", lambda: ("T0K", "42"))
    monkeypatch.setattr(notify_poll, "get_offset", lambda owner="": 0)
    monkeypatch.setattr(notify_poll, "set_offset", lambda owner, value: seen.append({"offset": value}))
    monkeypatch.setattr(http_client, "get", lambda url, **kw: _Resp())
    monkeypatch.setattr(telegram_bot, "enqueue_update", lambda update, owner="": True)

    result = notify_poll.poll_once()
    assert result["ok"] and result["queued"] == 1
    assert seen[-1]["offset"] == 51


def test_polling_is_automatic_once_the_bot_is_configured(monkeypatch):
    monkeypatch.setattr(notify_poll, "_token", lambda: ("T0K", "42"))
    monkeypatch.delenv("AXIOM_TELEGRAM_POLLING", raising=False)
    assert notify_poll._polling_enabled() is True
    monkeypatch.setenv("AXIOM_TELEGRAM_POLLING", "0")
    assert notify_poll._polling_enabled() is False
    monkeypatch.delenv("AXIOM_TELEGRAM_POLLING", raising=False)
    AgentConfig().update({"telegram_webhook_secret": "s3cret"})
    assert notify_poll._polling_enabled() is False


def test_the_session_live_window_is_configurable_and_survives_a_save():
    cfg = AgentConfig()
    cfg.update({"telegram_session_ttl_hours": 12})
    assert AgentConfig().telegram_session_ttl_hours() == 12
    AgentConfig().update({"temperature": 0.2})  # unrelated settings save
    assert AgentConfig().telegram_session_ttl_hours() == 12
