"""Alpaca broker endpoints, moved verbatim out of app/main.py (wave W7-A).

Contract freeze: paths, request/response shapes and status codes here are
byte-identical to the pre-module monolith (frontend + tests depend on them).
Covers the /api/alpaca family (17 routes):

    GET/PUT  /api/alpaca/config
    GET      /api/alpaca/status
    GET      /api/alpaca/account
    GET      /api/alpaca/positions
    GET      /api/alpaca/orders
    GET      /api/alpaca/clock
    GET      /api/alpaca/quote/{symbol}
    GET      /api/alpaca/orders/{order_id}
    PATCH    /api/alpaca/orders/{order_id}
    GET      /api/alpaca/portfolio-history
    POST     /api/alpaca/orders
    DELETE   /api/alpaca/orders/{order_id}
    POST     /api/alpaca/close-all
    DELETE   /api/alpaca/positions/{symbol}
    POST     /api/alpaca/execute-plan
    POST     /api/alpaca/buy-morning-brief

Domain logic lives in ``app.data.alpaca`` and ``app.data.fetcher`` and is
imported rather than copied. Shared state/helpers that stayed in the monolith
(``agent_cfg``, ``_alpaca_client``, ``_alpaca_errors``, ``_ideas_from_source``
in ``app/main.py``) are imported lazily inside handlers to avoid circular
imports; everything else imports at module level.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Query, Request

router = APIRouter(prefix="/api")


def _require_admin(request: Request) -> None:
    """Order-changing routes are the account owner's, not every signed-in member's."""
    from ...main import _admin_gate

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(
            status_code=getattr(gate, "status_code", 403),
            detail="Administrator access is required to change broker orders.",
        )

# Contract freeze: every (method, path) this module serves, exactly as they
# existed in app/main.py before the W7-A migration. tests/test_alpaca_module.py
# asserts the live router matches this list 1:1.
ROUTE_INVENTORY: list[tuple[str, str]] = [
    ("GET", "/api/alpaca/config"),
    ("PUT", "/api/alpaca/config"),
    ("GET", "/api/alpaca/status"),
    ("GET", "/api/alpaca/account"),
    ("GET", "/api/alpaca/positions"),
    ("GET", "/api/alpaca/orders"),
    ("GET", "/api/alpaca/clock"),
    ("GET", "/api/alpaca/quote/{symbol}"),
    ("GET", "/api/alpaca/orders/{order_id}"),
    ("PATCH", "/api/alpaca/orders/{order_id}"),
    ("GET", "/api/alpaca/portfolio-history"),
    ("POST", "/api/alpaca/orders"),
    ("DELETE", "/api/alpaca/orders/{order_id}"),
    ("POST", "/api/alpaca/close-all"),
    ("DELETE", "/api/alpaca/positions/{symbol}"),
    ("POST", "/api/alpaca/execute-plan"),
    ("POST", "/api/alpaca/buy-morning-brief"),
]


def _live_gate(paper: bool | None) -> None:
    """Refuse a LIVE order path unless live trading has been explicitly enabled.

    ``paper=False`` used to be one query parameter away on every mutating route. Until the
    arming ritual (P4-2) exists there is no safe way to reach the live account from here, so
    the default is a 403 rather than a real-money order.
    """
    if paper is False:
        from ...execution import state as exec_state
        from ...main import agent_cfg

        if not agent_cfg.alpaca_live_enabled():
            raise HTTPException(
                status_code=403,
                detail=(
                    "Live trading is disabled. Enable alpaca_live_enabled in Settings -> Alpaca "
                    "only after the paper graduation checklist is green (plan P4)."
                ),
            )
        armed, why = exec_state.armed("")
        if not armed:
            raise HTTPException(status_code=403, detail=f"Live trading is not armed: {why}")


@router.get("/alpaca/config")
def api_alpaca_config():
    """Alpaca config flags from agent settings (never the raw keys).

    Returns per-mode `*_set` flags because paper and live use different credentials (P4-1):
    `{paper, auto_execute, live_enabled, api_key_set, secret_key_set, paper_key_set,
    paper_secret_set, live_key_set, live_secret_set}`. `api_key_set` stays as the paper alias it
    has always meant."""
    from ...main import agent_cfg

    return {
        "paper": agent_cfg.alpaca_paper(),
        "auto_execute": agent_cfg.alpaca_auto_execute(),
        "live_enabled": agent_cfg.alpaca_live_enabled(),
        "api_key_set": bool(agent_cfg.alpaca_key_for(True)),
        "secret_key_set": bool(agent_cfg.alpaca_secret_for(True)),
        "paper_key_set": bool(agent_cfg.alpaca_key_for(True)),
        "paper_secret_set": bool(agent_cfg.alpaca_secret_for(True)),
        "live_key_set": bool(agent_cfg.alpaca_key_for(False)),
        "live_secret_set": bool(agent_cfg.alpaca_secret_for(False)),
    }


@router.put("/alpaca/config")
def api_alpaca_config_put(payload: dict, request: Request):
    """Update Alpaca credentials and mode flags in agent config.

    Body `{paper_api_key?, paper_secret_key?, live_api_key?, live_secret_key?, paper?,
    auto_execute?, live_enabled?, clear_keys?}`. The legacy `api_key`/`secret_key` names map to
    the **paper** pair. An empty or absent key keeps the stored value (the settings form blanks
    its inputs after a save, and a following toggle used to send "" with it, which
    `_stored_or_cleared` reads as "clear", section 2.9). `clear_keys` may be true (both), "paper"
    or "live".

    Admin-only: this is where the live-trading flag and both credential pairs are set.
    """
    from ...main import _admin_gate, agent_cfg

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may change Alpaca credentials.")

    patch: dict = {}
    if "paper" in payload:
        patch["alpaca_paper"] = bool(payload.get("paper"))
    if "auto_execute" in payload:
        patch["alpaca_auto_execute"] = bool(payload.get("auto_execute"))
    if "live_enabled" in payload:
        patch["alpaca_live_enabled"] = bool(payload.get("live_enabled"))

    clear = payload.get("clear_keys")
    if clear:
        targets = ["paper", "live"] if clear is True else [str(clear).lower()]
        for mode in targets:
            if mode == "paper":
                patch["alpaca_paper_key"] = ""
                patch["alpaca_paper_secret"] = ""
                patch["alpaca_api_key"] = ""
                patch["alpaca_secret_key"] = ""
            elif mode == "live":
                patch["alpaca_live_key"] = ""
                patch["alpaca_live_secret"] = ""
    else:
        pairs = (
            ("paper_api_key", "alpaca_paper_key"),
            ("paper_secret_key", "alpaca_paper_secret"),
            ("live_api_key", "alpaca_live_key"),
            ("live_secret_key", "alpaca_live_secret"),
            # Legacy names: always the paper account.
            ("api_key", "alpaca_paper_key"),
            ("secret_key", "alpaca_paper_secret"),
        )
        for field, key in pairs:
            value = str(payload.get(field) or "").strip()
            if value:
                patch[key] = value

    if patch:
        agent_cfg.update(patch)
    # `update()` returns the *public* config view, which deliberately never echoes the Alpaca
    # keys — so read the flags back off the config object. (The old handler read them from the
    # public dict and therefore always answered api_key_set: false after a save.)
    return {
        "paper": agent_cfg.alpaca_paper(),
        "auto_execute": agent_cfg.alpaca_auto_execute(),
        "live_enabled": agent_cfg.alpaca_live_enabled(),
        "api_key_set": bool(agent_cfg.alpaca_key_for(True)),
        "secret_key_set": bool(agent_cfg.alpaca_secret_for(True)),
        "paper_key_set": bool(agent_cfg.alpaca_key_for(True)),
        "paper_secret_set": bool(agent_cfg.alpaca_secret_for(True)),
        "live_key_set": bool(agent_cfg.alpaca_key_for(False)),
        "live_secret_set": bool(agent_cfg.alpaca_secret_for(False)),
    }


@router.get("/alpaca/status")
def api_alpaca_status(paper: bool | None = Query(None)):
    """Alpaca connectivity probe: config state plus account and market clock.
    `paper` overrides the configured mode. Keys: configured, paper, base_url,
    account, clock — or error when the configured account is unreachable."""
    from ...main import _alpaca_client

    client = _alpaca_client(paper)
    out = {
        "configured": client.configured,
        "paper": client.paper,
        "base_url": client.base if client.configured else "",
    }
    if client.configured:
        try:
            out["account"] = client.account()
            out["clock"] = client.clock()
        except Exception as exc:  # noqa: BLE001
            out["error"] = str(exc)
    return out


@router.get("/alpaca/account")
def api_alpaca_account(paper: bool | None = Query(None), request: Request = None):  # type: ignore[assignment]
    """Alpaca account summary for the paper or live account.
    Keys: account_number, status, currency, equity, cash, portfolio_value,
    long/short_market_value, buying_power, maintenance_margin, last_equity."""
    from ...main import _alpaca_client, _alpaca_errors, require_admin

    require_admin(request, "Administrator access is required to view broker account details.")
    try:
        return _alpaca_client(paper).account()
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc


@router.get("/alpaca/positions")
def api_alpaca_positions(paper: bool | None = Query(None), request: Request = None):  # type: ignore[assignment]
    """Open Alpaca positions with live mark and P&L.
    Returns {positions: [{symbol, qty, avg_entry_price, current_price,
    market_value, unrealized_pl, unrealized_plpc, day_pnl, cost_basis, side}]}."""
    from ...main import _alpaca_client, _alpaca_errors, require_admin

    require_admin(request, "Administrator access is required to view broker positions.")
    try:
        return {"positions": _alpaca_client(paper).positions()}
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc


@router.get("/alpaca/orders")
def api_alpaca_orders(
    status: str = Query("all"),
    limit: int = Query(50, ge=1, le=500),
    symbol: str = "",
    paper: bool | None = Query(None),
    request: Request = None,  # type: ignore[assignment]
):
    """Alpaca orders filtered by status, limit and optional symbol.
    Returns {orders: [{id, symbol, qty, filled_qty, side, type, order_class,
    limit_price, stop_price, status, time_in_force, filled_avg_price, timestamps}]}."""
    from ...main import _alpaca_client, _alpaca_errors, require_admin

    require_admin(request, "Administrator access is required to view broker orders.")
    try:
        return {"orders": _alpaca_client(paper).orders(status=status, limit=limit, symbol=symbol)}
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc


@router.get("/alpaca/clock")
def api_alpaca_clock(paper: bool | None = Query(None)):
    """Alpaca market clock: open flag plus next open/close timestamps."""
    from ...main import _alpaca_client, _alpaca_errors

    try:
        return _alpaca_client(paper).clock()
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc


@router.get("/alpaca/quote/{symbol}")
def api_alpaca_quote(symbol: str, paper: bool | None = Query(None)):
    """Live bid/ask/last for a symbol (Alpaca data API, IEX real-time).

    Falls back to the yfinance quote (last price only) if the data API is
    unreachable or the plan doesn't include it.
    """
    from ...main import _alpaca_client

    try:
        q = _alpaca_client(paper).quote(symbol)
        q["source"] = "alpaca"
        return q
    except Exception:  # noqa: BLE001
        try:
            from ...data.fetcher import get_quotes

            row = (get_quotes([symbol.upper()]) or [{}])[0]
            return {"symbol": symbol.upper(), "bid": None, "ask": None, "last": row.get("price"), "source": "yahoo"}
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Could not fetch a quote for {symbol}: {exc}") from exc


@router.get("/alpaca/orders/{order_id}")
def api_alpaca_order_get(order_id: str, paper: bool | None = Query(None)):
    from ...main import _alpaca_client, _alpaca_errors

    try:
        return _alpaca_client(paper).order(order_id)
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc


@router.patch("/alpaca/orders/{order_id}")
def api_alpaca_order_replace(order_id: str, payload: dict, request: Request, paper: bool | None = Query(None)):
    """Replace an open order's parameters (e.g. raise a resting limit price to
    the current market so it fills). Only the provided fields are updated.

    A stop_price change is refused here: moving a protective stop is `oms.modify_stop`, which
    enforces tighten-only and the risk budget.
    """
    from ...main import _alpaca_client, _alpaca_errors

    _require_admin(request)
    _live_gate(paper)
    if payload.get("stop_price") is not None:
        raise HTTPException(
            status_code=400,
            detail="Move a stop through /api/execution/stop (ledger_id + stop), not the raw order endpoint.",
        )

    try:
        return _alpaca_client(paper).replace_order(
            order_id,
            qty=payload.get("qty"),
            limit_price=payload.get("limit_price"),
            stop_price=payload.get("stop_price"),
            time_in_force=payload.get("time_in_force"),
        )
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc


@router.get("/alpaca/portfolio-history")
def api_alpaca_history(period: str = Query("1M"), timeframe: str = Query("1D"), paper: bool | None = Query(None)):
    """Portfolio equity history from Alpaca for a period/timeframe.
    Returns {period, timeframe, points: [{t, equity}], profit_loss, base_value}."""
    from ...main import _alpaca_client, _alpaca_errors

    try:
        return _alpaca_client(paper).portfolio_history(period=period, timeframe=timeframe)
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc


@router.post("/alpaca/orders")
def api_alpaca_order_place(payload: dict, request: Request, paper: bool | None = Query(None)):
    """Open a long position through the OMS (paper by default).

    This route used to call `client.place_order` directly from the portfolio page — a second
    order path with no risk budget, no policy gate, no ledger row and no idempotency key. It now
    maps the ticket onto an idea and delegates to `oms.submit`, so the sizing shown on Today is
    the sizing that is sent. Exits need a ledger id: use `/api/execution/close|trim`.
    """
    from ...execution.oms import submit
    from ...main import _alpaca_client, _alpaca_errors

    _require_admin(request)
    _live_gate(paper)
    side = str(payload.get("side") or "buy").lower()
    if side not in ("buy", "long"):
        raise HTTPException(
            status_code=400,
            detail="Long-only ticket: close or trim a ledger position through /api/execution.",
        )
    mode = "live" if paper is False else "paper"
    stop = payload.get("stop_loss") or payload.get("stop_price")
    idea = {
        "symbol": str(payload.get("symbol") or "").upper(),
        "side": "long",
        "instrument": "stock",
        "entry": payload.get("limit_price") if str(payload.get("order_type") or "market") == "limit" else None,
        "stop": stop,
        "target": payload.get("take_profit"),
        "setup_type": "portfolio_ticket",
        "thesis": "portfolio order ticket",
        "invalidation": f"stop at {stop}" if stop else "no stop supplied",
        "horizon_days": 10,
    }
    try:
        result = submit(
            idea,
            client=_alpaca_client(paper),
            account_mode=mode,
            dry_run=bool(payload.get("dry_run", False)),
            reason="portfolio ticket",
        )
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc
    if result.get("status") == "refused":
        raise HTTPException(status_code=400, detail=result.get("reason") or "the order was refused")
    order = dict(result.get("order") or {})
    # Keep the ticket's response shape compatible with the old raw-order payload.
    order.update(
        {
            "id": result.get("order_id") or order.get("id") or "",
            "status": result.get("order_status") or order.get("status") or result.get("status"),
            "side": "buy",
            "qty": result.get("qty") or result.get("contracts") or order.get("qty"),
            "type": order.get("order_type") or payload.get("order_type") or "market",
            "symbol": idea["symbol"],
            "paper": mode == "paper",
            "ledger_id": result.get("ledger_id"),
            "computed": {k: result.get(k) for k in ("qty", "risk_dollars", "risk_pct_nav", "binding_cap")},
        }
    )
    return order


@router.delete("/alpaca/orders/{order_id}")
def api_alpaca_order_cancel(order_id: str, request: Request, paper: bool | None = Query(None)):
    """Cancel an open entry order by id; returns {ok, order_id}.

    Cancelling a protective SELL leg from this generic endpoint would leave the position naked
    (and an OCO sibling may be cancelled with it). Stops are removed by closing/trimming through
    the OMS, which re-arms or closes deliberately.
    """
    from ...main import _alpaca_client, _alpaca_errors

    _require_admin(request)
    _live_gate(paper)
    client = _alpaca_client(paper)
    try:
        order = client.order(order_id) or {}
        side = str(order.get("side") or "").lower()
        is_stop = bool(order.get("stop_price")) or str(order.get("type") or "").lower().startswith("stop")
        if side == "sell" and (is_stop or order.get("order_class") in ("oco", "bracket")):
            raise HTTPException(
                status_code=400,
                detail="Refusing to cancel a protective leg; close or trim the position through the OMS.",
            )
        return client.cancel_order(order_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc


@router.post("/alpaca/close-all")
def api_alpaca_close_all(request: Request, paper: bool | None = Query(None)):
    """Close every open tradable ledger row in this account mode through the OMS.

    Deliberately not `client.close_all()`: that bypasses the ledger, cancels no protective legs
    first, and would close an imported external holding that is meant to be manual.
    """
    from ...execution.oms import close_position
    from ...main import _alpaca_client, _alpaca_errors
    from ...portfolio.ledger import ledger_store

    _require_admin(request)
    _live_gate(paper)
    mode = "live" if paper is False else "paper"
    client = _alpaca_client(paper)
    store = ledger_store()
    results = []
    try:
        rows = [
            r
            for r in store.list(status="open", limit=1000)
            if str(r.get("account_mode") or "paper") == mode and r.get("tradable", True)
        ]
        for row in rows:
            results.append(
                close_position(
                    row["id"], client=client, ledger=store, reason="portfolio close-all", account_mode=mode
                )
            )
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc
    closed = sum(1 for r in results if r.get("status") in ("closed", "closing"))
    return {"ok": True, "requested": len(results), "closed": closed, "results": results}


@router.delete("/alpaca/positions/{symbol}")
def api_alpaca_close_position(symbol: str, request: Request, paper: bool | None = Query(None)):
    """Close one ledger position by symbol through the OMS; returns its close result.

    `DELETE /v2/positions/{symbol}` liquidates every share of the symbol, including a second
    ledger row that happens to hold the same ticker. The OMS sells exactly the row's quantity
    after cancelling and (on failure) restoring its protective legs.
    """
    from ...execution.oms import close_position
    from ...main import _alpaca_client, _alpaca_errors
    from ...portfolio.ledger import ledger_store

    _require_admin(request)
    _live_gate(paper)
    mode = "live" if paper is False else "paper"
    wanted = str(symbol or "").upper()
    store = ledger_store()
    row = next(
        (
            r
            for r in store.list(status="open", limit=1000)
            if str(r.get("symbol") or "").upper() == wanted
            and str(r.get("account_mode") or "paper") == mode
            and r.get("tradable", True)
        ),
        None,
    )
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"No open tradable ledger row for {wanted} in {mode}. Imported holdings close at their broker.",
        )
    try:
        result = close_position(
            row["id"],
            client=_alpaca_client(paper),
            ledger=store,
            reason="portfolio close",
            account_mode=mode,
        )
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc
    if result.get("status") == "refused":
        raise HTTPException(status_code=400, detail=result.get("reason") or "the close was refused")
    return result


@router.post("/alpaca/execute-plan")
def api_alpaca_execute_plan(payload: dict, request: Request, paper: bool | None = Query(None)):
    """Turn a plan's / panel's trade ideas into Alpaca orders and place them.

    Every idea goes through the execution service (`app.execution.oms`): sized from the risk
    budget, gated on the portfolio policy, idempotent, ledgered before sending. ``dry_run=true``
    returns the same computed orders without sending anything.
    """
    from ...main import _alpaca_client, _alpaca_errors, _ideas_from_source

    _require_admin(request)
    _live_gate(paper)
    dry_run = bool(payload.get("dry_run", False))
    try:
        ideas = _ideas_from_source(payload)
    except HTTPException:
        raise
    if not ideas:
        raise HTTPException(status_code=400, detail="No trade ideas to execute (provide ideas, plan_id or session_id).")
    client = _alpaca_client(paper)
    # Fail closed: sizing against a guessed NAV is how a $20k account gets a $100k trade.
    try:
        acct = client.account()
        equity = acct.get("equity")
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc
    if not equity or float(equity) <= 0:
        raise HTTPException(status_code=400, detail="Cannot size orders: the broker did not return a positive account equity.")
    mode = "live" if paper is False else "paper"
    plan_id = str(payload.get("plan_id") or "")
    seed = str(plan_id or payload.get("session_id") or "inline")

    # One-shot claim: two tabs, a double click, or a repeated request must not send the plan
    # twice. The claim is a CAS write on the plan document, before any order is built. A failed
    # preflight releases it; a placed/partial execution stays closed.
    from ...agent.plan import plan_store
    from ...execution.oms import execute_idea

    store = plan_store() if plan_id else None
    execution_token = uuid.uuid4().hex
    claim = None
    if store is not None and not dry_run:
        claim = store.claim_execution(plan_id, token=execution_token, mode=mode)
        if not claim.get("claimed"):
            raise HTTPException(
                status_code=409,
                detail=claim.get("reason") or "this plan has already been sent to the broker",
            )

    def _one(idea: dict, *, preview: bool) -> tuple[dict, dict]:
        item = dict(idea)
        item.setdefault("plan_id", seed if seed != "inline" else "")
        outcome = execute_idea(
            item,
            client=client,
            account_mode=mode,
            dry_run=preview,
            reason=f"execute-plan {seed}",
        )
        status = outcome.get("status")
        action = str(item.get("action") or ("open" if str(item.get("side") or "long") != "short" else "sell")).lower()
        row = {
            "symbol": outcome.get("symbol") or item.get("symbol"),
            "action": action,
            "side": "sell" if action in ("trim", "close", "sell") else "buy",
            "qty": outcome.get("qty") if outcome.get("qty") is not None else outcome.get("contracts"),
            "placed": status in ("placed", "trimmed", "closed", "stop_moved"),
            "status": status,
            "order_id": outcome.get("order_id"),
            "ledger_id": outcome.get("ledger_id"),
            "dry_run": preview,
            "reason": outcome.get("reason") or outcome.get("note"),
            "blocked": outcome.get("blocked") or status == "refused",
            "error": outcome.get("reason") if status == "refused" else None,
            "checks": outcome.get("checks"),
        }
        return row, outcome

    # Validate the WHOLE plan before sending anything. This is the layer that was missing:
    # a stale ledger row (no broker position) used to become a SELL into an empty account.
    preflight: list[dict] = []
    try:
        for idea in ideas:
            row, _ = _one(idea, preview=True)
            preflight.append(row)
    except Exception as exc:  # noqa: BLE001 — never leave a claimed plan stuck "placing"
        if claim is not None:
            store.finish_execution(plan_id, execution_token, status="failed", error=str(exc))
        raise
    blocked = [r for r in preflight if r.get("status") == "refused"]
    # An invalid EXIT is a book-integrity problem: sending the rest of the plan while a
    # close/trim is stale would leave the ledger and the broker disagreeing. Block the batch.
    # An invalid NEW idea (R:R below the policy, bucket full) is an idea-level refusal: skip
    # it, let the valid ideas through, and show the reason in the result.
    exit_actions = {"trim", "close", "sell", "stop", "tighten_stop"}
    integrity = [r for r in blocked if str(r.get("action") or "") in exit_actions]
    if integrity:
        reason = "; ".join(
            f"{r.get('symbol')}: {r.get('reason') or 'refused'}" for r in integrity[:5]
        )
        if claim is not None:
            store.finish_execution(
                plan_id,
                execution_token,
                status="failed",
                summary={"preflight": preflight},
                error=reason,
            )
        raise HTTPException(status_code=400, detail=f"Paper trade blocked before sending: {reason}")
    executable = [idea for idea, row in zip(ideas, preflight) if row.get("status") != "refused"]
    if not executable:
        reason = "; ".join(
            f"{r.get('symbol')}: {r.get('reason') or 'refused'}" for r in blocked[:5]
        )
        if claim is not None:
            store.finish_execution(
                plan_id,
                execution_token,
                status="failed",
                summary={"preflight": preflight},
                error=reason or "no executable ideas",
            )
        raise HTTPException(
            status_code=400,
            detail=f"Paper trade blocked before sending: {reason or 'no executable ideas'}",
        )
    if dry_run:
        return {
            "paper": client.paper,
            "dry_run": True,
            "equity_used": float(equity),
            "summary": {
                "total": len(preflight),
                "placed": 0,
                "skipped": len([r for r in preflight if not r.get("placed")]),
            },
            "orders": preflight,
            "validation": "blocked" if blocked else "passed",
        }

    # Keep the preflight refusal rows in the response so the user sees why IEF (for example)
    # was skipped, then execute only the ideas that passed.
    results: list[dict] = [dict(r, dry_run=False) for r in blocked]
    try:
        for idea, row in zip(ideas, preflight):
            if row.get("status") == "refused":
                continue
            result_row, _ = _one(idea, preview=False)
            results.append(result_row)
    except Exception as exc:  # noqa: BLE001 — release the claim, then report the broker error
        if claim is not None:
            store.finish_execution(
                plan_id,
                execution_token,
                # If one order was already sent before the exception, the plan is partial and
                # must not be retried automatically; only a zero-order failure is retryable.
                status="partial" if any(r.get("placed") for r in results) else "failed",
                summary={"preflight": preflight, "orders": results},
                error=str(exc),
            )
        raise

    placed = [r for r in results if r.get("placed")]
    skipped = [r for r in results if not r.get("placed")]
    refused = [r for r in results if r.get("status") == "refused"]
    if claim is not None:
        status = "partial" if placed and refused else ("placed" if placed else "failed")
        store.finish_execution(
            plan_id,
            execution_token,
            status=status,
            summary={
                "total": len(results),
                "placed": len(placed),
                "skipped": len(skipped),
                "orders": results,
            },
            error="; ".join(str(r.get("reason") or "") for r in refused[:5]) if refused else "",
        )
    return {
        "paper": client.paper,
        "dry_run": False,
        "equity_used": float(equity),
        "summary": {"total": len(results), "placed": len(placed), "skipped": len(skipped)},
        "orders": results,
        "validation": "passed",
        "execution_status": (
            "partial" if placed and refused else ("placed" if placed else "failed")
        ),
    }


@router.post("/alpaca/buy-morning-brief")
def api_alpaca_buy_morning_brief(payload: dict, request: Request):
    """Buy the latest morning brief's trade ideas on the PAPER account.

    User-initiated: finds the newest morning brief with trade ideas (or the
    given plan_id), converts them to orders, and places them on paper. With
    ``skip_existing`` (default) symbols already held in the same direction are
    skipped to avoid doubling up on re-runs. ``dry_run=true`` previews first.
    """
    from ...agent.plan import plan_store
    from ...main import _alpaca_client, _alpaca_errors

    _require_admin(request)
    dry_run = bool(payload.get("dry_run", False))
    skip_existing = bool(payload.get("skip_existing", True))
    plan_id = str(payload.get("plan_id") or "")
    target = None
    if plan_id:
        target = plan_store().get(plan_id)
        if target is None:
            raise HTTPException(status_code=404, detail=f"Plan '{plan_id}' not found.")
    else:
        plans = plan_store().list(limit=40)
        for p in plans:
            if p.get("kind") == "morning" and (p.get("n_ideas") or 0) > 0:
                target = plan_store().get(p["id"])
                break
    if target is None or not (target.get("trade_plan") or []):
        raise HTTPException(status_code=404, detail="No morning brief with trade ideas found (run a morning brief first).")

    ideas = target.get("trade_plan") or []
    client = _alpaca_client(paper=True)
    held: set[str] = set()
    try:
        acct = client.account()
        equity = acct.get("equity")
        if not equity or float(equity) <= 0:
            raise ValueError("the broker did not return a positive account equity")
        if skip_existing:
            held = {p.get("symbol") for p in client.positions() if p.get("symbol")}
            # A resting, unfilled entry is not a position yet: skipping only positions
            # let a re-click duplicate the same limit order (§2.7).
            try:
                for o in client.orders(status="open", limit=200) or []:
                    if (o.get("side") or "").lower() == "buy" and o.get("symbol"):
                        held.add(o["symbol"])
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        raise _alpaca_errors(exc) from exc

    # Route through the OMS (plan P2-5), keeping this route's response shape.
    from ...execution.oms import execute_idea

    results: list[dict] = []
    for index, idea in enumerate(ideas):
        idea = dict(idea)
        idea.setdefault("plan_id", str(target.get("id") or ""))
        if skip_existing and str(idea.get("symbol") or "").upper() in held and str(idea.get("side") or "long") != "short":
            results.append(
                {
                    "index": index,
                    "symbol": idea.get("symbol"),
                    "action": "skip",
                    "placed": False,
                    "status": "skipped",
                    "reason": "already held or already has a resting buy order on the paper account",
                }
            )
            continue
        outcome = execute_idea(
            idea,
            client=client,
            account_mode="paper",
            dry_run=dry_run,
            reason="buy-morning-brief",
            queue_if_closed=True,
        )
        status = outcome.get("status")
        results.append(
            {
                "index": index,
                "symbol": outcome.get("symbol") or idea.get("symbol"),
                "action": "buy",
                "qty": outcome.get("qty") if outcome.get("qty") is not None else outcome.get("contracts"),
                "placed": status == "placed",
                "status": status,
                "order_id": outcome.get("order_id"),
                "ledger_id": outcome.get("ledger_id"),
                "dry_run": dry_run,
                "reason": outcome.get("reason"),
                "blocked": outcome.get("blocked") or status == "refused",
                "error": outcome.get("reason") if status == "refused" else None,
            }
        )
    placed = [r for r in results if r.get("placed")]
    skipped = [r for r in results if not r.get("placed")]
    return {
        "paper": True,
        "dry_run": dry_run,
        "source_plan": target["id"],
        "source_date": target.get("date"),
        "equity_used": float(equity),
        "summary": {"total": len(results), "placed": len(placed), "skipped": len(skipped)},
        "orders": results,
    }
