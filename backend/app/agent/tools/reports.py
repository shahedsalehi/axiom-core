"""Tools for Axiom's pre-built reports: start the real thing, don't improvise one.

THE BUG THESE FIX. Ask the chat to "run the morning brief" and the model used to write its own
brief from primitive tools -- quotes, news, a backtest -- because no tool existed for the product's
morning brief. The answer looked plausible and was not the morning brief: no `kind="morning"`
session, nothing on the Plans page, no scheduled re-run. A user noticed, correctly, that it "ran its
own created brief or something".

Each tool delegates to `agent/reports.start_report`, which calls the SAME handler the button calls.
So the tool cannot drift from the feature, and "run the morning brief" from the chat produces
exactly what pressing the button produces.

RESPONSE SHAPE. Every one returns `session_id`, `status` and `where_to_watch`, because the report
runs in the background: the honest answer is "started, watch it here", not a fabricated summary of
a brief that has not been written yet.
"""

from __future__ import annotations

from typing import Any

from ._base import _clean

__all__ = [
    "t_report_status",
    "t_run_crypto_brief",
    "t_run_desk",
    "t_run_economy_report",
    "t_run_morning_brief",
    "t_run_portfolio_review",
    "t_run_stock_research",
    "t_run_weekly_brief",
]


def _start(kind: str, params: dict | None) -> dict[str, Any]:
    from ...agent.reports import start_report

    body: dict[str, Any] = {}
    params = params or {}
    watchlist = params.get("watchlist")
    if isinstance(watchlist, list) and watchlist:
        body["watchlist"] = [str(s).strip().upper() for s in watchlist if str(s).strip()]
    strategies = params.get("strategies")
    if isinstance(strategies, list) and strategies:
        body["strategies"] = [str(s).strip() for s in strategies if str(s).strip()]
    if params.get("schedule_hours") is not None:
        body["schedule_hours"] = params.get("schedule_hours")
    if params.get("top") is not None:
        body["top"] = params.get("top")
    # A stock report is addressed to one symbol and one question; other reports ignore these.
    if str(params.get("symbol") or "").strip():
        body["symbol"] = str(params["symbol"]).strip().upper()
    if str(params.get("question") or "").strip():
        body["question"] = str(params["question"]).strip()
    return _clean(start_report(kind, body))


def t_run_morning_brief(params: dict) -> dict:
    """Start the PRE-BUILT morning brief (the same one the button runs).

    Use this when asked to "run the morning brief" rather than writing a brief yourself: this
    creates a `kind=morning` session, runs the real agent against a live market snapshot, and
    publishes the resulting trade plan to the Plans page.
    """
    return _start("morning", params)


def t_run_weekly_brief(params: dict) -> dict:
    """Start the PRE-BUILT weekly research brief."""
    return _start("weekly", params)


def t_run_portfolio_review(params: dict) -> dict:
    """Start the PRE-BUILT portfolio review against the paper book."""
    return _start("portfolio_review", params)


def t_run_crypto_brief(params: dict) -> dict:
    """Start the PRE-BUILT crypto brief."""
    return _start("crypto", params)


def t_run_desk(params: dict) -> dict:
    """Start the daily DESK RUN (exit verdicts + 0-3 funnel candidates).

    Use this when asked "what should I do today", "run the desk", "review my positions and give
    me ideas". It is the pre-built swing deliverable: it reads the ledger, the monitor flags and
    the deterministic candidate list, and publishes a plan. Do not improvise it from primitives.
    """
    return _start("desk", params)


def t_run_stock_research(params: dict) -> dict:
    """Start the PRE-BUILT single-stock/event research report.

    Use this when asked to research one stock or explain a specific move ("why did GOOGL fall,
    is it a buy?"). It creates a `kind="stock"` session, pre-fetches the quote, technicals,
    company news and earnings, runs the full evidence protocol, and publishes a 0-1 idea plan
    to Plans. Do not improvise a one-stock report from primitives when this exists.
    """
    return _start("stock", params)


def t_run_economy_report(params: dict) -> dict:
    """Start Axiom's PRE-BUILT economy report (the same one the Economy page runs).

    The report is its own bounded investigation over the economic simulator's five tools, so
    it takes a minute or two; this starts it in the background and returns the session id.
    Use it whenever asked for "the economy report" / "the simulator report". Do **not**
    improvise one from the econ primitives, and do **not** re-run an existing economy
    session — that runs the research agent over it and overwrites the report.
    """
    from ...agent.reports import start_report

    params = dict(params or {})
    body: dict[str, Any] = {}
    focus = str(params.get("focus") or "").strip()
    if focus:
        body["focus"] = focus
    if params.get("max_tool_calls") is not None:
        body["max_tool_calls"] = params.get("max_tool_calls")
    # Deliberately not `_start()`: that helper forwards the four briefs' options
    # (watchlist/strategies/top), none of which an economy report takes.
    return _clean(start_report("economy", body))


def t_report_status(params: dict) -> dict:
    """Check a started report: status, tool-call count, plan id, and a preview of the report.

    Reports run in the background, so this is how you answer "is it done yet?" and read back what
    it produced without re-running it.
    """
    from ...agent.reports import report_status

    return _clean(report_status(str((params or {}).get("session_id") or "")))
