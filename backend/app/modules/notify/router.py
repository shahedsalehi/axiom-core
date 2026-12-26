"""Notification settings (plan P3-3).

The channel credentials live in the agent config (never returned by the read endpoint), and the
test button sends one real message so "it is configured" is proven rather than assumed.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request

router = APIRouter(prefix="/api/notify")

log = logging.getLogger("axiom.notify.router")

ROUTE_INVENTORY: list[tuple[str, str]] = [
    ("GET", "/api/notify/config"),
    ("PUT", "/api/notify/config"),
    ("POST", "/api/notify/test"),
    ("POST", "/api/notify/plan/{plan_id}"),
    ("POST", "/api/notify/telegram/webhook"),
    ("GET", "/api/notify/telegram/chat"),
    ("GET", "/api/notify/telegram/messages"),
    ("POST", "/api/notify/telegram/poll"),
]


@router.get("/config")
def api_notify_config():
    """Current channel plus whether its credential is set (never the credential itself)."""
    from ...notify import CHANNELS, config, configured

    cfg = config()
    cfg["channels"] = list(CHANNELS)
    cfg["configured"] = configured()
    return cfg


@router.put("/config")
def api_notify_config_put(payload: dict, request: Request):
    """Update notification settings. Body: `{channel, telegram_bot_token?, telegram_chat_id?,
    notify_webhook_url?, notify_ntfy_topic?}`.

    An absent or empty secret keeps the stored value (same rule as the Alpaca keys) so switching
    channel cannot erase a token."""
    from ...main import _admin_gate, agent_cfg
    from ...notify import CHANNELS, config, configured

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may change notification settings.")
    channel = str(payload.get("channel") or "").strip().lower()
    if channel and channel not in CHANNELS:
        raise HTTPException(status_code=400, detail=f"channel must be one of {', '.join(CHANNELS)}")
    patch: dict = {}
    if channel:
        patch["notify_channel"] = channel
    if str(payload.get("telegram_bot_token") or "").strip():
        patch["telegram_bot_token"] = str(payload["telegram_bot_token"]).strip()
    if str(payload.get("telegram_chat_id") or "").strip():
        patch["telegram_chat_id"] = str(payload["telegram_chat_id"]).strip()
    if str(payload.get("notify_webhook_url") or "").strip():
        patch["notify_webhook_url"] = str(payload["notify_webhook_url"]).strip()
    if str(payload.get("notify_ntfy_topic") or "").strip():
        patch["notify_ntfy_topic"] = str(payload["notify_ntfy_topic"]).strip()
    if payload.get("clear_token"):
        patch["telegram_bot_token"] = ""
    if patch:
        agent_cfg.update(patch)
        # A token saved from the wizard should make the bot reachable now, not after a restart.
        # `start()` is idempotent and respects the webhook/auto rules.
        if patch.get("telegram_bot_token") or patch.get("telegram_chat_id"):
            try:
                from ... import notify_poll

                notify_poll.start()
            except Exception:  # noqa: BLE001 — saving settings must not fail on a poller
                pass
    cfg = config()
    cfg["channels"] = list(CHANNELS)
    cfg["configured"] = configured()
    return cfg


@router.post("/test")
def api_notify_test():
    """Send a real test message through the configured channel."""
    from ...notify import send_test

    result = send_test()
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error") or "could not send the test message")
    return result


@router.post("/plan/{plan_id}")
def api_notify_plan(plan_id: str, payload: dict | None = None, request: Request = None):  # type: ignore[assignment]
    """Send a plan as a notification with **Approve** buttons (plan P3-4).

    Each executable idea gets a signed, single-use, 2-hour token that names the exact idea and
    quantity; the button posts to `/api/execution/approve/{token}`. Non-executable ideas are
    listed with their rejection reason and get no button.

    Body `{mode?: "paper"|"live", dry_run?: boolean}` — dry_run renders the digest but sends
    nothing (useful from the CLI)."""
    from ...agent.plan import plan_store
    from ...core.accounts import current_owner
    from ...execution.approve import mint
    from ...main import require_admin
    from ...notify import digest

    require_admin(request, "Administrator access is required to mint or send plan approval digests.")
    owner = (current_owner(request) or "") if request is not None else ""
    plan = plan_store().get(plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"Plan '{plan_id}' not found.")
    body = payload or {}
    mode = str(body.get("mode") or "paper").lower()
    ideas = plan.get("trade_plan") or []

    lines = [f"{plan.get('title') or 'Plan'} — {plan.get('date') or ''}".strip()]
    actions: list[dict] = []
    for idea in ideas:
        sym = idea.get("symbol") or "?"
        if idea.get("rejected_reason"):
            lines.append(f"- {sym}: not executable — {idea['rejected_reason']}")
            continue
        action = str(idea.get("action") or "open").lower()
        computed = idea.get("computed") if isinstance(idea.get("computed"), dict) else {}
        size_bit = ""
        if computed.get("qty") is not None or computed.get("contracts") is not None:
            size_bit = " · {} sh · ${:,.0f} risk ({:.2f}% NAV)".format(
                computed.get("qty") if computed.get("qty") is not None else computed.get("contracts"),
                float(computed.get("risk_dollars") or 0.0),
                float(computed.get("risk_pct_nav") or 0.0),
            )
        if action in ("open", "add"):
            lines.append(
                "- {a} {s}: entry {e} stop {st} target {t} ({h}d){size}".format(
                    a=action.upper(),
                    s=sym,
                    e=idea.get("entry"),
                    st=idea.get("stop"),
                    t=idea.get("target"),
                    h=idea.get("horizon_days"),
                    size=size_bit,
                )
            )
            token = mint("open", {"idea": idea}, owner=owner, mode=mode, sized=computed)
            actions.append({"label": f"Approve {sym}", "data": f"ax:{token}"})
        elif action == "trim" and idea.get("ledger_id"):
            frac = idea.get("fraction")
            try:
                frac_v = float(frac)
            except (TypeError, ValueError):
                lines.append(f"- {sym}: trim verdict without a fraction — no button (ask for a size)")
                continue
            lines.append(f"- TRIM {sym}: {frac_v:.0%} of the position")
            token = mint("trim", {"ledger_id": idea["ledger_id"], "fraction": frac_v}, owner=owner, mode=mode)
            actions.append({"label": f"Trim {sym} {frac_v:.0%}", "data": f"ax:{token}"})
        elif action == "close" and idea.get("ledger_id"):
            lines.append(f"- CLOSE {sym}")
            token = mint("close", {"ledger_id": idea["ledger_id"]}, owner=owner, mode=mode)
            actions.append({"label": f"Close {sym}", "data": f"ax:{token}"})
        elif action in ("tighten_stop", "stop") and idea.get("ledger_id"):
            new_stop = idea.get("new_stop") or idea.get("stop")
            lines.append(f"- TIGHTEN {sym}: stop to {new_stop}")
            token = mint("stop", {"ledger_id": idea["ledger_id"], "new_stop": new_stop}, owner=owner, mode=mode)
            actions.append({"label": f"Stop {sym} → {new_stop}", "data": f"ax:{token}"})
        elif action == "hold":
            lines.append(f"- HOLD {sym}")
        else:
            lines.append(f"- {action.upper()} {sym} (no button)")
    if not ideas:
        lines.append("No trade ideas — no trade today is a result.")

    if body.get("dry_run"):
        return {"dry_run": True, "message": "\n".join(lines), "actions": actions}

    result = digest(f"Desk plan: {plan.get('title') or plan_id}", lines, actions=actions[:3])
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error") or "could not send the digest")
    return {"ok": True, "channel": result.get("channel"), "buttons": len(actions[:3]), "plan_id": plan_id}


@router.get("/telegram/chat")
def api_telegram_chat():
    """Find the chat id from the bot's recent updates (review: setup friction).

    Telegram's `chat not found` is almost always "the bot was never started", and the id copied
    from somewhere else looks just as plausible. This reads the newest chat that has messaged the
    bot, so the wizard can fill the id it has actually seen. It returns chat metadata only — never
    message text — and it does not confirm (offset) the updates.
    """
    from ...agent.config import AgentConfig
    from ...data import http_client

    token = str(AgentConfig().data.get("telegram_bot_token") or "")
    if not token:
        raise HTTPException(status_code=400, detail="set the bot token first")

    bot_username = ""
    try:
        me = http_client.get(f"https://api.telegram.org/bot{token}/getMe", timeout=10)
        if me.status_code < 300:
            bot_username = str(((me.json() or {}).get("result") or {}).get("username") or "")
    except Exception:  # noqa: BLE001 — the chat lookup is still worth trying
        bot_username = ""

    try:
        response = http_client.get(
            f"https://api.telegram.org/bot{token}/getUpdates",
            params={"limit": 20, "timeout": 0, "allowed_updates": '["message","my_chat_member"]'},
            timeout=20,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"could not reach Telegram: {exc}") from exc

    try:
        body = response.json() or {}
    except Exception:  # noqa: BLE001
        body = {}
    if response.status_code >= 300 or not body.get("ok"):
        reason = str(body.get("description") or "Telegram refused the lookup")
        raise HTTPException(status_code=400, detail=reason)

    chats: list[dict] = []
    for update in body.get("result") or []:
        payload = update.get("message") or update.get("my_chat_member") or {}
        chat = (payload.get("chat") or {}) if isinstance(payload, dict) else {}
        if not chat.get("id"):
            continue
        chats.append(
            {
                "chat_id": str(chat.get("id")),
                "type": str(chat.get("type") or ""),
                "username": str(chat.get("username") or ""),
                "title": str(chat.get("title") or chat.get("first_name") or ""),
            }
        )
    if not chats:
        hint = f" Open @{bot_username} in Telegram and press Start first." if bot_username else (
            " Open your bot in Telegram and press Start first."
        )
        raise HTTPException(status_code=400, detail=f"no chat has messaged the bot yet.{hint}")

    newest = chats[-1]
    return {"ok": True, "bot_username": bot_username, **newest, "seen": len(chats)}


@router.get("/telegram/messages")
def api_telegram_messages(chat_id: str = "", limit: int = 100):
    """The transport ledger: every inbound and outbound Telegram message (review: bot logging).

    Newest first. This is the audit view for "what did the bot receive and what did it send"; the
    conversation itself lives on the Research session. Intended for the operator and tests, and it
    never returns the bot token."""
    from ... import telegram_bot

    return {
        "messages": telegram_bot.recent_messages(
            chat_id=chat_id, limit=max(1, min(int(limit), 500))
        )
    }


@router.post("/telegram/poll")
def api_telegram_poll(payload: dict | None = None):
    """Run one Telegram `getUpdates` pass.

    This is the no-public-URL transport: a home box behind NAT cannot receive a webhook, so the
    app can pull updates instead. Messages are queued for the per-chat worker and approvals are
    handled inline. The background loop starts automatically when a token + chat id are set
    (disable with `AXIOM_TELEGRAM_POLLING=0`).

    Body `{timeout_s?}`. A missing bot token is a 400, not an empty success."""
    from ...notify_poll import poll_once

    body = payload or {}
    try:
        timeout_s = int(body.get("timeout_s") or 20)
    except (TypeError, ValueError):
        timeout_s = 20
    result = poll_once(timeout_s=max(1, min(timeout_s, 60)))
    if result.get("error") == "telegram bot token is not set":
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/telegram/webhook")
def api_telegram_webhook(payload: dict, request: Request):
    """Telegram callback endpoint for the Approve buttons (plan P3-4).

    Fails closed: the `X-Telegram-Bot-Api-Secret-Token` header must match the configured
    `telegram_webhook_secret`, and the chat must be the configured one. Anything else is a 403 —
    an open callback URL would be an unauthenticated trading endpoint."""
    from ...agent.config import AgentConfig
    from ...execution.approve import redeem
    from ...notify import answer_callback

    cfg = AgentConfig()
    expected = str(cfg.data.get("telegram_webhook_secret") or "")
    supplied = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not expected or supplied != expected:
        raise HTTPException(status_code=403, detail="bad or missing webhook secret")

    data = payload or {}
    chat_id = str(
        ((data.get("callback_query") or {}).get("message") or {}).get("chat", {}).get("id")
        or ((data.get("message") or {}).get("chat", {}) or {}).get("id")
        or ""
    )
    if chat_id and str(cfg.data.get("telegram_chat_id") or "") and chat_id != str(cfg.data.get("telegram_chat_id")):
        raise HTTPException(status_code=403, detail="chat is not the configured one")

    # A plain message is a conversation turn, not an approval. Queue it so the HTTP request
    # returns immediately; the worker runs the same audited chat path as long polling.
    if data.get("message") and not data.get("callback_query"):
        from ... import telegram_bot

        queued = telegram_bot.enqueue_update(data)
        return {"ok": True, "queued": bool(queued)}

    callback = data.get("callback_query") or {}
    callback_id = str(callback.get("id") or "")
    raw = str(callback.get("data") or "")
    # "ax:" is the short-token form (Q0-1). "approve:" is the old prefix, kept so a button sent
    # by the previous build still resolves.
    token = ""
    if raw.startswith("ax:"):
        token = raw[3:]
    elif raw.startswith("approve:"):
        token = raw.split("approve:", 1)[1]
    if not token:
        if callback_id:
            answer_callback(callback_id, "Nothing to approve.")
        return {"ok": True, "handled": False}
    try:
        from ...main import _alpaca_client

        mode = "paper"
        try:
            from ...execution.approve import verify as _verify

            mode = str((_verify(token) or {}).get("m") or "paper")
        except Exception:  # noqa: BLE001
            mode = "paper"
        result = redeem(token, client=_alpaca_client(mode == "paper"), owner="")
    except Exception as exc:  # noqa: BLE001 — the button must answer even on a failure
        result = {"status": "refused", "reason": f"{type(exc).__name__}: {exc}"}

    summary = result.get("status") or "refused"
    if result.get("reason"):
        summary = f"{summary}: {str(result['reason'])[:120]}"
    if callback_id:
        answer_callback(callback_id, summary)
    return {"ok": True, "handled": True, "result": summary}
