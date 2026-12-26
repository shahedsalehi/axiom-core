"""The weekly review, deterministic first (review #2 Q4-3).

The Friday review used to be an LLM brief with the numbers buried in prose. The numbers are
computable, so they are computed and the model (when it runs) only adds interpretation:

* trades used against the budget, and the reasons for any over-budget approvals;
* P&L by bucket and setup, the R distribution, stop discipline;
* shadow-idea comparison (what you skipped);
* active vs core;
* the stance for next week.

This module returns `sections` (machine-readable) and `markdown` (the page/notification body).
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict

log = logging.getLogger("axiom.portfolio.weekly")


def _f(value):
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def build(*, owner: str = "", policy: dict | None = None) -> dict:
    from ..execution import intents
    from . import navhistory, scoreboard, shadow, setups

    pol = policy or {}
    now = time.time()
    week_ago = now - 7 * 86400

    ledger_rows: list[dict] = []
    try:
        from . import ledger as ledger_mod

        ledger_rows = ledger_mod.ledger_store().list(status="all", owner=owner or None, limit=2000)
    except Exception:  # noqa: BLE001
        ledger_rows = []
    closed_week = [
        r for r in ledger_rows if str(r.get("status")) == "closed" and float(r.get("closed_at") or 0) >= week_ago
    ]
    rs = [_f(r.get("r_multiple")) for r in closed_week]
    rs = [r for r in rs if r is not None]
    by_bucket: dict[str, list[float]] = defaultdict(list)
    by_setup: dict[str, list[float]] = defaultdict(list)
    for row in closed_week:
        r = _f(row.get("r_multiple"))
        if r is None:
            continue
        by_bucket[str(row.get("bucket") or "satellite")].append(r)
        by_setup[str(row.get("setup_type") or "unclassified")].append(r)

    def _summary(values: list[float]) -> dict:
        if not values:
            return {"n": 0, "avg_r": None, "wins": 0}
        return {
            "n": len(values),
            "avg_r": round(sum(values) / len(values), 3),
            "wins": sum(1 for v in values if v > 0),
        }

    pace_limit = int((pol.get("cadence") or {}).get("max_trades_per_week", 10))
    sent = refused = 0
    try:
        rows = intents.list(limit=500, owner=owner)
        sent = len([i for i in rows if str(i.get("status")) == "sent" and float(i.get("created_at") or 0) >= week_ago])
        refused = len([i for i in rows if str(i.get("status")) == "refused" and float(i.get("created_at") or 0) >= week_ago])
    except Exception:  # noqa: BLE001
        pass

    open_issues = 0
    try:
        from . import ledger as ledger_mod

        open_issues = len(ledger_mod.ledger_store().open_issues())
    except Exception:  # noqa: BLE001
        pass

    board = scoreboard.build(owner=owner, policy=pol)
    shadows = shadow.summary(owner=owner)
    nav = navhistory.summary(owner=owner)
    setup_board = setups.scorecard(_ledger(), owner=owner, days=90)

    sections = {
        "week": {
            "trades": len(closed_week),
            "budget": pace_limit,
            "over_budget": len(closed_week) > pace_limit,
            "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
            "wins": sum(1 for r in rs if r > 0),
            "n": len(rs),
            "by_bucket": {k: _summary(v) for k, v in by_bucket.items()},
            "by_setup": {k: _summary(v) for k, v in by_setup.items()},
        },
        "orders": {"sent": sent, "refused": refused, "refusal_rate": round(refused / (sent + refused), 3) if sent + refused else None},
        "discipline": {"open_reconcile_issues": open_issues},
        "scoreboard": board,
        "shadows": shadows,
        "nav": nav,
        "setups": {"demoted": setup_board.get("demoted") or [], "overall": setup_board.get("overall")},
        "generated_at": now,
    }
    return {"sections": sections, "markdown": _markdown(sections), "generated_at": now}


def _ledger():
    from . import ledger as ledger_mod

    return ledger_mod.ledger_store()


def _markdown(s: dict) -> str:
    w = s["week"]
    lines = ["## The week", ""]
    lines.append(
        f"- {w['trades']} trade(s) closed against a {w['budget']} budget"
        + (" — **over budget**" if w["over_budget"] else "")
    )
    if w["n"]:
        lines.append(f"- {w['wins']}/{w['n']} winners, average {w['avg_r']:+.2f}R")
    else:
        lines.append("- no closed trades this week")
    for bucket, row in sorted(w["by_bucket"].items()):
        lines.append(f"  - {bucket}: n={row['n']}, avg {row['avg_r']:+.2f}R" if row["n"] else f"  - {bucket}: n=0")
    for setup, row in sorted(w["by_setup"].items()):
        if row["n"]:
            lines.append(f"  - {setup}: n={row['n']}, avg {row['avg_r']:+.2f}R")

    lines += ["", "## Active vs core", ""]
    if s["scoreboard"].get("ready"):
        b = s["scoreboard"]
        household_return = b["household"]["return_pct"]
        benchmark_return = b["benchmark"]["return_pct"]
        household_label = f"{household_return:+.2f}%" if household_return is not None else "pending flow reconciliation"
        benchmark_label = f"{benchmark_return:+.2f}%" if benchmark_return is not None else "unavailable for the same dates"
        lines.append(
            "- household {h} vs {sym} {b} over {days} snapshot(s). Alpha {a}.".format(
                h=household_label,
                sym=b["benchmark"]["symbol"],
                b=benchmark_label,
                days=b["days"],
                a=("—" if b.get("alpha_pct") is None else f"{float(b['alpha_pct']):+.2f}%"),
            )
        )
        t = b.get("trades") or {}
        lines.append(
            f"- {t.get('n', 0)} closed trade(s), win rate {t.get('win_rate')}, avg {t.get('avg_r')}R, "
            f"profit factor {t.get('profit_factor')}, {t.get('per_week')} trades/week"
        )
    else:
        lines.append("- " + str(s["scoreboard"].get("note") or "no NAV history yet"))

    lines += ["", "## Shadows (ideas you did not take)", ""]
    sh = s["shadows"]
    lines.append(
        f"- {sh.get('evaluated', 0)} evaluated of {sh.get('n', 0)}; "
        f"avg {sh.get('avg_r')}R, win rate {sh.get('win_rate')}"
    )

    lines += ["", "## Discipline", ""]
    lines.append(f"- open reconciliation issues: {s['discipline']['open_reconcile_issues']}")
    if s["orders"].get("refusal_rate") is not None:
        lines.append(
            f"- order intents: {s['orders']['sent']} sent, {s['orders']['refused']} refused "
            f"({s['orders']['refusal_rate']:.0%})"
        )
    if s["setups"].get("demoted"):
        lines.append("- demoted setups: " + ", ".join(s["setups"]["demoted"]))
    lines.append("")
    lines.append(f"_Generated {time.strftime('%Y-%m-%d %H:%M', time.localtime(s['generated_at']))}._")
    return "\n".join(lines)
