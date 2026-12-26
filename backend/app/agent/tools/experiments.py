"""Experiment-ledger tools (feature #48).

Split out of what was a single 63 KB ``tools.py`` (feature #96 follow-up). The
registry, the JSON schemas and dispatch live in :mod:`app.agent.tools._registry`;
this module holds only handlers, which is why it is scannable. Bodies are
unchanged, and ``tests/test_tools_split.py`` pins the registry against a
recorded baseline so a dropped or reordered tool fails the build.
"""

from __future__ import annotations

from ._base import _first


def t_experiments(params: dict) -> dict:
    """List/best recorded experiments from the persistent store (#48)."""
    from ...agent.experiments import experiment_store

    try:
        from ...main import _date_to_ts

        store = experiment_store()
        src = _first(params, "source")
        if src not in ("agent", "user"):
            src = None
        start = _first(params, "start")
        end = _first(params, "end")
        from_ts = _date_to_ts(start) if start else None
        to_ts = _date_to_ts(end, day_end=True) if end else None
        if params.get("best"):
            return {"best": store.best(metric=str(_first(params, "metric", default="sharpe")), limit=int(_first(params, "limit", default=8)), source=src, from_ts=from_ts, to_ts=to_ts)}
        return {"experiments": store.list(symbol=_first(params, "symbol"), strategy=_first(params, "strategy"), source=src, limit=int(_first(params, "limit", default=20)), from_ts=from_ts, to_ts=to_ts)}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
