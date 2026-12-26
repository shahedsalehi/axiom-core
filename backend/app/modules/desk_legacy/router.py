"""Extracted router module from app.main (disableable via AXIOM_DISABLED_MODULES)."""

from __future__ import annotations

import logging
import time

import pandas as pd
from fastapi import APIRouter, HTTPException, Query, Request

from ...data.local_cache import to_intraday_records, to_records
from ...schemas import StressBookRequest

log = logging.getLogger("axiom")
router = APIRouter()


def _m():
    """Lazy access to app.main shared runtime objects (avoids import cycles)."""
    from ... import main as _main
    return _main


def _f(val):
    return _m()._f(val)


def _clean(val):
    return _m()._clean(val)


def _current_scope(request):
    return _m()._current_scope(request)


@router.get("/api/journal")
def api_journal_list(limit: int = Query(200, ge=1, le=1000)):
    """Trade journal (#44): list trades (latest first, capped via ``limit``)
    + stats computed over the full history."""
    from ...agent.journal import trade_journal

    j = trade_journal()
    return {"trades": j.list()[:limit], "stats": j.stats()}


@router.post("/api/journal")
def api_journal_add(payload: dict):
    """Record a closed trade in the journal; pnl and R-multiple are computed.
    Body {symbol, side, entry, exit, qty, risk?, date?, setup?, notes?};
    returns the stored entry incl. the computed pnl and r_multiple."""
    from ...agent.journal import trade_journal

    return trade_journal().add(payload)


@router.delete("/api/journal/{tid}")
def api_journal_delete(tid: str):
    """Delete a journal trade by id; 404 if not found."""
    from ...agent.journal import trade_journal

    if not trade_journal().delete(tid):
        raise HTTPException(status_code=404, detail="Trade not found.")
    return {"ok": True}


@router.get("/api/journal/insights")
def api_journal_insights():
    """Derive knowledge-base insights from the journal, and optionally add them
    to the agent's knowledge base so future briefs account for what works."""
    from ...agent.journal import trade_journal
    from ...agent.knowledge import knowledge_store

    insights = trade_journal().insights()
    added = 0
    for text in insights:
        try:
            knowledge_store().add(text)
            added += 1
        except Exception:  # noqa: BLE001
            pass
    return {"insights": insights, "added_to_knowledge": added}


