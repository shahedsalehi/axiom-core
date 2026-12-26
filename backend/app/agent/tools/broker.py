"""Alpaca paper-execution tools.

Split out of what was a single 63 KB ``tools.py`` (feature #96 follow-up). The registry, the JSON
schemas and dispatch live in :mod:`app.agent.tools._registry`; this module holds only handlers,
which is why it is scannable. Bodies are unchanged, and ``tests/test_tools_split.py`` pins the
registry against a recorded baseline so a dropped or reordered tool fails the build.

**Mode:** every handler resolves the account mode from the policy (review #2 Q0-7). Reads are
allowed on the configured account; writes additionally require live enable + arm, so a chat cannot
move real money by surprise after graduation.
"""

from __future__ import annotations

from ._base import _as_list, _clean, _first, _live_block, _policy_client

#: Statuses that mean an order (or a bracket child) is still live. ``held`` is a bracket's
#: protective leg while the parent is filled; it is not in ``status="open"``.
_ACTIVE_ORDER_STATUSES = {"new", "accepted", "pending_new", "partially_filled", "held"}


def _orders_with_protection(client, status: str, limit: int) -> list[dict]:
    """Orders for display, including a filled bracket's held stop/target legs.

    ``GET /v2/orders?status=open`` returns the working take-profit leg but not the held stop:
    the stop is a child of a filled parent. The model then reads "no stop" and may try to place
    a second one. Merge the active child legs from the recent history for an open-orders view.
    """
    rows = client.orders(status=status, limit=limit, nested=True) or []
    if status != "open":
        return rows
    try:
        history = client.orders(status="all", limit=500, nested=True) or []
    except Exception:  # noqa: BLE001 — the open view is still useful without history
        history = []
    seen = {str(o.get("id") or "") for o in rows}
    for parent in history:
        for leg in parent.get("legs") or []:
            if str(leg.get("status") or "").lower() not in _ACTIVE_ORDER_STATUSES:
                continue
            oid = str(leg.get("id") or "")
            if oid and oid in seen:
                continue
            seen.add(oid)
            rows.append(
                {
                    **leg,
                    "symbol": leg.get("symbol") or parent.get("symbol"),
                    "parent_id": parent.get("id"),
                }
            )
    return rows


def t_alpaca_account(params: dict) -> dict:
    """Alpaca account summary for the configured mode (paper unless the policy says live)."""
    from ...data.alpaca import AlpacaError

    client, _mode = _policy_client()
    try:
        return _clean(client.account())
    except AlpacaError as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_alpaca_positions(params: dict) -> dict:
    from ...data.alpaca import AlpacaError

    client, _mode = _policy_client()
    try:
        return {"positions": _clean(client.positions())}
    except AlpacaError as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_alpaca_orders(params: dict) -> dict:
    from ...data.alpaca import AlpacaError

    client, _mode = _policy_client()
    status = str(_first(params, "status", default="all"))
    limit = int(_first(params, "limit", default=50))
    try:
        return {"orders": _clean(_orders_with_protection(client, status, limit))}
    except AlpacaError as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_alpaca_place_order(params: dict) -> dict:
    """Place a policy-sized entry through the one OMS dispatch path.

    This tool used to call ``client.place_order`` directly, which was a second, unaudited order
    path: no risk budget, no policy check, no ledger row, no idempotency key, no arm gate. It now
    maps the request onto an idea and calls :func:`app.execution.oms.submit`, so sizing comes from
    the risk budget and every check applies. ``qty`` is accepted for compatibility and ignored.
    A sell must name a ledger position through ``alpaca_execute_ideas`` (action ``close``/``trim``)
    so it cannot liquidate a symbol-wide position behind the ledger's back.
    """
    from ...data.alpaca import AlpacaError
    from ...execution.oms import submit

    client, mode = _policy_client()
    blocked = _live_block(mode)
    if blocked:
        return {"error": blocked}
    symbol = str(_first(params, "symbol", default="")).upper()
    if not symbol:
        return {"error": "a 'symbol' is required."}
    side = str(_first(params, "side", default="buy")).lower()
    if side not in ("buy", "long"):
        return {
            "error": (
                "this tool only opens long positions; use alpaca_execute_ideas with "
                "action='close' or 'trim' and the ledger_id for an exit"
            )
        }
    stop = _first(params, "stop_loss") or _first(params, "stop_price")
    target = _first(params, "take_profit")
    entry = _first(params, "limit_price")
    idea = {
        "symbol": symbol,
        "side": "long",
        "instrument": "stock",
        "entry": entry,
        "stop": stop,
        "target": target,
        "setup_type": "agent_order",
        "thesis": "alpaca_place_order tool",
        "invalidation": f"stop at {stop}" if stop else "no stop supplied",
        "horizon_days": 10,
    }
    try:
        return _clean(
            submit(
                idea,
                client=client,
                account_mode=mode,
                actor="agent",
                reason="alpaca_place_order tool",
                dry_run=bool(_first(params, "dry_run", default=False)),
            )
        )
    except (AlpacaError, ValueError) as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_alpaca_close_position(params: dict) -> dict:
    """Close one ledger position through the OMS (never the symbol-wide broker endpoint)."""
    from ...data.alpaca import AlpacaError
    from ...execution.oms import close_position
    from ...portfolio.ledger import ledger_store

    client, mode = _policy_client()
    blocked = _live_block(mode)
    if blocked:
        return {"error": blocked}
    symbol = str(_first(params, "symbol", default="")).upper()
    if not symbol:
        return {"error": "a 'symbol' is required."}
    store = ledger_store()
    row = next(
        (
            r
            for r in store.list(status="open", limit=1000)
            if str(r.get("symbol") or "").upper() == symbol
            and str(r.get("account_mode") or "paper") == mode
            and r.get("tradable", True)
        ),
        None,
    )
    if row is None:
        return {
            "error": (
                f"no open tradable ledger row for {symbol} in {mode}; use alpaca_execute_ideas "
                "with action='close' and a ledger_id, or close an imported holding at its broker"
            )
        }
    try:
        return _clean(
            close_position(
                row["id"],
                client=client,
                ledger=store,
                reason="alpaca_close_position tool",
                account_mode=mode,
            )
        )
    except AlpacaError as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_alpaca_execute_ideas(params: dict) -> dict:
    """Convert trade ideas into orders through the dispatch path (verdicts are not buys)."""
    from ...data.alpaca import AlpacaError
    from ...execution.oms import execute_idea

    client, mode = _policy_client()
    blocked = _live_block(mode)
    if blocked:
        return {"error": blocked}
    ideas = _as_list(params.get("ideas"), [])
    if not ideas:
        return {"error": "provide 'ideas' (list of {symbol, side, entry, stop, target, size})."}
    dry_run = bool(_first(params, "dry_run", default=True))
    results = []
    try:
        for idea in ideas:
            results.append(
                execute_idea(
                    dict(idea),
                    client=client,
                    account_mode=mode,
                    dry_run=dry_run,
                    actor="agent",
                    reason="execute_ideas tool",
                    queue_if_closed=True,
                )
            )
        return {"orders": _clean(results), "mode": mode, "dry_run": dry_run}
    except (AlpacaError, ValueError) as exc:  # noqa: BLE001
        return {"error": str(exc)}
