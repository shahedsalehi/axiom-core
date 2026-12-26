"""Portfolio endpoints: policy, position ledger, allocation, broker sync (plan P1).

These are the read/write surface for the owner's stated philosophy and for the link between
an idea and the position it became. The execution service (P2-5) will consume the same
`app.portfolio` functions, so the UI and the order path cannot disagree about size or limits.

Owner scoping: like watchlists, the bucket is the signed-in user ("" when auth is off), so a
family member's ledger and policy stay theirs.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field, FiniteFloat

router = APIRouter(prefix="/api/portfolio")

log = logging.getLogger("axiom.portfolio")

ROUTE_INVENTORY: list[tuple[str, str]] = [
    ("GET", "/api/portfolio/policy"),
    ("PUT", "/api/portfolio/policy"),
    ("GET", "/api/portfolio/positions"),
    ("PATCH", "/api/portfolio/positions/{ledger_id}"),
    ("POST", "/api/portfolio/import"),
    ("GET", "/api/portfolio/allocation"),
    ("GET", "/api/portfolio/graduation"),
    ("GET", "/api/portfolio/setups"),
    ("GET", "/api/portfolio/scoreboard"),
    ("PUT", "/api/portfolio/nav/cash-flows/{day}"),
    ("GET", "/api/portfolio/stance"),
    ("POST", "/api/portfolio/sync"),
    ("POST", "/api/portfolio/size"),
    ("GET", "/api/portfolio/shadows"),
    ("POST", "/api/portfolio/shadows/evaluate"),
    ("GET", "/api/portfolio/weekly-review"),
    ("GET", "/api/portfolio/readiness"),
    ("GET", "/api/portfolio/ticker-context/{symbol}"),
]


def _scope(request: Request) -> str:
    """The caller's memory-partition bucket ("" when auth is deliberately off)."""
    try:
        from ...main import _current_user

        user = _current_user(request)
        if not user:
            return ""
        return str(user.get("username") or user.get("id") or "")
    except Exception:  # noqa: BLE001 — a scoping failure must not break the page
        return ""


def _store():
    """Resolve the ledger at call time so tests can redirect it."""
    from ...portfolio import ledger as ledger_mod

    return ledger_mod.ledger_store()


@router.get("/ticker-context/{symbol}")
def api_portfolio_ticker_context(
    request: Request,
    symbol: str = Path(pattern=r"^[A-Za-z0-9^][A-Za-z0-9.^=-]{0,23}$"),
    plan_id: str | None = Query(default=None, max_length=80),
    idea_id: str | None = Query(default=None, max_length=100),
):
    """Review dated saved decisions and research memos for one ticker."""
    from ...core.accounts import auth_enabled
    from ...main import _current_scope
    from ...portfolio.ticker_context import ticker_context

    owner = _current_scope(request)
    if not owner and auth_enabled():
        raise HTTPException(status_code=401, detail="Authentication is required to review desk evidence.")
    return ticker_context(symbol.upper(), owner=owner, plan_id=plan_id, idea_id=idea_id)


@router.get("/policy")
def api_portfolio_policy(request: Request):
    """The portfolio policy (buckets, risk budget, cadence, instruments, execution mode).

    Returns the stored policy for the caller, merged over the shipped defaults, plus the
    prompt-ready `description` a brief embeds."""
    from ...portfolio.policy import describe, load

    policy = load(_scope(request))
    return {"policy": policy, "description": describe(policy)}


@router.put("/policy")
def api_portfolio_policy_put(payload: dict, request: Request):
    """Patch the portfolio policy. A partial body merges; bands are normalised if inverted.

    Body is any subset of the policy document (e.g. `{"risk": {"max_open_risk_pct": 3}}`).
    Returns the stored policy and its prompt description."""
    from ...portfolio.policy import describe, save

    try:
        policy = save(payload or {}, _scope(request))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not save the policy: {exc}") from exc
    return {"policy": policy, "description": describe(policy)}


@router.get("/positions")
def api_portfolio_positions(
    request: Request,
    status: str = Query("open"),
    symbol: str = "",
    limit: int = Query(200, ge=1, le=1000),
):
    """Ledger positions (the link between an idea, its orders and its fills).

    `status=all` returns closed rows too. Each row carries the bucket, thesis, planned stop
    and target, realised P&L and R multiple, plus `tradable` (false = imported external
    holding, e.g. the Questrade core sleeve, which is never ordered)."""
    rows = _store().list(
        status=None if status == "all" else status,
        symbol=symbol or None,
        owner=_scope(request) or None,
        limit=limit,
    )
    return {"positions": rows, "count": len(rows)}


