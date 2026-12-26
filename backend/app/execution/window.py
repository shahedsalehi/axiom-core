"""The order window and entry expiry (review #2 Q1-4).

A 07:30 Desk Run produces ideas hours before the market opens. A tap then cannot be an order —
the OMS refuses outside the session, and a token cannot sit until 09:30 without re-checking the
world. So the tap creates a **queued intent** and this module sends it at 09:35, after re-running
every gate with fresh prices. If the price has moved past the policy's slippage limit, the intent
goes `stale` and you are told; it does not chase.

``expire_entries`` is the other half: an unfilled limit entry older than
``execution.entry_valid_days`` is cancelled, so a Monday pullback limit cannot fill three weeks
later on a thesis that died.
"""

from __future__ import annotations

import logging
import time

from ..portfolio import policy as policy_mod
from . import intents as intent_store
from . import state as exec_state

log = logging.getLogger("axiom.execution.window")


def _client_for(mode: str):
    from ..main import _alpaca_client

    return _alpaca_client(mode != "live")


def _slippage_pct(policy: dict, idea: dict, last: float | None) -> float | None:
    entry = idea.get("entry")
    try:
        entry = float(entry) if entry is not None else None
    except (TypeError, ValueError):
        entry = None
    if not entry or not last:
        return None
    return abs(float(last) - entry) / entry * 100.0


def run_order_window(*, owner: str = "", dry_run: bool = False, mode: str | None = None) -> dict:
    """Re-gate and send every queued intent that still qualifies. Never raises."""
    from .oms import execute_intent

    expired = intent_store.expire()
    summary: dict = {
        "expired": expired,
        "sent": [],
        "refused": [],
        "stale": [],
        "queued": [],
        "dry_run": dry_run,
        "checked": 0,
    }
    policy = policy_mod.load(owner)
    max_slip = float((policy.get("execution") or {}).get("max_entry_slippage_pct", 1.5))

    for intent in intent_store.queued(owner):
        if intent is None:
            continue
        if mode and str(intent.get("mode") or "paper") != mode:
            continue
        summary["checked"] += 1
        iid = str(intent.get("id") or "")
        payload = intent.get("payload") or {}
        idea = payload.get("idea") or {}
        client = _client_for(str(intent.get("mode") or "paper"))

        # A price that ran away is a refusal, not a chase (and a queued *exit* is always allowed:
        # reducing risk should not depend on the entry price).
        if str(intent.get("action")) in ("open", "add") and idea.get("entry"):
            last = None
            try:
                q = client.quote(str(idea.get("symbol") or "")) or {}
                last = q.get("last") or q.get("ask")
            except Exception:  # noqa: BLE001
                last = None
            slip = _slippage_pct(policy, idea, last)
            if slip is not None and slip > max_slip:
                if not dry_run:
                    intent_store.finish(
                        iid,
                        "stale",
                        {"reason": f"price moved {slip:.1f}% past entry (limit {max_slip:g}%)"},
                    )
                summary["stale"].append({"intent_id": iid, "slippage_pct": round(slip, 2)})
                continue

        if dry_run:
            summary["queued"].append({"intent_id": iid, "action": intent.get("action")})
            continue

        if not intent_store.claim(iid):
            continue  # another worker (or a double tap) got it
        try:
            result = execute_intent(intent, client=client)
        except Exception as exc:  # noqa: BLE001 — one intent must not stop the window
            log.exception("order window failed for %s", iid)
            intent_store.finish(iid, "refused", {"reason": f"{type(exc).__name__}: {exc}"})
            summary["refused"].append({"intent_id": iid, "reason": str(exc)})
            continue

        status = str(result.get("status") or "refused")
        if status == "queued":
            intent_store.queue(iid, str(result.get("reason") or "still queued"))
            summary["queued"].append({"intent_id": iid, "reason": result.get("reason")})
        elif status in ("placed", "trimmed", "closed", "stop_moved", "recorded", "already_submitted"):
            intent_store.finish(iid, "sent", result)
            summary["sent"].append({"intent_id": iid, "status": status, "ledger_id": result.get("ledger_id")})
        elif status == "stale":
            intent_store.finish(iid, "stale", result)
            summary["stale"].append({"intent_id": iid, "reason": result.get("reason")})
        else:
            intent_store.finish(iid, "refused", result)
            summary["refused"].append({"intent_id": iid, "reason": result.get("reason") or status})
    return summary


def expire_entries(*, owner: str = "", dry_run: bool = False) -> dict:
    """Cancel unfilled entry orders older than ``entry_valid_days`` (trading days).

    Also expires tokens whose intent window lapsed, so a stale button cannot be tapped later.
    """
    from ..portfolio.ledger import ledger_store

    expired_intents = intent_store.expire()
    policy = policy_mod.load(owner)
    valid_days = int((policy.get("execution") or {}).get("entry_valid_days", 2) or 2)
    cutoff = time.time() - (valid_days + 2) * 86400  # calendar slack for weekends
    store = ledger_store()
    cancelled: list[str] = []
    for row in store.list(status="pending", owner=owner or None, limit=500):
        opened = float(row.get("opened_at") or 0)
        if opened and opened > cutoff:
            continue
        symbol = str(row.get("symbol") or "").upper()
        if dry_run:
            cancelled.append(symbol)
            continue
        for order in store.orders(row["id"]):
            if str(order.get("role")) == "entry" and order.get("broker_order_id"):
                try:
                    _client_for(str(row.get("account_mode") or "paper")).cancel_order(order["broker_order_id"])
                except Exception:  # noqa: BLE001 — already filled/cancelled is fine
                    pass
        store.update(row["id"], status="cancelled")
        store.record_event(row["id"], "expired", {"valid_days": valid_days})
        cancelled.append(symbol)
    return {"expired_intents": expired_intents, "cancelled_entries": cancelled, "dry_run": dry_run}


def halt_check(*, owner: str = "", daily_loss_pct: float | None = None, drawdown_pct: float | None = None) -> dict:
    """Halt automatically when the policy's loss limits are breached (review #2 F18).

    Entries are blocked; protective stops are untouched. Resuming is manual — an automatic
    resume after a bad day is how a drawdown becomes a wipeout.
    """
    st = exec_state.state(owner)
    if st.get("halted"):
        return {"halted": True, "reason": st.get("halt_reason"), "new": False}
    policy = policy_mod.load(owner)
    risk = policy.get("risk") or {}
    daily_limit = float(risk.get("daily_loss_halt_pct", 2.0))
    drawdown_limit = float(risk.get("drawdown_halt_pct", 8.0))
    reason = ""
    if daily_loss_pct is not None and float(daily_loss_pct) <= -abs(daily_limit):
        reason = f"daily loss {abs(float(daily_loss_pct)):.2f}% reached the {daily_limit:g}% halt"
    elif drawdown_pct is not None and float(drawdown_pct) >= abs(drawdown_limit):
        reason = f"drawdown {abs(float(drawdown_pct)):.2f}% reached the {drawdown_limit:g}% halt"
    if reason:
        exec_state.halt(reason, owner)
        try:
            from ..notify import send

            send("Axiom: trading halted", reason, level="critical")
        except Exception:  # noqa: BLE001
            pass
        return {"halted": True, "reason": reason, "new": True}
    return {"halted": False, "reason": "", "new": False}
