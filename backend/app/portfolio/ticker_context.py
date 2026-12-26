"""Saved ticker decisions and catalyst notes for private review."""

from __future__ import annotations

import math
from datetime import date

from ..core.accounts import owner_visible


def _day(raw: object) -> str | None:
    try:
        return date.fromisoformat(str(raw or "")[:10]).isoformat()
    except ValueError:
        return None


def _text(raw: object, limit: int = 1000) -> str:
    return raw.strip()[:limit] if isinstance(raw, str) else ""


def _number(raw: object) -> float | None:
    try:
        value = float(raw)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _plan_events(plan: dict, symbol: str):
    from ..agent.store import make_idea_id

    for index, idea in enumerate(plan.get("trade_plan") or []):
        if not isinstance(idea, dict) or _text(idea.get("symbol")).upper() != symbol:
            continue
        screen = idea.get("screen_evidence")
        screen = screen if isinstance(screen, dict) else {}
        yield {
            "id": f"plan:{plan['id']}:{index}",
            "kind": "decision",
            "date": _day(plan.get("date")),
            "plan_id": plan["id"],
            "idea_id": _text(idea.get("idea_id")) or make_idea_id(plan.get("session_id") or plan["id"], index + 1),
            "session_id": _text(plan.get("session_id")),
            "plan_kind": _text(plan.get("kind")),
            "account_mode": _text(plan.get("account_mode")) or "paper",
            "source": _text(plan.get("title"), 200),
            "action": _text(idea.get("action")) or "open",
            "thesis": _text(idea.get("thesis")),
            "refusal": _text(idea.get("rejected_reason")),
            "invalidation": _text(screen.get("invalidation")),
            "bar_date": _day(screen.get("bar_date")),
            "setup": _text(screen.get("setup_type") or idea.get("setup_type")),
            "earnings_in_days": _number(screen.get("earnings_in_days")),
            "entry": _number(idea.get("entry")),
            "stop": _number(idea.get("new_stop")) if idea.get("new_stop") is not None else _number(idea.get("stop")),
            "target": _number(idea.get("target")),
        }


def ticker_context(symbol: str, *, owner: str, plan_id: str | None, idea_id: str | None) -> dict:
    """Use scoped saved evidence even when quotes or the broker are unavailable."""
    from ..agent.plan import plan_store
    from ..memo import memo_store

    store = plan_store()
    recent = store.list(limit=30, owner=owner)
    ids = [row["id"] for row in recent if row["kind"] in ("desk", "stock")]
    if plan_id:
        ids.insert(0, plan_id)
    decisions = []
    for pid in dict.fromkeys(ids):
        plan = store.get(pid)
        if plan and owner_visible(plan.get("owner_user"), owner):
            decisions.extend(_plan_events(plan, symbol))
    matches = [item for item in decisions if item["plan_id"] == plan_id and (not idea_id or item["idea_id"] == idea_id)]
    selected = matches[0] if len(matches) == 1 else None
    memos = [
        {"id": f"memo:{item['memo_id']}:{item['revision']}", "kind": "memo", "memo_id": item["memo_id"],
         "date": _day(item["saved_at"]), "saved_at": item["saved_at"],
         "revision": item["revision"], "baseline": item["baseline"],
         "status": _text(item.get("status")), "thesis": _text(item.get("thesis")),
         "catalysts": _text(item.get("catalysts"))}
        for item in memo_store().revisions(symbol, scope=owner)
    ]
    return {"symbol": symbol, "selected": selected, "events": sorted(
        [*decisions, *memos], key=lambda item: item["date"] or "", reverse=True,
    )[:30]}