@router.patch("/positions/{ledger_id}")
def api_portfolio_position_patch(ledger_id: str, payload: dict, request: Request):
    """Update a ledger row's metadata (bucket, thesis, invalidation, planned stop/target).

    Not a way to edit quantities or prices: those are facts from the broker. A `bucket` that
    is not core/satellite/speculative is refused."""
    from ...portfolio.policy import BUCKETS

    from ...core.accounts import USERS, auth_enabled, can_manage, is_admin

    store = _store()
    row = store.get(ledger_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Ledger row '{ledger_id}' not found.")
    actor = _scope(request)
    if auth_enabled() and not can_manage(row.get("owner_user"), actor, is_admin(USERS.get(actor))):
        raise HTTPException(status_code=403, detail="This position belongs to another user.")
    # Only descriptive metadata is editable here. Quantity, cost basis, status and realised P&L
    # are broker facts; `ledger.update()` accepts them for internal callers, so forwarding the
    # raw payload let a hand-edited row invent a position or a profit.
    editable = {
        "bucket",
        "thesis",
        "invalidation",
        "stop_plan",
        "target_plan",
        "setup_type",
        "horizon_days",
        "tradable",  # rejected below with a specific message, not "unknown field"
    }
    unknown = sorted(set(payload or {}) - editable)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"Not editable here: {', '.join(unknown)}. Quantity/price/status come from the broker.",
        )
    patch = dict(payload or {})
    if "bucket" in patch and str(patch["bucket"]).lower() not in BUCKETS:
        raise HTTPException(status_code=400, detail="bucket must be core, satellite or speculative.")
    if "tradable" in patch:
        # Imported holdings stay read-only; making a row tradable is a broker fact, not a
        # checkbox (otherwise a typo could let the executor order the core sleeve).
        raise HTTPException(status_code=400, detail="tradable is set by the broker sync, not by hand.")
    return store.update(ledger_id, **patch)


@router.post("/import")
def api_portfolio_import(payload: dict, request: Request):
    """Import an external broker's holdings as read-only ledger rows (the Questrade path).

    Body `{broker?, positions: [{symbol, qty, avg_cost?, currency?, bucket?}]}` — also
    accepts a raw CSV string in `csv` (headers are matched case-insensitively, so a Questrade
    positions export can be pasted as-is). Imported rows count toward NAV and the bucket
    bands and are never ordered."""
    from ...portfolio.ledger import parse_holdings_csv

    broker = str(payload.get("broker") or "questrade").lower()
    rows = payload.get("positions") or []
    if not rows and payload.get("csv"):
        rows = parse_holdings_csv(str(payload["csv"]))
    if not rows:
        raise HTTPException(status_code=400, detail="Provide `positions` or a `csv` body.")
    result = _store().import_holdings(rows, broker=broker, owner_user=_scope(request))
    return {"broker": broker, **result}


@router.get("/setups")
def api_portfolio_setups(request: Request, days: int = Query(365, ge=1, le=3650)):
    """Realised per-setup scorecard from closed ledger rows (plan P5-1).

    `win_rate` always comes with a Wilson 95% interval and its `n`; a setup with n < 20 is marked
    `small_sample`, and one with n >= 20 and negative expectancy is `demoted` (the funnel stops
    proposing it)."""
    from ...portfolio.setups import scorecard

    return scorecard(_store(), owner=_scope(request), days=days)


@router.get("/scoreboard")
def api_portfolio_scoreboard(request: Request):
    """Household and active-sleeve return versus the policy's benchmark (Q5-1).

    Every rate carries its `n` and the window length; a short window is labelled, not presented as
    skill. The active sleeve is only split out when the NAV snapshots carry bucket values."""
    from ...portfolio.policy import load as load_policy
    from ...portfolio.scoreboard import build

    return build(owner=_scope(request), policy=load_policy(_scope(request)))


class NavCashFlows(BaseModel):
    household_flow: FiniteFloat
    active_flow: FiniteFloat
    reference: str = Field(min_length=1, max_length=500)


@router.put("/nav/cash-flows/{day}")
def api_portfolio_record_cash_flows(day: str, flows: NavCashFlows, request: Request):
    """Record reconciled net cash flows for the interval ending on an existing NAV snapshot."""
    from ...main import require_admin
    from ...portfolio.navhistory import record_flows

    require_admin(request, "Administrator access is required to record cash flows.")
    try:
        record_flows(day, flows.household_flow, flows.active_flow, flows.reference, owner=_scope(request))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@router.get("/stance")
