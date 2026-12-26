"""Broker registry + aggregation (feature #27).

Fan-out helpers run every adapter behind a try/except — the never-raise
contract is enforced HERE even if an adapter is buggy — so one failing source
never blocks the rest of the dashboard.
"""

from __future__ import annotations

import os

from .base import BrokerAdapter, _created_key, _num, normalize_order, normalize_position

DEMO_ENV = "AX_DEMO_BROKER"


def _demo_enabled() -> bool:
    """Demo CSV adapter is opt-in only — never pollutes aggregates unless
    explicitly requested via ``AX_DEMO_BROKER=1`` (or an ``include_demo``
    argument)."""
    return os.environ.get(DEMO_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def _adapters_from(
    adapters: list[BrokerAdapter] | None,
    paper: bool | None = None,
    include_demo: bool | None = None,
) -> list[BrokerAdapter]:
    """Resolve the adapter list: explicit list wins, otherwise build the
    standard set (Alpaca live + paper, filtered by ``paper``). The
    credential-free CSV demo adapter is included ONLY when explicitly
    requested (``include_demo`` or AX_DEMO_BROKER=1). Construction of each
    adapter is guarded — a broken one (e.g. corrupt config) is skipped, never
    raised."""
    if adapters is not None:
        return list(adapters)
    from .alpaca import AlpacaBrokerAdapter
    from .extra import CsvBrokerAdapter

    if include_demo is None:
        include_demo = _demo_enabled()

    out: list[BrokerAdapter] = []
    if paper is not False:
        try:
            out.append(AlpacaBrokerAdapter(paper=True))
        except Exception:  # noqa: BLE001 — skip broken adapter, never raise
            pass
    if paper is not True:
        try:
            out.append(AlpacaBrokerAdapter(paper=False))
        except Exception:  # noqa: BLE001
            pass
    try:
        from .ibkr import IBKRBrokerAdapter

        ibkr = IBKRBrokerAdapter()
        if ibkr.configured:
            out.append(ibkr)
    except Exception:  # noqa: BLE001
        pass
    try:
        from .questrade import QuestradeBrokerAdapter

        qt = QuestradeBrokerAdapter()
        if qt.configured:
            out.append(qt)
    except Exception:  # noqa: BLE001
        pass
    if include_demo:
        try:
            out.append(CsvBrokerAdapter())
        except Exception:  # noqa: BLE001
            pass
    return out


def get_adapters(paper: bool | None = None, include_demo: bool | None = None) -> list[BrokerAdapter]:
    """All registered adapters: Alpaca live + paper (or filtered by
    ``paper``), plus the credential-free CSV demo adapter when explicitly
    requested via ``include_demo`` / AX_DEMO_BROKER=1."""
    return _adapters_from(None, paper=paper, include_demo=include_demo)


def list_brokers(
    adapters: list[BrokerAdapter] | None = None,
    paper: bool | None = None,
    include_demo: bool | None = None,
) -> list[dict]:
    """Probe every adapter and report {name, status: ok|empty|error, note}.
    Each probe is guarded — a failing adapter is reported, never thrown.
    ``empty`` is its own ok-ish status (informational note), not an error."""
    out: list[dict] = []
    for a in _adapters_from(adapters, paper=paper, include_demo=include_demo):
        note = ""
        status = "ok"
        if not getattr(a, "configured", True):
            status = "error"
            note = "not configured"
        else:
            try:
                acct = a.account()
                if not isinstance(acct, dict):
                    acct = {}
                if acct.get("status") == "empty":
                    status = "empty"
                    note = acct.get("note") or "no data yet"
                elif acct.get("status") == "error":
                    status = "error"
                    note = acct.get("note") or "unavailable"
            except Exception as exc:  # noqa: BLE001
                status = "error"
                note = f"probe failed: {exc}"
        out.append({"name": a.name, "status": status, "note": note})
    return out


def aggregate_positions(
    adapters: list[BrokerAdapter] | None = None,
    paper: bool | None = None,
    include_demo: bool | None = None,
) -> dict:
    """All open positions across brokers with market-value / unrealized-PL
    totals. One failing adapter yields nothing but empty rows from it."""
    rows: list[dict] = []
    for a in _adapters_from(adapters, paper=paper, include_demo=include_demo):
        try:
            for p in a.positions() or []:
                rows.append(normalize_position(p, broker=a.name))
        except Exception:  # noqa: BLE001
            continue
    mv = sum(p["market_value"] for p in rows if p["market_value"] is not None)
    pl = sum(p["unrealized_pl"] for p in rows if p["unrealized_pl"] is not None)
    return {
        "positions": rows,
        "totals": {
            "market_value": round(mv, 2),
            "unrealized_pl": round(pl, 2),
            "positions": len(rows),
        },
    }


def aggregate_orders(
    limit: int = 50,
    adapters: list[BrokerAdapter] | None = None,
    paper: bool | None = None,
    include_demo: bool | None = None,
) -> dict:
    """Recent orders across brokers, newest first, capped at ``limit``."""
    rows: list[dict] = []
    for a in _adapters_from(adapters, paper=paper, include_demo=include_demo):
        try:
            for o in a.orders(limit=limit) or []:
                rows.append(normalize_order(o, broker=a.name))
        except Exception:  # noqa: BLE001
            continue
    rows.sort(key=lambda o: _created_key(o.get("created")), reverse=True)
    rows = rows[:limit]
    return {"orders": rows, "count": len(rows)}


def aggregate_cash(
    adapters: list[BrokerAdapter] | None = None,
    paper: bool | None = None,
    include_demo: bool | None = None,
) -> dict:
    """Per-broker cash plus a summed total. The whole per-adapter block is
    guarded so a non-dict / unparseable cash result degrades to zero, never
    raises."""
    brokers: list[dict] = []
    total = 0.0
    for a in _adapters_from(adapters, paper=paper, include_demo=include_demo):
        try:
            c = a.cash()
            if not isinstance(c, dict):
                c = {}
            cash = _num(c.get("cash"))
            if cash is None:
                cash = 0.0
            total += cash
            brokers.append(
                {
                    "name": a.name,
                    "cash": round(cash, 2),
                    "currency": c.get("currency") or "USD",
                }
            )
        except Exception:  # noqa: BLE001
            brokers.append({"name": a.name, "cash": 0.0, "currency": "USD"})
    return {"brokers": brokers, "total": round(total, 2)}


def account_summary(
    adapters: list[BrokerAdapter] | None = None,
    paper: bool | None = None,
    include_demo: bool | None = None,
) -> dict:
    """Broker status probes + aggregated totals for the unified dashboard.
    Graceful when no adapters are available."""
    brokers = list_brokers(adapters, paper=paper, include_demo=include_demo)
    pos = aggregate_positions(adapters, paper=paper, include_demo=include_demo)
    ords = aggregate_orders(adapters=adapters, paper=paper, include_demo=include_demo)
    cash = aggregate_cash(adapters, paper=paper, include_demo=include_demo)
    totals = {
        "cash": cash["total"],
        "market_value": pos["totals"]["market_value"],
        "positions": pos["totals"]["positions"],
        "orders": ords["count"],
    }
    return {"brokers": brokers, "totals": totals}