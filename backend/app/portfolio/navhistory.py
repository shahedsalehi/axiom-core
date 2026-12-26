"""Daily household NAV history and drawdown (review #2 Q1-6).

Without a daily series there is no drawdown, no performance and no Active-vs-Core scoreboard: the
three questions that decide whether any of this is worth doing. This is a small append-only table
(`nav_history`, v26) written by the 16:15 `eod_snapshot` task.

`drawdown_pct` is measured from the highest household NAV on record — the same basis the policy's
`drawdown_halt_pct` talks about.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import date
from typing import Any

log = logging.getLogger("axiom.portfolio.navhistory")


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _conn():
    from ..core import db

    return db.connect_ready()


def record(
    household_nav: float,
    *,
    tradable_equity: float | None = None,
    by_bucket: dict | None = None,
    benchmark_close: float | None = None,
    fx: float | None = None,
    notes: str = "",
    owner: str = "",
    on: str | None = None,
) -> dict:
    """Upsert today's NAV snapshot (idempotent: re-running the job does not duplicate a day)."""
    day = on or date.today().isoformat()
    with _conn() as conn:
        conn.execute(
            "INSERT INTO nav_history (owner_user, date, household_nav, tradable_equity, by_bucket, "
            "benchmark_close, fx, notes) VALUES (:o, :d, :nav, :eq, :b, :bc, :fx, :n) "
            "ON CONFLICT(owner_user, date) DO UPDATE SET household_nav = :nav, "
            "tradable_equity = :eq, by_bucket = :b, benchmark_close = :bc, fx = :fx, notes = :n",
            {
                "o": owner or "",
                "d": day,
                "nav": float(household_nav or 0.0),
                "eq": tradable_equity,
                "b": json.dumps(by_bucket or {}, sort_keys=True),
                "bc": benchmark_close,
                "fx": fx,
                "n": str(notes or "")[:500],
            },
        )
    return {"date": day, "household_nav": float(household_nav or 0.0)}


def history(*, owner: str = "", days: int = 400, through: date | None = None) -> list[dict]:
    from datetime import timedelta

    cutoff = ((through or date.today()) - timedelta(days=max(1, int(days)))).isoformat()
    with _conn() as conn:
        rows = conn.execute(
            "SELECT h.*, f.household_flow, f.active_flow FROM nav_history AS h LEFT JOIN nav_cash_flows AS f "
            "ON f.owner_user = h.owner_user AND f.date = h.date "
            "WHERE h.owner_user = :o AND h.date >= :cut AND (:through = '' OR h.date <= :through) ORDER BY h.date",
            {"o": owner or "", "cut": cutoff, "through": through.isoformat() if through else ""},
        ).fetchall()
    out = []
    for row in rows:
        item = {key: row[key] for key in row.keys()}
        try:
            item["by_bucket"] = json.loads(item.get("by_bucket") or "{}")
        except Exception:  # noqa: BLE001
            item["by_bucket"] = {}
        out.append(item)
    return out


def record_flows(on: str, household_flow: float, active_flow: float, reference: str, *, owner: str = "") -> None:
    """Record reconciled net flows for the interval ending on this snapshot."""
    day = date.fromisoformat(on).isoformat()
    household = _f(household_flow)
    active = _f(active_flow)
    if household is None or active is None or not reference.strip():
        raise ValueError("Both finite flow amounts and a reconciliation reference are required.")
    with _conn() as conn:
        changed = conn.execute(
            "INSERT INTO nav_cash_flows (owner_user, date, household_flow, active_flow, reference, recorded_at) "
            "SELECT owner_user, date, :household, :active, :reference, :at FROM nav_history "
            "WHERE owner_user = :owner AND date = :date "
            "ON CONFLICT (owner_user, date) DO UPDATE SET household_flow = excluded.household_flow, "
            "active_flow = excluded.active_flow, reference = excluded.reference, recorded_at = excluded.recorded_at",
            {"household": household, "active": active, "reference": reference.strip()[:500],
             "at": time.time(), "owner": owner or "", "date": day},
        )
        if not changed.rowcount:
            raise ValueError("No existing NAV snapshot for that date.")


def drawdown_pct(owner: str = "", current_nav: float | None = None) -> float | None:
    """Percent below the highest household NAV on record (positive number)."""
    rows = history(owner=owner)
    values = [f for f in (_f(r.get("household_nav")) for r in rows) if f]
    if current_nav is not None:
        values.append(float(current_nav))
    if not values:
        return None
    peak = max(values)
    if peak <= 0:
        return None
    return round(max(0.0, (peak - (float(current_nav) if current_nav is not None else values[-1])) / peak * 100.0), 3)


def summary(*, owner: str = "", days: int = 400) -> dict:
    rows = history(owner=owner, days=days)
    if not rows:
        return {"days": 0, "note": "no NAV history yet — the 16:15 snapshot fills this in"}
    first = _f(rows[0].get("household_nav")) or 0.0
    last = _f(rows[-1].get("household_nav")) or 0.0
    return {
        "days": len(rows),
        "start": rows[0]["date"],
        "end": rows[-1]["date"],
        "start_nav": first,
        "latest_nav": last,
        "return_pct": round((last / first - 1) * 100.0, 3) if first else None,
        "peak_nav": max(_f(r.get("household_nav")) or 0.0 for r in rows),
        "drawdown_pct": drawdown_pct(owner),
        "generated_at": time.time(),
    }