def api_portfolio_stance(request: Request):
    """The current allocation stance (Offense/Neutral/Defense) and its targets (Q2-7).

    Read-only: it reports the stored stance and today's evidence, without advancing the
    three-session confirmation (the Desk Run does that)."""
    from ...portfolio import stance as stance_mod

    owner = _scope(request)
    current = stance_mod.current(owner)
    proposed = stance_mod.evaluate(owner=owner, advance=False)
    return {"current": current, "proposed": proposed, "description": stance_mod.describe(proposed)}


@router.get("/graduation")
def api_portfolio_graduation(request: Request):
    """The paper → live graduation checklist (plan P4-3).

    Returns `{ready_for_live, items: [{key, label, ok, detail}], manual: [...]}`. The manual
    items (a restart tested mid-session, a backup restored) are not machine-checkable and are
    listed rather than faked."""
    from ...portfolio.graduation import evaluate

    return evaluate(_store(), owner=_scope(request))


@router.get("/allocation")
def api_portfolio_allocation(
    request: Request,
    equity: float | None = Query(None, gt=0),
    fx_cad_usd: float = Query(1.0, gt=0),
    trades_this_week: int = Query(0, ge=0),
):
    """Bucket allocation versus the policy bands, open risk, and manual core suggestions.

    `equity` is the account NAV (defaults to ledger value + cash); `fx_cad_usd` converts the
    CAD external rows; `trades_this_week` feeds the soft pace signal."""
    from ...portfolio.allocation import snapshot
    from ...portfolio.policy import load

    policy = load(_scope(request))
    rows = _store().list(status=None, owner=_scope(request) or None, limit=1000)
    snap = snapshot(
        rows,
        equity=equity,
        policy=policy,
        trades_this_week=trades_this_week,
        fx_cad_usd=fx_cad_usd,
    )
    return snap


@router.post("/sync")
def api_portfolio_sync(payload: dict | None = None, request: Request = None):  # type: ignore[assignment]
    """Reconcile the ledger with the Alpaca account (read-only; nothing is ordered).

    Body `{mode?: "paper"|"live"}`. Returns the summary plus `unprotected` symbols (a
    tradable position with a planned stop and no live stop leg) and
    `ledger_missing_at_broker`, so a mismatch is visible rather than silently repaired."""
    from ...data.alpaca import AlpacaError
    from ...portfolio.sync import reconcile_report, sync_alpaca

    body = payload or {}
    mode = str(body.get("mode") or "paper").lower()
    if mode not in ("paper", "live"):
        raise HTTPException(status_code=400, detail="mode must be paper or live.")
    try:
        from ...main import _alpaca_client

        client = _alpaca_client(mode == "paper")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not client.configured:
        raise HTTPException(status_code=400, detail="Alpaca is not configured, so there is nothing to sync.")
    try:
        summary = sync_alpaca(client, _store(), account_mode=mode, owner_user=_scope(request))
    except AlpacaError as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    summary["report"] = reconcile_report(summary)
    return summary


@router.post("/size")
def api_portfolio_size(payload: dict, request: Request):
    """Preview the deterministic size + policy verdict for ONE idea (no order is sent).

    Body `{idea: {...}, equity?, price?, premium?}`. Returns the computed size, the risk in
    dollars and % of NAV, and every policy check, so the UI can show "qty 35, $375 at risk,
    R:R 2.1" before anything is approved."""
    from ...portfolio.allocation import book as build_book
    from ...portfolio.policy import check, load, size_position

    idea = payload.get("idea") or payload
    if not isinstance(idea, dict) or not idea.get("symbol"):
        raise HTTPException(status_code=400, detail="Provide an idea with at least a symbol.")
    policy = load(_scope(request))
    equity = payload.get("equity")
    try:
        equity = float(equity) if equity not in (None, "") else None
    except (TypeError, ValueError):
        equity = None
    if not equity:
        try:
            from ...portfolio.context import broker_context, resolve_mode

            equity = broker_context(resolve_mode(policy)).get("equity")
        except Exception:  # noqa: BLE001
            equity = None
    if not equity:
        raise HTTPException(
            status_code=400,
            detail="Cannot size without an account equity — pass `equity` explicitly.",
        )
    sized = size_position(
        policy,
        idea,
        float(equity),
        price=payload.get("price"),
        premium=payload.get("premium"),
    )
    rows = _store().list(status="open", limit=1000)
    book = build_book(rows, equity=float(equity), policy=policy, trades_this_week=int(payload.get("trades_this_week") or 0))
    stop = idea.get("stop")
    target = idea.get("target")
    rr = None
    try:
        entry = float(idea.get("entry") or payload.get("price") or 0)
        if entry and stop and target:
            rr = abs(float(target) - entry) / abs(entry - float(stop))
    except (TypeError, ValueError):
        rr = None
    proposal = {
        **sized,
        "symbol": str(idea.get("symbol")).upper(),
        "side": str(idea.get("side") or "long"),
        "rr": rr,
        "stop_atr": idea.get("stop_atr"),
        "earnings_in_days": idea.get("earnings_in_days"),
        "bucket_after_pct": float(book["buckets_pct"].get(sized["bucket"], 0.0)) + sized.get("position_pct_nav", 0.0),
        "open_risk_after_pct": float(book.get("open_risk_pct") or 0.0) + (sized.get("risk_pct_nav") or 0.0),
    }
    verdict = check(policy, proposal, book)
    return {"equity": float(equity), "size": sized, "policy": verdict, "book": book}


