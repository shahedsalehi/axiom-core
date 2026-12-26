"""Platform surfaces a chat should be able to reach: the evaluation grid, the news archive,
and the simulator's fork history.

These exist as pages and CLI commands; the point of a tool is that the model can use them in
the same conversation as the research, without the user switching surfaces.
"""

from __future__ import annotations

from typing import Any

from ._base import _as_list, _first


def _owner() -> str:
    """The current session's memory bucket ("" when unscoped/auth off)."""
    try:
        from .control import _session_id
        from ...agent.store import session_store

        sid = _session_id()
        if not sid:
            return ""
        return str((session_store().get(sid) or {}).get("owner_user") or "")
    except Exception:  # noqa: BLE001 — scoping must not break a tool
        return ""


def t_run_eval(params: dict[str, Any]) -> dict[str, Any]:
    """Start a decision-level evaluation grid; returns immediately with a run id."""
    from ...agent.eval import MAX_CELLS, EvalConfig, build_cells, start_eval

    symbols = [s.strip().upper() for s in _as_list(params.get("symbols")) if s.strip()]
    if not symbols:
        symbol = str(_first(params, "symbol", default="") or "").strip().upper()
        symbols = [symbol] if symbol else []
    if not symbols:
        return {"ok": False, "error": "provide symbols (list or a single symbol)"}
    start = str(_first(params, "start", default="") or "").strip()[:10]
    end = str(_first(params, "end", default="") or "").strip()[:10]
    if not start or not end:
        return {"ok": False, "error": "start and end are required (YYYY-MM-DD)"}
    every = int(_first(params, "every_days", default=7) or 7)
    horizon = int(_first(params, "horizon_days", default=5) or 5)
    try:
        cells = build_cells(symbols, start, end, every)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not cells:
        return {"ok": False, "error": "The grid is empty. Include at least one weekday."}
    if len(cells) > MAX_CELLS:
        return {
            "ok": False,
            "error": f"{len(cells)} cells; the cap is {MAX_CELLS}. Widen every_days or shorten the range.",
        }
    config = EvalConfig(
        symbols=symbols,
        start=start,
        end=end,
        every_days=every,
        horizon_days=horizon,
        benchmark=str(_first(params, "benchmark", default="") or "").strip().upper(),
    )
    run_id = start_eval(config, owner=_owner())
    return {
        "ok": True,
        "run_id": run_id,
        "cells": len(cells),
        "status": "running",
        "note": f"{len(cells)} cells, about {len(cells) * 3} model calls. Poll eval_status.",
    }


def t_eval_status(params: dict[str, Any]) -> dict[str, Any]:
    """Read one evaluation grid, or the recent ones when no run_id is given."""
    from ...agent.eval import EvalStore

    store = EvalStore()
    scope = _owner()
    run_id = str(_first(params, "run_id", default="") or "").strip()
    if not run_id:
        return {
            "ok": True,
            "runs": store.runs(int(_first(params, "limit", default=10) or 10), scope=scope or None),
        }
    run = store.run(run_id)
    if run is None:
        return {"ok": False, "error": f"no such eval run: {run_id}"}
    from ...core.accounts import owner_visible

    if not owner_visible(run.get("owner_user"), scope):
        return {"ok": False, "error": f"no such eval run: {run_id}"}
    cells = store.cells(run_id)
    # The summary is the answer; cells are capped so a 60-cell grid does not flood a prompt.
    return {
        "ok": True,
        "run_id": run_id,
        "status": run.get("status"),
        "config": run.get("config") or {},
        "summary": run.get("summary") or {},
        "cells": cells[:40],
        "cells_total": len(cells),
        "note": "a grid is a sample: read the hit rate with its cell count",
    }


def t_search_news_archive(params: dict[str, Any]) -> dict[str, Any]:
    """Search the point-in-time news archive: what was published on or before ``as_of``."""
    from ...data.documents import document_store

    symbol = str(_first(params, "symbol", default="") or "").strip().upper()
    as_of = str(_first(params, "as_of", default="") or "").strip() or None
    limit = int(_first(params, "limit", default=20) or 20)
    store = document_store()
    rows = store.search(symbol=symbol, as_of=as_of, limit=limit)
    return {
        "ok": True,
        "as_of": as_of or "",
        "symbol": symbol,
        "count": len(rows),
        "archived_total": store.count(as_of=as_of),
        "documents": [
            {
                "published_at": row.get("published_ts") or row.get("published_at", ""),
                "source": row.get("source", ""),
                "symbol": row.get("symbol", ""),
                "title": row.get("title", ""),
                "summary": row.get("summary", ""),
                "url": row.get("url", ""),
            }
            for row in rows
        ],
        "note": (
            "The archive only holds what was fetched while it existed; an empty result means "
            "unknown for that date, not 'no news happened'."
        ),
    }


def t_backfill_news_archive(params: dict[str, Any]) -> dict[str, Any]:
    """Start (or report) the archive backfill from Finnhub company-news."""
    from ...data import backfill as backfill_mod

    with_state = backfill_mod.status()
    if with_state.get("running"):
        return {"ok": True, **with_state, "note": "a backfill is already running"}
    symbols = [s.strip().upper() for s in _as_list(params.get("symbols")) if s.strip()]
    if not symbols:
        symbol = str(_first(params, "symbol", default="") or "").strip().upper()
        symbols = [symbol] if symbol else []
    if not symbols:
        # No symbols and nothing running: report the last run (or the empty state).
        return {"ok": True, **with_state, "note": "no symbols given; this is the last run's state"}
    start = str(_first(params, "start", default="") or "").strip()[:10]
    end = str(_first(params, "end", default="") or "").strip()[:10]
    state = backfill_mod.start_backfill(
        symbols,
        start,
        end,
        chunk_days=int(_first(params, "chunk_days", default=90) or 90),
        yahoo_fallback=bool(_first(params, "yahoo_fallback", default=True)),
    )
    return {
        "ok": True,
        **state,
        "note": (
            "Paced at about one call per second (Finnhub free tier); poll backfill_news_archive "
            "with no symbols to watch progress. Symbols Finnhub refuses (TSX on the free tier) "
            "fall back to Yahoo headline RSS (then Google News), which can only cover the present forward."
        ),
    }


def t_list_econ_forks(params: dict[str, Any]) -> dict[str, Any]:
    """The simulator's stored scenario forks (metadata only)."""
    from ...econ.store import current_store

    limit = int(_first(params, "limit", default=20) or 20)
    session_id = str(_first(params, "session_id", default="") or "").strip()
    return {
        "ok": True,
        "forks": current_store().list_forks(limit=limit, session_id=session_id),
        "note": "use compare_scenarios for a full result; forks are metadata only.",
    }


__all__ = [
    "t_backfill_news_archive",
    "t_eval_status",
    "t_list_econ_forks",
    "t_run_eval",
    "t_search_news_archive",
]
