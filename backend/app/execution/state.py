"""Execution state: the kill switch and the live-arming record.

Deliberately its own table rather than a settings field: "halted" must be readable by every
submission path without loading the agent config, and it must survive a process restart. The
arming record is what makes live trading a deliberate act (plan §3.8 / P4-2).
"""

from __future__ import annotations

import json
import logging
import time

log = logging.getLogger("axiom.execution.state")


def _conn():
    from ..core import db

    return db.connect_ready()


def _row(owner: str) -> dict:
    with _conn() as conn:
        row = conn.execute(
            "SELECT * FROM execution_state WHERE owner_user = :owner", {"owner": owner or ""}
        ).fetchone()
    if row is None:
        return {
            "owner_user": owner or "",
            "halted": False,
            "halted_at": None,
            "halt_reason": "",
            "armed_at": None,
            "armed_until": None,
            "armed_by": "",
            "account_last4": "",
            "live_max_order_notional": None,
            "live_max_orders_per_day": None,
            "orders_today": 0,
            "orders_today_date": "",
        }
    out = {key: row[key] for key in row.keys()}
    out["halted"] = bool(out.get("halted"))
    return out


def state(owner: str = "") -> dict:
    return _row(owner)


def halted(owner: str = "") -> bool:
    return bool(state(owner)["halted"])


def halt(reason: str, owner: str = "") -> dict:
    with _conn() as conn:
        conn.execute(
            "INSERT INTO execution_state (owner_user, halted, halted_at, halt_reason) "
            "VALUES (:owner, 1, :at, :reason) "
            "ON CONFLICT(owner_user) DO UPDATE SET halted = 1, halted_at = :at, halt_reason = :reason",
            {"owner": owner or "", "at": time.time(), "reason": str(reason or "")[:500]},
        )
    log.warning("execution HALTED: %s", reason)
    return state(owner)


def resume(owner: str = "") -> dict:
    with _conn() as conn:
        conn.execute(
            "UPDATE execution_state SET halted = 0, halted_at = NULL, halt_reason = '' "
            "WHERE owner_user = :owner",
            {"owner": owner or ""},
        )
    log.warning("execution resumed")
    return state(owner)


def arm(owner: str, *, actor: str, account_last4: str, days: int = 30, max_notional: float | None = None, max_orders: int | None = None) -> dict:
    """Enable live trading for a bounded window. Requires the account's last four digits."""
    if not str(account_last4 or "").strip():
        raise ValueError("confirm the live account's last four digits to arm live trading.")
    days = max(1, min(int(days or 30), 30))
    until = time.time() + days * 86400
    with _conn() as conn:
        conn.execute(
            "INSERT INTO execution_state (owner_user, armed_at, armed_until, armed_by, "
            "account_last4, live_max_order_notional, live_max_orders_per_day, doc) "
            "VALUES (:owner, :at, :until, :by, :last4, :notional, :orders, :doc) "
            "ON CONFLICT(owner_user) DO UPDATE SET armed_at = :at, armed_until = :until, "
            "armed_by = :by, account_last4 = :last4, live_max_order_notional = :notional, "
            "live_max_orders_per_day = :orders",
            {
                "owner": owner or "",
                "at": time.time(),
                "until": until,
                "by": actor or "",
                "last4": str(account_last4).strip()[-4:],
                "notional": max_notional,
                "orders": max_orders,
                "doc": json.dumps({"days": days}),
            },
        )
    log.warning("live trading ARMED until %s by %s", time.ctime(until), actor)
    return state(owner)


def disarm(owner: str = "") -> dict:
    with _conn() as conn:
        conn.execute(
            "UPDATE execution_state SET armed_at = NULL, armed_until = NULL, armed_by = '' "
            "WHERE owner_user = :owner",
            {"owner": owner or ""},
        )
    return state(owner)


def armed(owner: str = "") -> tuple[bool, str]:
    """(is_armed, reason_it_is_not). An expired arm is not armed."""
    st = state(owner)
    until = st.get("armed_until")
    if not until:
        return False, "live trading is not armed"
    if float(until) < time.time():
        return False, "the live-trading arm has expired — re-arm it deliberately"
    return True, ""


def note_order(owner: str = "") -> int:
    """Count an order placed today (live limits are per day); returns the new count."""
    today = time.strftime("%Y-%m-%d")
    with _conn() as conn:
        conn.execute(
            "INSERT INTO execution_state (owner_user, orders_today, orders_today_date) "
            "VALUES (:owner, 1, :day) "
            "ON CONFLICT(owner_user) DO UPDATE SET "
            "orders_today = CASE WHEN orders_today_date = :day THEN orders_today + 1 ELSE 1 END, "
            "orders_today_date = :day",
            {"owner": owner or "", "day": today},
        )
    return orders_today(owner)


def orders_today(owner: str = "") -> int:
    st = state(owner)
    if st.get("orders_today_date") != time.strftime("%Y-%m-%d"):
        return 0
    return int(st.get("orders_today") or 0)