@router.get("/shadows")
def api_portfolio_shadows(
    request: Request,
    status: str | None = Query(None, description="open|evaluated"),
    limit: int = Query(200, ge=1, le=1000),
):
    """Ideas the desk proposed and that were never executed (review #2 Q5-2).

    A scoreboard over taken trades alone cannot say whether the funnel's filters earn their keep.
    Each shadow is later marked against real bars with the OMS's own stop/target/horizon rules, so
    the comparison is like-for-like. `summary` carries the aggregate; `items` the rows."""
    from ...portfolio import shadow

    owner = _scope(request)
    return {
        "items": shadow.list_shadows(owner=owner, status=status, limit=limit),
        "summary": shadow.summary(owner=owner),
        "note": "a shadow is a proposed trade you did not take; it is never an order",
    }


@router.post("/shadows/evaluate")
def api_portfolio_shadows_evaluate(request: Request, payload: dict | None = None):
    """Mark open shadow ideas against cached bars (no network, no order).

    Body `{limit?}`. Ideas whose entry/stop/target are missing or whose symbol has no cached bars
    are left open rather than guessed at."""
    from ...portfolio import shadow

    body = payload or {}
    try:
        limit = int(body.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    return shadow.evaluate(owner=_scope(request), limit=max(1, min(limit, 500)))


@router.get("/weekly-review")
def api_portfolio_weekly_review(request: Request):
    """The deterministic Friday review (review #2 Q4-3): sections plus rendered markdown.

    Trades against budget, P&L by bucket and setup, the scoreboard, the shadow comparison,
    reconciliation issues and order-intent refusals. An LLM may add interpretation, but these
    numbers are computed — a review whose arithmetic came from prose is not a review."""
    from ...portfolio import weekly
    from ...portfolio.policy import load as load_policy

    owner = _scope(request)
    return weekly.build(owner=owner, policy=load_policy(owner))


@router.get("/readiness")
def api_portfolio_readiness(request: Request):
    """Could this instance actually trade today? (review #2 Q5-5)

    Separate from `/api/health` (is the process alive): keys per mode, broker reachability,
    options approval, bar freshness, the desk schedule and open reconciliation issues. A check that
    cannot be evaluated reports `ok: null` with the reason, never a pass."""
    from ...portfolio import readiness

    return readiness.check(owner=_scope(request))


@router.get("/tax-report")
def api_portfolio_tax_report(
    request: Request,
    jurisdiction: str = Query("us", description="us|ca"),
    year: int | None = Query(None, ge=2000, le=2100),
    fx_rate: float = Query(1.38, gt=0.1, le=10.0),
):
    """Compute US FIFO/wash-sale or Canadian ACB/superficial-loss tax report from the ledger."""
    from ...main import require_admin
    from ...portfolio import tax

    require_admin(request, "Administrator access is required to view tax reports.")
    trades = tax.build_trades_from_ledger(_store(), owner=_scope(request))
    jur = (jurisdiction or "us").strip().lower()
    if jur == "ca":
        return tax.compute_ca_acb_superficial_losses(trades, default_fx_cad_per_usd=fx_rate, year=year)
    if jur == "us":
        return tax.compute_us_fifo_wash_sales(trades, year=year)
    raise HTTPException(status_code=422, detail="jurisdiction must be 'us' or 'ca'")
