"""Execution endpoints (plan P2-5): submit, trim, close, move a stop, halt, arm.

The routes exist so the Today page can approve an idea in one call and the CLI can do the
same. Every one delegates to :mod:`app.execution.oms`, which is the only code that builds an
order — a second path would be an unaudited path.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request

from ...schemas import DayReplayRequest

router = APIRouter(prefix="/api/execution")

log = logging.getLogger("axiom.execution")

ROUTE_INVENTORY: list[tuple[str, str]] = [
    ("POST", "/api/execution/submit"),
    ("GET", "/api/execution/approve/{token}"),
    ("POST", "/api/execution/approve/{token}"),
    ("POST", "/api/execution/trim"),
    ("POST", "/api/execution/close"),
    ("POST", "/api/execution/stop"),
    ("POST", "/api/execution/halt"),
    ("POST", "/api/execution/resume"),
    ("POST", "/api/execution/arm"),
    ("GET", "/api/execution/state"),
    ("GET", "/api/execution/queue"),
    ("POST", "/api/execution/queue/{intent_id}/cancel"),
    ("POST", "/api/execution/window"),
    ("GET", "/api/execution/day-guard"),
    ("POST", "/api/execution/day-guard/check"),
    ("POST", "/api/execution/day-replay"),
]


def _require_admin(request: Request) -> None:
    """Trading endpoints are the owner's, not every family member's.

    The broker account is shared, so a member who can call `/execution/submit` can spend the
    household's capital. Authentication alone is not authorization here.
    """
    from ...main import _admin_gate

    gate = _admin_gate(request)
    if gate is not None:
        detail = "Administrator access is required to change orders or execution state."
        raise HTTPException(status_code=getattr(gate, "status_code", 403), detail=detail)


def _live_check(mode: str, owner: str = "") -> None:
    """403 unless live trading is enabled *and* armed for this owner (review #2 F11).

    ``submit`` had this gate; trim/close/stop did not, so a live trim was one query parameter
    away. This is the same rule applied to every mutating order path. ``owner`` must match the
    scope the arm was recorded under: reading the global `""` row let the route disagree with
    the OMS, which checks the caller's own arm state.
    """
    if str(mode or "paper").lower() != "live":
        return
    from ...agent.config import AgentConfig
    from ...execution import state as exec_state

    if not AgentConfig().alpaca_live_enabled():
        raise HTTPException(status_code=403, detail="Live trading is disabled (alpaca_live_enabled).")
    armed, why = exec_state.armed(owner)
    if not armed:
        raise HTTPException(status_code=403, detail=f"Live trading is not armed: {why}")


def _scope(request: Request) -> str:
    try:
        from ...main import _current_user

        user = _current_user(request)
        if not user:
            return ""
        return str(user.get("username") or user.get("id") or "")
    except Exception:  # noqa: BLE001
        return ""


def _client(mode: str):
    from ...main import _alpaca_client

    if mode not in ("paper", "live"):
        raise HTTPException(status_code=400, detail="mode must be paper or live.")
    try:
        return _alpaca_client(mode == "paper")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _verdict_source(payload: dict, ledger_id: str, action: str, owner: str, mode: str) -> dict:
    plan_id = str(payload.get("plan_id") or "")
    idea_id = str(payload.get("idea_id") or "")
    if not (plan_id or idea_id):
        return {}

    from ...agent.plan import plan_store
    from ...core.accounts import owner_visible

    plan = plan_store().get(plan_id) if plan_id and idea_id else None
    if (plan and owner_visible(plan.get("owner_user"), owner or None)
        and (not plan.get("account_mode") or plan["account_mode"] == mode)
        and any(idea.get("idea_id") == idea_id and idea.get("ledger_id") == ledger_id
                and idea.get("action") == action and not idea.get("rejected_reason")
                for idea in plan.get("trade_plan") or [])):
        return {"plan_id": plan_id, "idea_id": idea_id}
    raise HTTPException(status_code=400, detail="The plan idea does not match this position and action.")


@router.get("/state")
def api_execution_state(request: Request):
    """Halt/arm state: `{halted, halt_reason, armed, armed_until, orders_today}`.

    The Today page renders the kill switch and the PAPER/LIVE badge from this, and
    `halted` is read by every submission, so the UI cannot disagree with the gate."""
    from ...execution import state as exec_state

    owner = _scope(request)
    st = exec_state.state(owner)
    is_armed, why = exec_state.armed(owner)
    st["armed"] = is_armed
    st["armed_reason"] = why
    st["orders_today"] = exec_state.orders_today(owner)
    return st


@router.get("/approve/{token}")
def api_execution_approve_preview(token: str):
    """Preview what an approval link would do (no side effects, no state change).

    A GET must never place an order, so this only decodes the signed token: action, symbol,
    quantity, expiry. The button posts to the same token URL."""
    from ...execution.approve import verify

    body = verify(token)
    if body is None:
        raise HTTPException(status_code=400, detail="This link is invalid, expired or already used.")
    return {
        "action": body.get("a"),
        "payload": body.get("p"),
        "mode": body.get("m"),
        "expires_at": body.get("e"),
        "note": "POST to this URL to approve.",
    }


@router.post("/approve/{token}")
def api_execution_approve(token: str, payload: dict | None = None, request: Request = None):  # type: ignore[assignment]
    """Redeem an approval link (single use) through the OMS.

    This is what a Telegram inline button calls. `mode` comes from the token, so a paper link
    cannot place a live order, and live links additionally need an active arm."""
    from ...execution.approve import redeem

    if request is not None:
        _require_admin(request)
    body = payload or {}
    mode = "paper"
    try:
        from ...execution.approve import verify as _verify

        decoded = _verify(token)
        mode = str((decoded or {}).get("m") or "paper")
    except Exception:  # noqa: BLE001
        mode = "paper"
    return redeem(
        token,
        client=_client(mode),
        owner=_scope(request),
        dry_run=bool(body.get("dry_run", False)),
    )


@router.post("/submit")
def api_execution_submit(payload: dict, request: Request):
    """Size, gate and submit one idea with an optional reduction in its risk budget.

    Returns `{status: placed|dry_run|refused|already_submitted}` with the computed size, the
    policy checks and the exact order. A refusal carries `reason`, `stage` and `checks` — no
    500s, because "why won't it place" is the question being asked."""
    from ...execution.oms import submit

    _require_admin(request)
    idea = payload.get("idea") or payload
    if not isinstance(idea, dict) or not idea.get("symbol"):
        raise HTTPException(status_code=400, detail="Provide an idea with at least a symbol.")
    multiplier = payload.get("size_multiplier", 1.0)
    if type(multiplier) not in (float, int) or not 0 < multiplier <= 1:
        raise HTTPException(status_code=400, detail="size_multiplier must be greater than zero and at most one.")
    mode = str(payload.get("mode") or "paper").lower()
    owner = _scope(request)
    _live_check(mode, owner)
    client = _client(mode)
    return submit(
        idea,
        client=client,
        account_mode=mode,
        equity=payload.get("equity"),
        owner=owner,
        reason=str(payload.get("reason") or ""),
        dry_run=bool(payload.get("dry_run", False)),
        size_multiplier=float(multiplier),
    )


@router.post("/trim")
def api_execution_trim(payload: dict, request: Request):
    """Trim a ledger position by a fraction of the held quantity (never of equity).

    Body `{ledger_id, fraction, mode?, dry_run?, plan_id?, idea_id?}`. Resizes a live stop leg to the remainder
    and reports `legs_resized`."""
    from ...execution.oms import trim

    _require_admin(request)
    ledger_id = str(payload.get("ledger_id") or "")
    if not ledger_id:
        raise HTTPException(status_code=400, detail="ledger_id is required.")
    mode = str(payload.get("mode") or "paper").lower()
    owner = _scope(request)
    _live_check(mode, owner)
    source = _verdict_source(payload, ledger_id, "trim", owner, mode)
    return trim(
        ledger_id,
        payload.get("fraction"),
        client=_client(mode),
        owner=owner,
        dry_run=bool(payload.get("dry_run", False)),
        account_mode=mode,
        **source,
    )


@router.post("/close")
def api_execution_close(payload: dict, request: Request):
    """Close a ledger position. Body `{ledger_id, mode?, reason?, dry_run?, plan_id?, idea_id?}`."""
    from ...execution.oms import close_position

    _require_admin(request)
    ledger_id = str(payload.get("ledger_id") or "")
    if not ledger_id:
        raise HTTPException(status_code=400, detail="ledger_id is required.")
    mode = str(payload.get("mode") or "paper").lower()
    owner = _scope(request)
    _live_check(mode, owner)
    source = _verdict_source(payload, ledger_id, "close", owner, mode)
    return close_position(
        ledger_id,
        client=_client(mode),
        owner=owner,
        reason=str(payload.get("reason") or "manual close"),
        dry_run=bool(payload.get("dry_run", False)),
        account_mode=mode,
        **source,
    )


@router.post("/stop")
def api_execution_stop(payload: dict, request: Request):
    """Move a position's stop. Body `{ledger_id, stop, mode?, dry_run?}`."""
    from ...execution.oms import modify_stop

    _require_admin(request)
    ledger_id = str(payload.get("ledger_id") or "")
    if not ledger_id:
        raise HTTPException(status_code=400, detail="ledger_id is required.")
    mode = str(payload.get("mode") or "paper").lower()
    owner = _scope(request)
    _live_check(mode, owner)
    return modify_stop(
        ledger_id,
        payload.get("stop"),
        client=_client(mode),
        owner=owner,
        dry_run=bool(payload.get("dry_run", False)),
        account_mode=mode,
    )


@router.post("/halt")
def api_execution_halt(payload: dict | None = None, request: Request = None):  # type: ignore[assignment]
    """Kill switch: block every new order until resumed. Body `{reason?}`.

    Cancels **entry orders only** — buys without a stop leg — on every configured mode. It never
    touches a sell leg: cancelling one OCO leg can cancel its sibling stop (review #2 F11), and a
    halt must never strip a position of its protection."""
    from ...agent.config import AgentConfig
    from ...execution import state as exec_state

    _require_admin(request)
    owner = _scope(request)
    reason = str((payload or {}).get("reason") or "kill switch")
    st = exec_state.halt(reason, owner)
    modes = ["paper"]
    try:
        if AgentConfig().alpaca_live_enabled():
            modes.append("live")
    except Exception:  # noqa: BLE001
        pass

    cancelled = 0
    errors: list[str] = []
    for mode in modes:
        try:
            client = _client(mode)
            if not getattr(client, "configured", False):
                continue
            for order in client.orders(status="open", limit=500, nested=True) or []:
                if str(order.get("side") or "").lower() != "buy":
                    continue
                # A bracket/OTO parent carries the only stop its fill would have. Cancelling
                # the parent (or a partially filled one) can take the child with it, leaving
                # the filled shares naked. The halt's job is naked entries, not protected ones.
                if order.get("stop_price") or order.get("legs") or order.get("order_class") in (
                    "oco",
                    "bracket",
                    "oto",
                ):
                    continue
                client.cancel_order(order["id"])
                cancelled += 1
        except Exception as exc:  # noqa: BLE001 — the halt itself must still stand
            errors.append(f"{mode}: {exc}")
    st["cancelled_entry_orders"] = cancelled
    st["modes"] = modes
    if errors:
        st["cancel_error"] = "; ".join(errors)
    return st


@router.get("/queue")
def api_execution_queue(request: Request):
    """Queued order intents waiting for the 09:35 window.

    Each row is `{id, action, mode, status, created_at, expires_at, payload, sized}`; a tap in a
    notification created it. Nothing here has been sent."""
    from ...execution import intents

    rows = intents.queued(_scope(request))
    return {"intents": rows, "count": len(rows)}


@router.post("/queue/{intent_id}/cancel")
def api_execution_queue_cancel(intent_id: str, request: Request):
    """Cancel a queued intent before the window sends it."""
    from ...execution.approve import cancel

    _require_admin(request)
    result = cancel(intent_id, actor=_scope(request), owner=_scope(request))
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error") or "could not cancel")
    return result


@router.post("/window")
def api_execution_window(payload: dict | None = None, request: Request = None):  # type: ignore[assignment]
    """Run the order window now: re-gate every queued intent and send what still qualifies.

    The 09:35 job calls the same function, so "run it now" and the schedule cannot disagree.
    Body `{dry_run?}`: a dry run reports what it *would* send without sending."""
    from ...execution.window import run_order_window

    _require_admin(request)
    body = payload or {}
    owner = _scope(request)
    mode = str(body.get("mode") or "").lower() or None
    if mode:
        _live_check(mode, owner)
    return run_order_window(owner=owner, dry_run=bool(body.get("dry_run", False)), mode=mode)


@router.post("/resume")
def api_execution_resume(request: Request):
    """Clear the kill switch (the arming state is untouched)."""
    from ...execution import state as exec_state

    _require_admin(request)
    return exec_state.resume(_scope(request))


@router.post("/arm")
def api_execution_arm(payload: dict, request: Request):
    """Arm LIVE trading for a bounded window. Body `{account_last4, days?, max_notional?, max_orders?}`.

    Deliberately awkward: it needs the live account's last four digits, it expires (30 days
    maximum), and it is refused when the config has not enabled live trading at all."""
    from ...agent.config import AgentConfig
    from ...execution import state as exec_state

    _require_admin(request)
    if not AgentConfig().alpaca_live_enabled():
        raise HTTPException(
            status_code=403,
            detail="Set alpaca_live_enabled in Settings → Alpaca before arming live trading.",
        )
    try:
        return exec_state.arm(
            _scope(request),
            actor=str(payload.get("actor") or _scope(request) or "operator"),
            account_last4=str(payload.get("account_last4") or ""),
            days=int(payload.get("days") or 30),
            max_notional=payload.get("max_notional"),
            max_orders=payload.get("max_orders"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/day-guard")
def api_execution_day_guard(request: Request):
    """Return active day-trading risk profile, PDT headroom & open day-sleeve auto-flat flags."""
    from ...execution.day_risk import DEFAULT_DAY_POLICY, is_day_sleeve, positions_requiring_flat, session_cutoff
    from ...portfolio import ledger as ledger_mod

    _require_admin(request)
    owner = _scope(request)
    open_rows = ledger_mod.ledger_store().list(status="open", owner=owner or None, limit=500) or []
    day_open = [r for r in open_rows if is_day_sleeve(r)]
    status = {
        "allowed": None,
        "policy": DEFAULT_DAY_POLICY,
        "session_cutoff": session_cutoff(DEFAULT_DAY_POLICY),
        "risk_budget_dollars": None,
        "max_sleeve_notional": None,
        "reason": "Account equity, intraday losses and rolling day trades have not been verified.",
    }
    status["auto_flat_flags"] = positions_requiring_flat(open_rows)
    status["open_day_positions"] = day_open
    return status


@router.post("/day-guard/check")
def api_execution_day_guard_check(payload: dict, request: Request):
    """Evaluate a proposed day-sleeve trade against PDT, daily loss, consecutive losers & 15:50 ET cutoff."""
    from ...execution.day_risk import check_day_entry

    _require_admin(request)
    return check_day_entry(
        equity=float(payload["equity"] if payload.get("equity") is not None else 25000.0),
        intraday_pnl_pct=float(payload.get("intraday_pnl_pct") or 0.0),
        consecutive_losers=int(payload.get("consecutive_losers") or 0),
        open_day_positions=int(payload.get("open_day_positions") or 0),
        day_trades_5d=int(payload.get("day_trades_5d") or 0),
        is_margin=bool(payload.get("is_margin", True)),
        now_et_hhmm=payload.get("now_et_hhmm"),
    )


@router.post("/day-replay")
def api_execution_day_replay(body: DayReplayRequest, request: Request):
    """Replay one completed equity session from locally cached bars."""
    from ...data.market_hours import is_session_date, latest_completed_session_date
    from ...engine.intraday_replay import replay_session
    from ...main import cache

    _require_admin(request)
    if not is_session_date(body.session_date) or body.session_date > latest_completed_session_date():
        raise HTTPException(status_code=400, detail="Choose a completed NYSE trading session.")
    symbol = body.symbol.upper()
    try:
        frame = cache.load_intraday(symbol, body.interval)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="The local intraday cache could not be read.") from exc
    return {"symbol": symbol, **replay_session(frame, **body.model_dump(exclude={"symbol"}))}