@router.post("/api/paper/track")
def api_paper_track(payload: dict):
    """Paper-trade a strategy (#67): track its intended position, fill signal
    changes at the close, mark against live quotes, compare vs the backtest."""
    from ...data.paper import paper_book

    try:
        return paper_book().track(
            symbol=str(payload.get("symbol") or ""),
            strategy=str(payload.get("strategy") or "sma_cross"),
            strategy_params=payload.get("strategy_params") or {},
            start=str(payload.get("start") or "2015-01-01"),
            initial_capital=float(payload.get("initial_capital") or 100_000),
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/paper")
def api_paper_list():
    """List paper-trading entries (strategy vs live comparison).
    Returns {entries: [{id, symbol, strategy, cash, qty, avg_cost,
    paper_equity, unrealized_pnl, drift_vs_backtest, ...}]}."""
    from ...data.paper import paper_book

    return {"entries": paper_book().list()}


@router.post("/api/paper/sync")
def api_paper_sync():
    """Re-sync every paper entry against the latest close / live quotes.
    Returns {entries} with refreshed paper_equity, unrealized_pnl and
    backtest drift for each tracked strategy."""
    from ...data.paper import paper_book

    return paper_book().sync_all()


@router.delete("/api/paper/{pid}")
def api_paper_delete(pid: str):
    """Untrack (remove) a paper-trading entry; 404 if not found."""
    from ...data.paper import paper_book

    if not paper_book().untrack(pid):
        raise HTTPException(status_code=404, detail="Paper entry not found.")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Alpaca Markets integration (paper + live) — Portfolio page + agent execution
# ---------------------------------------------------------------------------


def _alpaca_client(paper: bool | None = None):
    import os

    from ...data.alpaca import AlpacaClient

    if str(os.environ.get("AXIOM_BROKER") or "").strip().lower() == "fake":
        from tests.fakes.fake_alpaca import FakeAlpaca

        return FakeAlpaca()
    mode = bool(_m().agent_cfg.alpaca_paper()) if paper is None else paper
    return AlpacaClient(
        api_key=_m().agent_cfg.alpaca_key_for(mode),
        secret=_m().agent_cfg.alpaca_secret_for(mode),
        paper=mode,
    )


def _alpaca_errors(exc: Exception) -> HTTPException:
    from ...data.alpaca import AlpacaError

    if isinstance(exc, AlpacaError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=400, detail=f"Alpaca error: {exc}")


# ---------------------------------------------------------------------------
# Live trade blotter + order log (feature #7)
# ---------------------------------------------------------------------------


@router.get("/api/blotter")
def api_blotter(limit: int = Query(100, ge=1, le=1000), paper: bool | None = Query(None)):
    """Live trade blotter: normalized order log across Alpaca (paper/live) and
    the PaperBook. Returns {orders: [{id, symbol, side, type, qty, filled_qty,
    avg_fill_price, limit_price, status, commission, created, working, partial,
    source, account}], count, working_count, filled_count, partial_count,
    sources, note}. `paper` selects the account mode (None = both)."""
    from ...blotter import blotter

    try:
        return blotter(limit=limit, paper=paper, client_factory=_m()._alpaca_client)
    except Exception as exc:  # noqa: BLE001 — graceful empty state, never a 500
        return {
            "orders": [],
            "count": 0,
            "working_count": 0,
            "filled_count": 0,
            "partial_count": 0,
            "sources": [],
            "note": f"Blotter unavailable: {exc}",
        }


@router.get("/api/blotter/plan-vs-execution")
def api_blotter_plan_vs_execution(paper: bool | None = Query(None), request: Request = None):
    """Plan-vs-execution comparison: intended plan orders vs actual fills.
    Returns per-idea fill and slippage with account and attribution. Historical
    estimates are identified on each row and excluded from the summary metrics."""
    from ...blotter import plan_vs_execution
    from ...core.accounts import current_owner

    try:
        scope = current_owner(request) if request is not None else None
        return plan_vs_execution(client_factory=_m()._alpaca_client, paper=paper, owner=scope)
    except Exception as exc:  # noqa: BLE001 — graceful empty state, never a 500
        return {
            "rows": [],
            "summary": {"ideas": 0, "filled": 0, "partial": 0, "no_fill": 0, "avg_slippage_bps": None},
            "note": f"Plan-vs-execution unavailable: {exc}",
        }


# ---------------------------------------------------------------------------
# Multi-broker aggregation (feature #27)
# ---------------------------------------------------------------------------


@router.get("/api/brokers")
def api_brokers_overview(paper: bool | None = Query(None)):
    """Unified multi-broker overview: per-broker status probes plus aggregate
    totals. Returns {brokers: [{name, status: ok|error, note}], totals:
    {cash, market_value, positions, orders}}. Never raises — graceful empty
    when no brokers are available."""
    from ...brokers import account_summary

    try:
        return account_summary(paper=paper)
    except Exception as exc:  # noqa: BLE001 — graceful empty state, never a 500
        return {
            "brokers": [],
            "totals": {"cash": 0.0, "market_value": 0.0, "positions": 0, "orders": 0},
            "note": f"Broker overview unavailable: {exc}",
        }


@router.get("/api/brokers/positions")
def api_brokers_positions(paper: bool | None = Query(None)):
    """All open positions across every broker, normalized to one canonical
    shape with a broker tag. Returns {positions: [{broker, symbol, qty,
    avg_price, market_value, unrealized_pl, currency, updated_at}], totals:
    {market_value, unrealized_pl, positions}}."""
    from ...brokers import aggregate_positions

    try:
        return aggregate_positions(paper=paper)
    except Exception:  # noqa: BLE001
        return {"positions": [], "totals": {"market_value": 0.0, "unrealized_pl": 0.0, "positions": 0}}


@router.get("/api/brokers/orders")
def api_brokers_orders(limit: int = Query(50, ge=1, le=500), paper: bool | None = Query(None)):
    """Recent orders across every broker, newest first, normalized to one
    canonical shape with a broker tag. Returns {orders: [{broker, id, symbol,
    side, type, qty, filled_qty, avg_fill_price, limit_price, status, created,
    commission}], count}."""
    from ...brokers import aggregate_orders

    try:
        return aggregate_orders(limit=limit, paper=paper)
    except Exception:  # noqa: BLE001
        return {"orders": [], "count": 0}


@router.get("/api/brokers/cash")
def api_brokers_cash(paper: bool | None = Query(None)):
    """Per-broker cash plus the summed total. Returns {brokers: [{name, cash,
    currency}], total}."""
    from ...brokers import aggregate_cash

    try:
        return aggregate_cash(paper=paper)
    except Exception:  # noqa: BLE001
        return {"brokers": [], "total": 0.0}


@router.post("/api/risk/precheck")
def api_risk_precheck(payload: dict):
    """Run the pre-trade risk gate for a proposed trade (#4).

    Body {symbol, side, qty?, entry, stop?, target?, risk_pct?, risk_usd?,
    account_value?, instrument?, multiplier?} with side 'long'|'short'. The ticket
    sends its own `account_value` (or `equity`) and `risk_usd` so the suggested
    quantity is sized against the account the user is looking at, not a larger
    broker balance; `instrument="option_*"` (or `multiplier=100`) prices the premium
    as the max loss. `risk_pct` = % of equity to risk per trade.
    Returns {pass, checks: [{rule, severity, status, message}], suggested_qty}.
    severity 'block' = do not trade; 'warn' = proceed with caution. pass is
    False only when a block check fails. Never 500s: every Alpaca fetch is
    isolated, so the gate still answers (with limited checks) when the
    brokerage is not configured or unreachable.
    """
    from ... import risk as risk_module

    symbol = str(payload.get("symbol") or "").upper()
    side = str(payload.get("side") or "long").lower()
    if side in ("buy", "long"):
        side = "long"
    elif side in ("sell", "short"):
        side = "short"
    else:
        side = "long"
    qty = risk_module._f(payload.get("qty"))
    entry = risk_module._f(payload.get("entry"))
    stop = risk_module._f(payload.get("stop"))
    target = risk_module._f(payload.get("target"))
    risk_pct = risk_module._f(payload.get("risk_pct")) or 1.0
    risk_usd = risk_module._f(payload.get("risk_usd"))
    account_value = risk_module._f(payload.get("account_value") or payload.get("equity"))
    instrument = str(payload.get("instrument") or "").lower()
    # The ticket sends the multiplier explicitly; the instrument name is the fallback.
    multiplier = risk_module._f(payload.get("multiplier"))
    if multiplier is None or multiplier <= 0:
        multiplier = 100.0 if "option" in instrument else 1.0
    if entry is None:
        entry = 0.0
    if stop is None:
        stop = entry

    client = _m()._alpaca_client()
    configured = client.configured
    account = positions = orders = history_1d = history_3m = None
    if configured:
        try:
            account = client.account()
        except Exception:  # noqa: BLE001
            account = None
        try:
            positions = client.positions()
        except Exception:  # noqa: BLE001
            positions = None
        try:
            orders = client.orders(status="all", limit=100)
        except Exception:  # noqa: BLE001
            orders = None
        try:
            history_1d = client.portfolio_history(period="1M", timeframe="1D")
        except Exception:  # noqa: BLE001
            history_1d = None
        try:
            history_3m = client.portfolio_history(period="3M", timeframe="1D")
        except Exception:  # noqa: BLE001
            history_3m = None
    # The ticket's Account value is the basis the user is sizing against. Size the trade on
    # it instead of silently substituting the broker's larger equity; otherwise "use
    # suggested" returns a quantity that fails the ticket's own 1%-of-25k readout
    # (99 shares vs 24). Daily P&L, drawdown and PDT stay on the broker account.
    if risk_usd and risk_usd > 0:
        base = account_value or risk_module._equity(account)
        if base and base > 0:
            risk_pct = risk_usd / float(base) * 100.0
    try:
        result = risk_module.run_precheck(
            symbol=symbol,
            side=side,
            qty=qty,
            entry=entry,
            stop=stop,
            target=target,
            risk_pct=risk_pct,
            configured=configured,
            account=account,
            positions=positions,
            orders=orders,
            history_3m=history_3m,
            history_1d=history_1d,
            multiplier=multiplier,
            equity_override=account_value,
        )
    except Exception as exc:  # noqa: BLE001
        result = {
            "pass": False,
            "checks": [
                {
                    "rule": "internal",
                    "severity": "block",
                    "status": "fail",
                    "message": f"Risk gate error: {exc}",
                }
            ],
            "suggested_qty": None,
        }
    return result


def _ideas_from_source(payload: dict) -> list[dict]:
    """Resolve trade ideas from a plan id, a panel session id, or inline ideas."""
    ideas = payload.get("ideas") or []
    plan_id = str(payload.get("plan_id") or "")
    session_id = str(payload.get("session_id") or "")
    if plan_id:
        from ...agent.plan import plan_store

        plan = plan_store().get(plan_id)
        if plan is None:
            raise HTTPException(status_code=404, detail=f"Plan '{plan_id}' not found.")
        ideas = plan.get("trade_plan") or []
    elif session_id:
        from ...agent.store import session_store

        session = session_store().get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found.")
        ideas = session.get("trade_plan") or []
        if not ideas:
            panel = session.get("panel") or {}
            ideas = (panel.get("consensus") or {}).get("consensus_trade_plan") or []
    return ideas or []


@router.get("/api/alerts")
def api_alerts_list(limit: int = Query(200, ge=1, le=1000)):
    """Intraday alerts (#46): list + event log (both capped via ``limit``;
    newest entries kept) + configured webhooks (#68)."""
    from ...data.alerts import alert_store

    store = alert_store()
    return {
        "alerts": store.list()[:limit],
        "events": store.events()[:limit],
        "webhooks": store.webhooks(),
    }


@router.post("/api/alerts/webhooks")
def api_alerts_add_webhook(payload: dict):
    """Add a webhook (generic or Discord URL) for fired-alert notifications (#68)."""
    from ...data.alerts import alert_store

    try:
        return alert_store().add_webhook(
            str(payload.get("url") or ""), name=str(payload.get("name") or "")
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/alerts")
def api_alerts_add(payload: dict):
    """Create an intraday price alert; returns the stored alert document.
    Body {symbol, condition, value, label?, one_shot?} with condition one of
    price_above|price_below|pct_above|pct_below; response includes the alert's
    id, enabled flag and created_at."""
    from ...data.alerts import alert_store

    try:
        return alert_store().add(
            str(payload.get("symbol") or ""),
            str(payload.get("condition") or ""),
            float(payload.get("value") or 0),
            label=str(payload.get("label") or ""),
            one_shot=bool(payload.get("one_shot", True)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/alerts/webhooks")
def api_alerts_del_webhook(url: str = Query(...)):
    """Remove a configured alert webhook by URL; 404 if not found."""
    from ...data.alerts import alert_store

    if not alert_store().delete_webhook(url):
        raise HTTPException(status_code=404, detail="Webhook not found.")
    return {"ok": True}


@router.post("/api/alerts/check")
def api_alerts_check():
    """Force an alert check now."""
    from ...data.alerts import alert_store

    fired = alert_store().check()
    return {"fired": len(fired), "events": fired}


@router.delete("/api/alerts/{aid}")
def api_alerts_delete(aid: str):
    """Delete an alert by id; 404 if not found."""
    from ...data.alerts import alert_store

    if not alert_store().delete(aid):
        raise HTTPException(status_code=404, detail="Alert not found.")
    return {"ok": True}


@router.get("/api/memos")
def api_memos_list(request: Request):
    """List the caller's research memos (newest first) — the structured
    research-memo layer on top of plans/ideas (feature #5). Returns
    {memos: [{id, symbol, thesis, evidence_trail, catalysts, risks, sizing,
    status, notes, plan_id, created_at, updated_at}]}."""
    from ...memo import list_memos

    return list_memos(scope=_current_scope(request) or None)


@router.get("/api/memos/research-health")
def api_memos_research_health():
    """Research-health dashboard (#5): total memos, counts by status, stale
    memos (not updated in >= 7 days), and incomplete (pending) memos."""
    from ...memo import research_health

    return research_health()


@router.get("/api/memos/{memo_id}")
def api_memo_get(memo_id: str, request: Request):
    """Get a single research memo by id; 404 JSON when missing or not visible."""
    from ...core.accounts import owner_visible
    from ...memo import get_memo

    memo = get_memo(memo_id)
    if memo is None or not owner_visible(memo.get("owner_user"), _current_scope(request)):
        raise HTTPException(status_code=404, detail="Memo not found.")
    return memo


@router.post("/api/memos")
def api_memo_save(payload: dict, request: Request):
    """Create or update a research memo (idempotent by memo_id). Payload: id
    (omitted to create a new one), symbol, thesis, evidence_trail (list of
    citations/sources), catalysts, risks, sizing, status, notes, plan_id."""
    from ...memo import MemoNotFound, save_memo

    try:
        out = save_memo(payload, owner=_current_scope(request))
    except MemoNotFound as exc:
        raise HTTPException(status_code=404, detail="Memo not found.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # A write that did not persist must not answer 200: the memo would silently
    # vanish on the next refresh with nothing in the UI saying it was lost.
    if out.get("persisted") is False:
        raise HTTPException(status_code=500, detail=out.get("error") or "memo could not be saved")
    return out


@router.post("/api/memos/{memo_id}/status")
def api_memo_status(memo_id: str, payload: dict, request: Request):
    """Transition a memo's status to one of watch|research|active|dropped."""
    from ...memo import VALID_STATUSES, update_memo_status

    status = str(payload.get("status") or "")
    if status not in VALID_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="Invalid status '{}'. Allowed: {}.".format(status, ", ".join(VALID_STATUSES)),
        )
    memo = update_memo_status(memo_id, status, owner=_current_scope(request))
    if memo is None:
        raise HTTPException(status_code=404, detail="Memo not found.")
    if memo.get("persisted") is False:
        raise HTTPException(status_code=500, detail=memo.get("error") or "memo status could not be saved")
    return memo


@router.get("/api/scores")
def api_scores(symbols: str = Query(None, description="Comma-separated symbols; defaults to the cached universe.")):
    """AI Stock Score (Kavout-Kai-style composite, 1-99) for one or many symbols.
    Query: symbols (optional, comma-separated; default = cached universe).
    Returns {scores: {symbol: {score, momentum, trend, volatility, volume, factors}},
    generated_at}. Symbols without enough data get score None and are skipped
    gracefully; the endpoint never 500s."""
    from datetime import datetime, timezone

    from ...scores import score_table

    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        # `symbols` arrives as a string via FastAPI, but when the handler is
        # called directly the Query default object shows up — normalize both.
        symbols_str = symbols if isinstance(symbols, str) else None
        explicit = bool(symbols_str and symbols_str.strip())
        sym_list = (
            [s.strip().upper() for s in symbols_str.split(",") if s.strip()]
            if explicit
            else sorted(_m().cache.cached_symbols())
        )
        if not sym_list:
            return {"scores": {}, "generated_at": generated_at}

        ohlcv_map: dict[str, list[dict]] = {}
        for sym in sym_list:
            try:
                # Reuse the existing market-data helper: cache-first, and only
                # auto-download when a caller explicitly asked for a symbol.
                df = _m().get_data(sym, auto_fetch=explicit) if explicit else _m().cache.load(sym)
                if df is None or df.empty:
                    continue
                ohlcv_map[sym] = to_records(df)
            except HTTPException:
                continue
            except Exception:  # noqa: BLE001
                log.warning("Scores: could not load data for %s", sym)
                continue

        return {"scores": score_table(sym_list, ohlcv_map), "generated_at": generated_at}
    except Exception:  # noqa: BLE001
        log.exception("Scores endpoint failed")
        return {"scores": {}, "generated_at": generated_at}


# ---------------------------------------------------------------------------
# Plan grading / equity-curve analytics (closed-loop feedback)
# ---------------------------------------------------------------------------


def _grading_bars_by_symbol(symbols: list[str]) -> dict[str, list[dict]]:
    """Best-effort OHLC records per symbol from the local cache (never fetches,
    never raises). Used for bar-based plan grading and MAE/MFE."""
    out: dict[str, list[dict]] = {}
    seen: set[str] = set()
    for sym in symbols or []:
        sym = str(sym or "").upper().strip()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        try:
            df = _m().cache.load(sym)
            if df is not None and len(df):
                out[sym] = to_records(df)
        except Exception:  # noqa: BLE001
            continue
    return out


def _grading_load_plans(limit: int = 200) -> list[dict]:
    """Full plan documents (with trade_plan) newest first, best effort."""
    from ...agent.plan import plan_store

    store = plan_store()
    out = []
    for p in store.list(limit=limit):
        full = store.get(p["id"])
        if full is not None:
            out.append(full)
    return out


def _grading_overview_payload() -> dict:
    """Grade every plan idea, group by strategy, and return per-strategy +
    overall analytics plus the raw graded ideas (closed only)."""
    from ...agent.journal import trade_journal
    from ...grading import grade_plan, strategy_curves

    plans = _grading_load_plans()
    trades = trade_journal().list()
    symbols = list({str(i.get("symbol") or "").upper() for p in plans for i in (p.get("trade_plan") or []) if i.get("symbol")})
    bars_by_symbol = _grading_bars_by_symbol(symbols)
    result = strategy_curves(plans, trades, bars_by_symbol)

    # per-plan rollup (one row per plan, its closed ideas only)
    rows = []
    for p in plans:
        entries = []
        for idea in p.get("trade_plan") or []:
            ctx = dict(idea)
            ctx["plan_id"] = str(idea.get("plan_id") or p.get("id") or "")
            ctx.setdefault("date", p.get("date"))
            ctx.setdefault("ts", p.get("ts"))
            ctx.setdefault("kind", p.get("kind"))
            g = grade_plan(ctx, trades, bars_by_symbol.get(str(idea.get("symbol") or "").upper()))
            if g.get("outcome") in ("win", "loss"):
                entries.append(g)
        if entries:
            r_all = [r for r in (g.get("r_multiple") for g in entries) if r is not None]
            rows.append(
                {
                    "plan_id": p.get("id"),
                    "title": p.get("title"),
                    "date": p.get("date"),
                    "n_ideas": len(entries),
                    "wins": sum(1 for g in entries if g["outcome"] == "win"),
                    "avg_r": round(sum(r_all) / len(r_all), 4) if r_all else None,
                    "total_r": round(sum(r_all), 4),
                }
            )

    result["plans"] = rows
    return result


@router.get("/api/grading/overview")
def api_grading_overview():
    """Plan grading overview: per-strategy hit rate, expectancy, avg R, total R
    and cumulative-R curves from graded (closed) plan ideas, plus an overall
    aggregate and a per-plan rollup. Returns {strategies, plans, overall,
    generated_at}. Never 500s — on any failure it returns empty analytics with
    an error field."""
    generated_at = time.strftime("%Y-%m-%d %H:%M")
    try:
        result = _grading_overview_payload()
        result["generated_at"] = generated_at
        return result
    except Exception as exc:  # noqa: BLE001
        log.exception("Grading overview failed")
        return {
            "strategies": [],
            "plans": [],
            "overall": {},
            "generated_at": generated_at,
            "error": f"Grading failed: {exc}",
        }


@router.get("/api/grading/plan/{plan_id}")
def api_grading_plan(plan_id: str):
    """Grade a single saved plan's trade ideas: per-idea hit, R-multiple,
    MAE/MFE and outcome plus a summary. 404 if the plan doesn't exist;
    otherwise never 500s."""
    from ...agent.journal import trade_journal
    from ...agent.plan import plan_store
    from ...grading import grade_plan

    try:
        plan = plan_store().get(plan_id)
    except Exception:  # noqa: BLE001
        plan = None
    if plan is None:
        raise HTTPException(status_code=404, detail="Plan not found.")

    generated_at = time.strftime("%Y-%m-%d %H:%M")
    try:
        trades = trade_journal().list()
        symbols = [str(i.get("symbol") or "").upper() for i in (plan.get("trade_plan") or [])]
        bars_by_symbol = _grading_bars_by_symbol(symbols)

        ideas = []
        for idea in plan.get("trade_plan") or []:
            ctx = dict(idea)
            ctx["plan_id"] = str(idea.get("plan_id") or plan_id)
            ctx.setdefault("date", plan.get("date"))
            ctx.setdefault("ts", plan.get("ts"))
            ctx.setdefault("kind", plan.get("kind"))
            g = grade_plan(ctx, trades, bars_by_symbol.get(str(idea.get("symbol") or "").upper()))
            ideas.append(g)

        closed = [g for g in ideas if g.get("outcome") in ("win", "loss")]
        r_all = [r for r in (g.get("r_multiple") for g in closed) if r is not None]
        summary = {
            "n_ideas": len(ideas),
            "resolved": len(closed),
            "open": sum(1 for g in ideas if g["outcome"] == "open"),
            "unresolved": sum(1 for g in ideas if g["outcome"] == "unresolved"),
            "wins": sum(1 for g in closed if g["outcome"] == "win"),
            "losses": sum(1 for g in closed if g["outcome"] == "loss"),
            "win_rate": round(sum(1 for g in closed if g["outcome"] == "win") / len(closed), 4) if closed else None,
            "avg_r": round(sum(r_all) / len(r_all), 4) if r_all else None,
            "total_r": round(sum(r_all), 4),
        }
        return {
            "plan_id": plan_id,
            "title": plan.get("title"),
            "date": plan.get("date"),
            "generated_at": generated_at,
            "ideas": ideas,
            "summary": summary,
        }
    except Exception as exc:  # noqa: BLE001
        log.exception("Grading plan %s failed", plan_id)
        return {
            "plan_id": plan_id,
            "title": plan.get("title"),
            "date": plan.get("date"),
            "generated_at": generated_at,
            "ideas": [],
            "summary": {},
            "error": f"Grading failed: {exc}",
        }


# ---------------------------------------------------------------------------
# Feature #9: persistent watchlists with AI triggers — moved to
# app/modules/watchlists/ (module registry pilot, wave W1-B). The same paths
# are served via that module's APIRouter, included near the top of this file.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Transaction Cost Analysis (TCA) — feature #19
# ---------------------------------------------------------------------------


def _tca_bars_for_symbol(symbol: str, days: int = 30) -> list[dict] | None:
    """Best-effort OHLC bars for one symbol for TCA.

    Prefers intraday bars (arrival/VWAP are most meaningful intraday). If no
    intraday data is cached we fall back to the daily bars from the local
    cache (arrival = the open of the fill's trading day, or prior close).
    Never fetches from the network and never raises.
    """
    symbol = str(symbol or "").upper().strip()
    if not symbol:
        return None
    try:
        intraday = _m().cache.load_intraday(symbol, "15m")
        if intraday is not None and len(intraday):
            df = intraday
            if days > 0 and len(df):
                cutoff = df.index.max() - pd.Timedelta(days=int(days))
                df = df[df.index >= cutoff]
            return to_intraday_records(df)
    except Exception:  # noqa: BLE001
        pass
    try:
        daily = _m().cache.load(symbol)
        if daily is not None and len(daily):
            df = daily
            if days > 0 and len(df):
                cutoff = df.index.max() - pd.Timedelta(days=int(days))
                df = df[df.index >= cutoff]
            return to_records(df)
    except Exception:  # noqa: BLE001
        pass
    return None


def _tca_filled_orders(client, days: int = 30) -> list[dict]:
    """Pull filled orders from Alpaca within the lookback window."""
    orders = client.orders(status="filled", limit=500)
    out = []
    cutoff_ts = time.time() - days * 86400.0
    for o in orders:
        filled_at = o.get("filled_at")
        if filled_at:
            try:
                ts = time.mktime(time.strptime(str(filled_at)[:19], "%Y-%m-%dT%H:%M:%S"))
            except (ValueError, OSError):
                ts = time.time()
            if ts < cutoff_ts:
                continue
        if o.get("filled_avg_price") is None or not o.get("symbol"):
            continue
        out.append(o)
    return out


@router.get("/api/tca/orders")
def api_tca_orders(days: int = Query(30, ge=1, le=365), paper: bool | None = Query(None)):
    """Per-order Transaction Cost Analysis rows for recent filled orders.

    Each row compares the fill price to the arrival price and the day's VWAP
    (slippage $ and bps). Uses Alpaca filled orders; bar data comes from the
    local intraday cache (falling back to daily bars). Never 500s — returns an
    empty list when there is nothing to analyze.
    """

    try:
        client = _m()._alpaca_client(paper)
        orders = _tca_filled_orders(client, days)
    except Exception as exc:  # noqa: BLE001
        log.exception("TCA orders failed")
        return {"orders": [], "error": f"Could not load fills: {exc}"}

    from ...tca import analyze_order

    bars_map: dict[str, list[dict]] = {}
    rows = []
    for o in orders:
        sym = str(o.get("symbol") or "").upper()
        if sym not in bars_map:
            bars_map[sym] = _m()._tca_bars_for_symbol(sym, days)
        rows.append(analyze_order(o, bars_map.get(sym)))
    return {"orders": rows, "orders_analyzed": len(rows), "error": None}


@router.get("/api/tca/overview")
def api_tca_overview(days: int = Query(30, ge=1, le=365), paper: bool | None = Query(None)):
    """TCA overview: aggregate slippage across recent filled orders.

    Returns {orders_analyzed, total_filled_value, total_slippage,
    avg_slippage_bps, by_symbol, by_side, generated_at}. Pulls filled orders
    from Alpaca and analyzes as many as have bar data. Never 500s — returns an
    empty structure when there are no orders.
    """

    generated_at = time.strftime("%Y-%m-%d %H:%M")
    try:
        client = _m()._alpaca_client(paper)
        orders = _tca_filled_orders(client, days)
    except Exception as exc:  # noqa: BLE001
        log.exception("TCA overview failed")
        return {
            "orders_analyzed": 0,
            "total_filled_value": 0,
            "total_slippage": 0,
            "avg_slippage_bps": None,
            "by_symbol": [],
            "by_side": [],
            "generated_at": generated_at,
            "error": f"Could not load fills: {exc}",
        }

    from ...tca import analyze_order, tca_overview

    bars_map: dict[str, list[dict]] = {}
    rows = []
    for o in orders:
        sym = str(o.get("symbol") or "").upper()
        if sym not in bars_map:
            bars_map[sym] = _m()._tca_bars_for_symbol(sym, days)
        rows.append(analyze_order(o, bars_map.get(sym)))

    overview = tca_overview(rows, bars_map)
    overview["generated_at"] = generated_at
    overview["error"] = None
    return overview


# ---------------------------------------------------------------------------
# P&L attribution (FundCount / Bloomberg-PORT style) — feature #6
# ---------------------------------------------------------------------------


@router.get("/api/attribution")
def api_attribution(days: int = Query(30, ge=1, le=365)):
    """P&L attribution over actual trade/journal history: realized P&L broken
    down by symbol, strategy, plan, and sector, plus a plan-vs-ad-hoc split.
    Returns {by_symbol, by_plan, by_strategy, by_sector, plan_vs_adhoc,
    totals, generated_at}. Never 500s — returns an empty structure when there
    is no data."""
    from ...agent.journal import trade_journal
    from ...agent.plan import plan_store
    from ...attribution import attribution_overview

    generated_at = time.strftime("%Y-%m-%d %H:%M")
    empty = {
        "by_symbol": [],
        "by_plan": [],
        "by_strategy": [],
        "by_sector": [],
        "plan_vs_adhoc": {"plan": {"pnl": 0, "n": 0}, "adhoc": {"pnl": 0, "n": 0}},
        "totals": {
            "total_pnl": 0,
            "n_trades": 0,
            "n_wins": 0,
            "win_rate": None,
            "period_days": days,
            "start": "",
            "end": "",
        },
        "generated_at": generated_at,
    }
    try:
        trades = trade_journal().list()
        store = plan_store()
        plans = []
        for p in store.list(limit=200):
            full = store.get(p["id"])
            if full is not None:
                plans.append(full)
        result = attribution_overview(trades, plans, period_days=days)
        result["generated_at"] = generated_at
        return result
    except Exception as exc:  # noqa: BLE001
        log.exception("Attribution failed")
        empty["error"] = f"Attribution failed: {exc}"
        return empty


# ---------------------------------------------------------------------------
# Drawdown & daily-loss dashboard (Feature #8)
# ---------------------------------------------------------------------------


@router.get("/api/drawdown")
def api_drawdown(days: int = Query(90, ge=7, le=365), paper: bool | None = Query(None)):
    """FTMO/Topstep-style drawdown + daily-loss dashboard (Feature #8).

    Reuses the existing Alpaca portfolio_history equity source (no parallel
    fetch path) over a rolling window. Query: ``days`` (7..365, default 90) and
    ``paper`` (defaults to the configured account). Returns
    ``{metrics, alerts, curve, thresholds, generated_at}``; when Alpaca is not
    configured, returns a graceful ``metrics: null`` payload with an explanatory
    alert instead of erroring.
    """
    from datetime import datetime, timezone

    from ... import drawdown as dd

    # Map requested days to the closest Alpaca portfolio-history period.
    period = "1M"
    if days <= 30:
        period = "1M"
    elif days <= 90:
        period = "3M"
    elif days <= 180:
        period = "6M"
    else:
        period = "1Y"

    client = _m()._alpaca_client(paper)
    if not client.configured:
        return {
            "metrics": None,
            "alerts": [
                {
                    "metric": "brokerage",
                    "value": None,
                    "threshold": None,
                    "severity": "warn",
                    "message": "Alpaca brokerage is not configured — connect API keys (Settings -> Alpaca) to see drawdown & daily-loss metrics.",
                }
            ],
            "curve": [],
            "thresholds": dd.DEFAULT_THRESHOLDS,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    try:
        hist = client.portfolio_history(period=period, timeframe="1D")
    except Exception as exc:  # noqa: BLE001
        log.exception("Drawdown fetch failed")
        return {
            "metrics": None,
            "alerts": [
                {
                    "metric": "brokerage",
                    "value": None,
                    "threshold": None,
                    "severity": "warn",
                    "message": f"Could not fetch equity history: {exc}",
                }
            ],
            "curve": [],
            "thresholds": dd.DEFAULT_THRESHOLDS,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    series = [
        {"equity": p.get("equity"), "timestamp": p.get("t")}
        for p in (hist.get("points") or [])
        if p.get("equity") is not None
    ]
    metrics = dd.compute_drawdown(series)
    alerts_out = dd.alerts(metrics)
    return {
        "metrics": metrics,
        "alerts": alerts_out,
        "curve": metrics["curve"],
        "thresholds": dd.DEFAULT_THRESHOLDS,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# Earnings + News AI summaries (feature #3) — appended routes (do not move)
# ---------------------------------------------------------------------------


@router.get("/api/earnings/{symbol}/summary")
def api_earnings_summary(symbol: str):
    """AI summary of a symbol's latest earnings event (feature #3).

    Reuses the research agent's news fetch + LLM client. Always returns a
    JSON-safe dict; degrades to a partial result on LLM failure / no news.
    """
    from datetime import datetime, timezone

    from ...earnings import earnings_summary

    try:
        return earnings_summary(symbol)
    except Exception as exc:  # noqa: BLE001
        log.exception("earnings summary failed for %s", symbol)
        return {
            "symbol": (symbol or "").upper(),
            "earnings_date": None,
            "summary": "",
            "sentiment": None,
            "key_points": [],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "note": f"Could not build an AI summary: {exc}",
        }


@router.get("/api/earnings/{symbol}/news")
def api_earnings_news_sentiment(symbol: str):
    """LLM-graded sentiment over a symbol's recent news (feature #3).

    Returns {symbol, sentiment, score, headline, top_articles, generated_at}.
    Falls back to a heuristic label when the LLM is unavailable.
    """
    from datetime import datetime, timezone

    from ...earnings import news_sentiment

    try:
        return news_sentiment(symbol)
    except Exception as exc:  # noqa: BLE001
        log.exception("earnings news sentiment failed for %s", symbol)
        return {
            "symbol": (symbol or "").upper(),
            "sentiment": None,
            "score": None,
            "headline": "",
            "top_articles": [],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "note": f"Could not grade news sentiment: {exc}",
        }


@router.get("/api/earnings/{symbol}/news/raw")
def api_earnings_news_raw(symbol: str, limit: int = Query(10, ge=1, le=50)):
    """Raw recent news for a symbol (feature #3).

    Returns a JSON-safe list of {title, source, published_at, url, summary};
    an empty list when no news is available.
    """

    from ...earnings import recent_news

    try:
        return recent_news(symbol, limit=limit)
    except Exception as exc:  # noqa: BLE001
        log.exception("earnings raw news failed for %s", symbol)
        return {"symbol": (symbol or "").upper(), "news": [], "note": f"News unavailable: {exc}"}


# ---------------------------------------------------------------------------
# Correlation & concentration monitor (feature #21) — appended route (do not move)
# ---------------------------------------------------------------------------


@router.get("/api/risk/correlation")
def api_risk_correlation(days: int = Query(60, ge=2, le=365)):
    """Hedge-fund-style risk monitor (feature #21): correlation heatmap of open
    positions, net sector exposure, and single-name % concentration caps.

    Reads open positions + equity via Alpaca and computes:
      - ``position_summary``: per-position exposure with >20% single-name alerts
      - ``sector_exposure``: per-sector aggregates with >30% concentration alerts
      - ``correlation_matrix``: pairwise Pearson over the last ``days`` bars
      - ``high_correlations``: pairs above 0.8 (with direction)
      - ``concentration_alerts``: combined name + sector breaches
    When Alpaca is not configured (or data is missing) it returns a graceful
    structure with a ``note`` instead of erroring — never a 500.
    """
    from datetime import datetime, timezone

    from ...correlation import (
        DEFAULT_CORR_THRESHOLD,
        DEFAULT_NAME_CAP_PCT,
        DEFAULT_SECTOR_CAP_PCT,
        _f,
        correlation_matrix,
        high_correlations,
        position_summary,
        price_map_for_symbols,
        sector_exposure,
    )

    generated_at = datetime.now(timezone.utc).isoformat()
    client = _m()._alpaca_client()
    if not client.configured:
        return {
            "position_summary": {"positions": [], "n_positions": 0, "total_invested": 0.0, "name_concentration": [], "alerts": []},
            "sector_exposure": {"sectors": [], "n_sectors": 0, "total_market_value": 0.0, "top_sector": None, "alerts": []},
            "correlation_matrix": {"symbols": [], "matrix": [], "n_bars": 0, "n_usable": 0},
            "high_correlations": [],
            "concentration_alerts": [],
            "equity": None,
            "generated_at": generated_at,
            "note": "Alpaca brokerage is not configured — connect API keys (Settings -> Alpaca) to run the correlation & concentration monitor.",
        }

    try:
        positions = client.positions()
        equity = _f(client.account().get("equity"))
    except Exception as exc:  # noqa: BLE001
        log.exception("correlation monitor: Alpaca fetch failed")
        return {
            "position_summary": {"positions": [], "n_positions": 0, "total_invested": 0.0, "name_concentration": [], "alerts": []},
            "sector_exposure": {"sectors": [], "n_sectors": 0, "total_market_value": 0.0, "top_sector": None, "alerts": []},
            "correlation_matrix": {"symbols": [], "matrix": [], "n_bars": 0, "n_usable": 0},
            "high_correlations": [],
            "concentration_alerts": [],
            "equity": None,
            "generated_at": generated_at,
            "note": f"Could not fetch Alpaca positions/equity: {exc}",
        }

    positions = positions or []
    equity = _f(equity)

    summary = position_summary(positions, equity)
    sectors = sector_exposure(positions, equity)
    symbols = [p["symbol"] for p in summary["positions"] if p["symbol"] != "?"]

    cm: dict = {"symbols": [], "matrix": [], "n_bars": 0, "n_usable": 0}
    price_map: dict[str, list[float]] = {}
    if symbols:
        try:
            price_map = price_map_for_symbols(symbols, days=days)
        except Exception:  # noqa: BLE001
            log.exception("correlation monitor: price fetch failed")
            price_map = {}
        try:
            cm = correlation_matrix(symbols, price_map, n_bars=days)
        except Exception as exc:  # noqa: BLE001
            log.exception("correlation monitor: matrix failed")
            cm = {"symbols": [], "matrix": [], "n_bars": 0, "n_usable": 0, "note": f"Correlation matrix unavailable: {exc}"}

    try:
        high = high_correlations(cm, threshold=DEFAULT_CORR_THRESHOLD)
    except Exception:  # noqa: BLE001
        high = []

    concentration_alerts = (summary.get("alerts") or []) + (sectors.get("alerts") or [])
    concentration_alerts = list(concentration_alerts)

    return {
        "position_summary": summary,
        "sector_exposure": sectors,
        "correlation_matrix": cm,
        "high_correlations": high,
        "concentration_alerts": concentration_alerts,
        "equity": equity,
        "generated_at": generated_at,
        "caps": {
            "name_pct": DEFAULT_NAME_CAP_PCT,
            "sector_pct": DEFAULT_SECTOR_CAP_PCT,
            "corr_threshold": DEFAULT_CORR_THRESHOLD,
            "bars": days,
        },
    }


@router.get("/api/coach")
def api_coach_report(days: int = Query(30, ge=1, le=365)):
    """AI Coach (feature #18): behavioral coaching report from the journal.

    Reads the user's trade journal and reports behavioral leaks (revenge
    trading, early exits, overtrading, weak hours) with concrete evidence,
    then narrates the top findings in a supportive coach_note when an LLM is
    available. Returns {stats, findings, coach_note, note, generated_at}.
    Never 500s — returns empty/rule-based output when there is no data or the
    live model is unavailable.
    """
    from datetime import datetime, timezone

    from ...agent.journal import trade_journal
    from ...journal_coach import coach_report as run_coach

    try:
        trades = trade_journal().list() or []
    except Exception:  # noqa: BLE001
        log.exception("coach: journal read failed")
        return {
            "stats": {},
            "findings": [],
            "coach_note": None,
            "note": "Could not read the journal.",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
    try:
        return run_coach(trades, notes=[], days=days)
    except Exception as exc:  # noqa: BLE001
        log.exception("coach: report generation failed")
        return {
            "stats": {},
            "findings": [],
            "coach_note": None,
            "note": f"Coaching report unavailable: {exc}",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }


# ---------------------------------------------------------------------------
# Investor / performance reporting (feature #16) — appended route (do not move)
# ---------------------------------------------------------------------------


@router.get("/api/report/performance")
def api_report_performance(period: str = Query("monthly"), paper: bool | None = Query(None)):
    """Investor-style performance report (feature #16): headline returns, CAGR,
    benchmark vs SPY, trade stats, max drawdown, P&L attribution and a monthly
    returns table over monthly / quarterly / YTD / all-time windows.

    Reads the Alpaca equity curve (same source as the Drawdown dashboard), the
    trade journal, saved plans (for attribution) and cached SPY history. Never
    500s — returns a graceful structured payload with a ``note`` when any data
    source is missing or unavailable.
    """
    from datetime import datetime, timezone

    from ...reporting import performance_report

    try:
        report = performance_report(period=period, paper=paper)
        report["error"] = None
        return report
    except Exception as exc:  # noqa: BLE001
        log.exception("Performance report failed")
        return {
            "period": (period or "monthly").lower(),
            "period_label": "Report",
            "date_range": {"start": None, "end": None},
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "total_return": None,
            "cagr": None,
            "start_equity": None,
            "end_equity": None,
            "benchmark": {
                "symbol": "SPY",
                "spy_return": None,
                "excess_return": None,
                "note": "Performance report unavailable.",
            },
            "stats": {
                "n_trades": 0,
                "win_rate": None,
                "avg_r": None,
                "profit_factor": None,
                "max_drawdown": None,
            },
            "attribution": {"top_symbols": [], "top_plans": [], "plan_vs_adhoc": None, "totals": None},
            "monthly_returns": [],
            "note": "",
            "error": f"Performance report unavailable: {exc}",
        }


# ---------------------------------------------------------------------------
# Live-book stress tests & scenario analysis (feature #22) — appended routes (do not move)
# NOTE: distinct from /api/backtest/stress (analytics.stress_test on a
# HISTORICAL backtest). These endpoints stress the CURRENT open book today.
# ---------------------------------------------------------------------------


def _stressbook_empty(note: str, generated_at: str) -> dict:
    """Graceful empty payload shared by both stressbook routes."""
    return {
        "scenarios": [],
        "expected_shortfall": {"projected_pnl": None, "projected_pnl_pct": None, "n_scenarios": 0, "note": None},
        "book": {
            "positions": [],
            "n_positions": 0,
            "gross_exposure": 0.0,
            "net_delta": 0.0,
            "total_invested": 0.0,
            "name_concentration": [],
            "sector_exposure": {"sectors": [], "n_sectors": 0, "total_market_value": 0.0, "top_sector": None, "alerts": []},
        },
        "equity": None,
        "note": note,
        "generated_at": generated_at,
    }


@router.get("/api/risk/stressbook")
def api_risk_stressbook(paper: bool | None = Query(None)):
    """Stress-test the CURRENT open book (feature #22): run the built-in
    default scenarios (broad market -10%, SPY -5%, sector beta hit -8%,
    risk-off -15%, all stops gap through) against today's open positions and
    project the P&L impact in $ and % of equity.

    Reads the live Alpaca book (positions + equity) via the existing data
    layer. Returns ``{book, equity, scenarios, expected_shortfall, note,
    generated_at}``. When Alpaca is not configured or there are no open
    positions, returns a graceful empty payload — never a 500.
    """
    from datetime import datetime, timezone

    from ...stressbook import stress_book

    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        return stress_book(paper=paper)
    except Exception as exc:  # noqa: BLE001
        log.exception("stressbook: default scenarios failed")
        return _stressbook_empty(f"Stress-book analysis unavailable: {exc}", generated_at)


@router.post("/api/risk/stressbook")
def api_risk_stressbook_custom(payload: StressBookRequest):
    """Evaluate CUSTOM stress scenarios against the CURRENT open book
    (feature #22). Body ``{paper, scenarios: [...]}`` — each string is parsed
    best-effort (e.g. "SPY -5%", "crash -20%", "all stops gap through") and
    projected onto today's positions. Same graceful-empty contract as the GET.
    """
    from datetime import datetime, timezone

    from ...stressbook import stress_book

    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        return stress_book(paper=payload.paper, scenarios=payload.scenarios)
    except Exception as exc:  # noqa: BLE001
        log.exception("stressbook: custom scenarios failed")
        return _stressbook_empty(f"Stress-book analysis unavailable: {exc}", generated_at)


# ---------------------------------------------------------------------------
# Event calendar + plan/watchlist overlap alerts (feature #23) — appended route
# ---------------------------------------------------------------------------


@router.get("/api/events")
def api_events(
    days: int = Query(30, ge=1, le=90),
    paper: bool | None = Query(None),
    past_days: int = Query(90, ge=0, le=365),
):
    """Forward event calendar + plan/watchlist overlap alerts (feature #23).

    A Bloomberg-CAL-style forward calendar of market-moving events: earnings
    dates (yfinance + news inference reusing app.earnings), a curated macro
    calendar (Fed/CPI/NFP/claims, approx dates), and projected ex-dividend
    dates — with highlighted alerts when an OPEN plan or a watchlist symbol
    holds through an event, so a trade thesis isn't blindsided by an earnings
    print. Query: ``days`` (1..90, default 30), ``past_days`` (0..365, default 90) and ``paper`` (defaults to the
    configured Alpaca mode for position symbols). Returns
    {events: [{date, type, symbol?, name, note, source}], alerts: [{event,
    plans, watchlists, message}], generated_at, window_days, past_days, note}. Every
    source degrades to empty lists + a note — never a 500.
    """
    from datetime import datetime, timezone

    from ...events import event_payload

    try:
        return event_payload(days=days, paper=paper, past_days=past_days)
    except Exception as exc:  # noqa: BLE001
        log.exception("events calendar failed")
        return {
            "events": [],
            "alerts": [],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "window_days": days,
            "note": f"Event calendar unavailable: {exc}",
        }
