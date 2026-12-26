"""Trade-journal tools.

Split out of what was a single 63 KB ``tools.py`` (feature #96 follow-up). The
registry, the JSON schemas and dispatch live in :mod:`app.agent.tools._registry`;
this module holds only handlers, which is why it is scannable. Bodies are
unchanged, and ``tests/test_tools_split.py`` pins the registry against a
recorded baseline so a dropped or reordered tool fails the build.
"""

from __future__ import annotations

from ._base import _first


def t_journal_stats(params: dict) -> dict:
    """Stats of the user's actual trade journal (#6): win rate, profit factor,
    avg R, by-setup breakdown. Grounds recommendations in real P&L."""
    from ...agent.journal import trade_journal

    try:
        s = trade_journal().stats()
        if not s.get("n"):
            return {"n": 0, "note": "Trade journal is empty — log trades on the Journal page."}
        return {
            "n": s["n"], "net_pnl": s["net_pnl"], "win_rate": s["win_rate"],
            "profit_factor": s["profit_factor"], "avg_r": s["avg_r"],
            "expectancy_per_trade": s["expectancy_per_trade"],
            "avg_win": s["avg_win"], "avg_loss": s["avg_loss"],
            "by_setup": s["by_setup"], "by_instrument": s["by_instrument"], "by_symbol": s["by_symbol"],
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_journal_entries(params: dict) -> dict:
    """Recent trade-journal entries (#6) so the agent can see what the user actually traded."""
    from ...agent.journal import trade_journal

    try:
        limit = int(_first(params, "limit", default=10))
        entries = trade_journal().list()[:limit]
        return {"count": len(entries), "entries": entries}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
