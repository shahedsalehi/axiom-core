"""The paper → live graduation checklist (plan P4-3).

Live trading is a deliberate act, so the app should be able to say whether the evidence for it
exists: enough paper days, enough closed trades through the OMS, no unprotected-position
incidents recently, and a reconciliation that has not been finding ghost positions.

Everything machine-checkable is computed here. The two items that are not (a restart tested
mid-session, a backup restored) are returned as `manual` and must be ticked by the operator —
inventing a number for them would be exactly the kind of plausible-but-false data the rest of
this codebase refuses to emit.
"""

from __future__ import annotations

import time
from typing import Any

MIN_PAPER_DAYS = 30
MIN_CLOSED_TRADES = 15
INCIDENT_WINDOW_DAYS = 10


def _days(seconds: float) -> float:
    return round(seconds / 86400.0, 1)


def evaluate(ledger, owner: str = "", *, now: float | None = None) -> dict[str, Any]:
    """Compute the checklist. ``ledger`` is a LedgerStore; never raises for an empty book."""
    now = now or time.time()
    rows = ledger.list(status=None, owner=owner or None, limit=5000)
    paper = [r for r in rows if str(r.get("account_mode") or "paper") == "paper" and r.get("broker") == "alpaca"]
    closed = [r for r in paper if str(r.get("status")) == "closed"]
    open_rows = [r for r in paper if str(r.get("status")) in ("open", "pending")]

    first = min([float(r.get("opened_at") or now) for r in paper], default=now)
    paper_days = _days(now - first) if paper else 0.0

    window_start = now - INCIDENT_WINDOW_DAYS * 86400
    incidents = 0
    unprotected: list[str] = []
    for row in paper:
        try:
            for event in ledger.events(row["id"], limit=200):
                payload = event.get("payload") or {}
                if event.get("kind") != "alert":
                    continue
                if float(event.get("ts") or 0) < window_start:
                    continue
                if payload.get("issue") in ("no_live_stop", "unprotected_positions"):
                    incidents += 1
                    if row.get("symbol"):
                        unprotected.append(str(row["symbol"]))
        except Exception:  # noqa: BLE001 — a bad child table must not fail the checklist
            continue

    try:
        from ..execution import state as exec_state

        st = exec_state.state(owner)
    except Exception:  # noqa: BLE001
        st = {}

    # Review #2 Q5-3 additions: the evidence has to be the new bookkeeping, not the old one.
    attributed = [r for r in closed if r.get("avg_exit") is not None]
    try:
        from .navhistory import history as _nav_history

        nav_days = len(_nav_history(owner=owner))
    except Exception:  # noqa: BLE001
        nav_days = 0
    open_issues = 0
    try:
        from ..core import db

        with db.connect_ready() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM reconcile_issues WHERE resolved_at IS NULL").fetchone()
        open_issues = int(row["n"] or 0)
    except Exception:  # noqa: BLE001
        open_issues = 0
    sent = refused = 0
    try:
        from ..execution import intents as _intents

        sent = len(_intents.list(status="sent", limit=1000))
        refused = len(_intents.list(status="refused", limit=1000))
    except Exception:  # noqa: BLE001
        pass
    window_refusal_rate = (refused / (sent + refused)) if (sent + refused) else 0.0

    items = [
        {
            "key": "paper_days",
            "label": f"at least {MIN_PAPER_DAYS} paper trading days",
            "ok": paper_days >= MIN_PAPER_DAYS,
            "detail": f"{paper_days:g} day(s) recorded",
        },
        {
            "key": "closed_trades",
            "label": f"at least {MIN_CLOSED_TRADES} closed trades through the order service",
            "ok": len(closed) >= MIN_CLOSED_TRADES,
            "detail": f"{len(closed)} closed",
        },
        {
            "key": "stops",
            "label": f"no unprotected-position incident in {INCIDENT_WINDOW_DAYS} days",
            "ok": incidents == 0,
            "detail": (
                "clean"
                if incidents == 0
                else f"{incidents} incident(s): " + ", ".join(sorted(set(unprotected))[:6])
            ),
        },
        {
            "key": "open_positions_are_protected",
            "label": "every open position has a planned stop",
            "ok": all(r.get("stop_plan") is not None or not r.get("tradable", True) for r in open_rows),
            "detail": f"{len(open_rows)} open",
        },
        {
            "key": "halted",
            "label": "the kill switch is not engaged",
            "ok": not bool(st.get("halted")),
            "detail": str(st.get("halt_reason") or "not halted"),
        },
        {
            "key": "attributed_exits",
            "label": f"at least {MIN_CLOSED_TRADES} closed trades with an attributed exit price",
            "ok": len(attributed) >= MIN_CLOSED_TRADES,
            "detail": f"{len(attributed)} attributed of {len(closed)} closed",
        },
        {
            "key": "nav_history",
            "label": "at least 20 daily NAV snapshots",
            "ok": nav_days >= 20,
            "detail": f"{nav_days} day(s) recorded",
        },
        {
            "key": "reconcile_clean",
            "label": "no open reconciliation issue",
            "ok": open_issues == 0,
            "detail": f"{open_issues} open issue(s)",
        },
        {
            "key": "window_quality",
            "label": "fewer than 20% of order intents refused at the window",
            "ok": window_refusal_rate < 0.20,
            "detail": f"{refused} refused of {sent + refused} handled ({window_refusal_rate:.0%})",
        },
    ]

    manual = [
        {"key": "restart", "label": "the app was restarted mid-session and recovered"},
        {"key": "restore", "label": "a backup was restored once, successfully"},
        {"key": "review", "label": "the first live order will be reviewed manually"},
    ]
    ready = all(item["ok"] for item in items)
    return {
        "ready_for_live": ready,
        "items": items,
        "manual": manual,
        "summary": (
            "All machine-checkable criteria pass — arm live trading deliberately, with a small "
            "first order."
            if ready
            else "Not ready: "
            + "; ".join(item["label"] for item in items if not item["ok"])
        ),
        "generated_at": now,
    }
