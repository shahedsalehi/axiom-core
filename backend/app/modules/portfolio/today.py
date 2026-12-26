"""The Today aggregate (plan P3-1): one call that answers "what do I do right now?".

The page composes; it does not re-implement. Everything here is already computed by
`app.portfolio` and `app.execution` — this endpoint only gathers it so the landing page makes
one round trip instead of eight.
"""

from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Query, Request



router = APIRouter(prefix="/api")

log = logging.getLogger("axiom.today")


def _scope(request: Request) -> str:
    try:
        from ...main import _current_user

        user = _current_user(request)
        if not user:
            return ""
        return str(user.get("username") or user.get("id") or "")
    except Exception:  # noqa: BLE001
        return ""


@router.get("/today")
def api_today(request: Request, fx_cad_usd: float | None = Query(None, gt=0)):
    """Everything the Today page needs: mode/halt, NAV, bucket allocation, position flags,
    the pace signal, and the newest desk plan.

    Never 500s on a broker problem: unavailable sections come back empty with a `notes` entry,
    because a landing page that fails closed is worse than one that says "Alpaca is not
    configured".
    """
    from ...execution import state as exec_state
    from ...data.market_hours import latest_completed_session_date
    from ...portfolio import ledger as ledger_mod
    from ...portfolio.allocation import snapshot
    from ...portfolio.context import broker_context, earnings_map, option_dte_map, resolve_mode
    from ...portfolio.policy import load as load_policy
    from ...portfolio.monitor import evaluate as monitor_eval

    owner = _scope(request)
    notes: list[str] = []
    policy = load_policy(owner)
    mode = resolve_mode(policy)
    ledger = ledger_mod.ledger_store()
    rows = ledger.list(status=None, owner=owner or None, limit=500)
    open_rows = [
        r
        for r in rows
        if str(r.get("status")) in ("open", "pending", "closing")
        and str(r.get("account_mode") or "paper") == mode
    ]

    ctx = broker_context(mode)
    equity = ctx.get("equity")
    stop_symbols = ctx.get("stop_symbols")  # set | None (None = unknown, not "no stops")
    if not ctx.get("configured"):
        notes.append("Alpaca is not configured — size and stop checks are limited.")
    elif ctx.get("error"):
        notes.append(f"Broker partially unavailable: {ctx['error']}")

    quotes: dict[str, float] = {}
    try:
        from ...data.fetcher import get_quotes

        syms = sorted({str(r.get("symbol")) for r in open_rows if r.get("symbol")})
        for q in get_quotes(syms) or []:
            if q.get("price"):
                quotes[str(q["symbol"]).upper()] = float(q["price"])
    except Exception:  # noqa: BLE001
        notes.append("Quotes unavailable — the monitor ran without live prices.")
    # Options need their own mark: get_quotes cannot price an OCC symbol (Q3-5).
    if ctx.get("client") is not None:
        try:
            from ...portfolio.context import option_quote_map

            quotes.update(option_quote_map(ctx["client"], [str(r.get("symbol")) for r in open_rows]))
        except Exception:  # noqa: BLE001
            pass

    from ...execution.oms import open_risk_pct, trades_this_week
    from ...portfolio.nav import nav_for_sizing

    trades = trades_this_week(ledger, owner, policy)
    nav = nav_for_sizing(
        open_rows,
        account_equity=float(equity) if equity else None,
        policy=policy,
        fx=fx_cad_usd,
    )
    # One FX rate for both NAV and the bucket bands. Passing 1.0 here while nav used the
    # cache/policy rate made a CAD holding appear at par in the allocation but not in NAV.
    nav_snapshot = nav["snapshot"]
    resolved_fx = float(nav_snapshot.get("fx_cad_usd") or 1.0)
    nav["fx_cad_usd"] = resolved_fx
    nav["fx_source"] = nav_snapshot.get("fx_source") or ""
    nav["household_nav"] = nav_snapshot["household_nav"]
    snap = snapshot(
        open_rows,
        equity=float(nav["risk_nav"] or 0.0) or None,
        policy=policy,
        trades_this_week=trades,
        fx_cad_usd=resolved_fx,
    )

    equity_for_risk = float(nav["risk_nav"] or 0.0)
    snap["trades_this_week"] = trades
    snap["open_risk_pct"] = open_risk_pct(ledger, equity_for_risk, owner) if equity_for_risk else snap.get("open_risk_pct")

    flags = monitor_eval(
        open_rows,
        quotes=quotes,
        policy=policy,
        stop_symbols=stop_symbols,
        option_dte=option_dte_map([str(r.get("symbol")) for r in open_rows]),
        earnings_in_days=earnings_map([str(r.get("symbol")) for r in open_rows]),
    )

    from ...portfolio import health as health_mod
    from ...portfolio import stance as stance_mod

    earnings = earnings_map([str(r.get("symbol")) for r in open_rows])
    verdicts = health_mod.evaluate_book(open_rows, quotes=quotes, earnings_in_days=earnings)
    stance_now = stance_mod.current(owner)

    st = exec_state.state(owner)
    is_armed, armed_why = exec_state.armed(owner)
    live_enabled = False
    try:
        from ...agent.config import AgentConfig

        live_enabled = AgentConfig().alpaca_live_enabled()
    except Exception:  # noqa: BLE001
        pass

    latest_plan = None
    try:
        from ...agent.plan import plan_store
        from ...agent.store import make_idea_id

        store = plan_store()
        for plan in store.list(limit=15, owner=owner):
            if plan.get("kind") == "desk":
                detail = store.get(plan["id"])
                if not detail or (detail.get("account_mode") or "paper") != mode:
                    continue
                from ...execution.oms import recorded_idea_skip_reason

                saved_ideas = detail.get("trade_plan") or []
                ideas = []
                for index, idea in enumerate(saved_ideas[:6], start=1):
                    ideas.append(
                        {
                            "review_idea_id": idea.get("idea_id") or make_idea_id(
                                detail.get("session_id") or detail["id"], index,
                            ),
                            "symbol": idea.get("symbol"),
                            "action": idea.get("action") or "open",
                            "instrument": idea.get("instrument"),
                            "bucket": idea.get("bucket"),
                            "setup_type": idea.get("setup_type"),
                            "entry": idea.get("entry"),
                            "stop": idea.get("stop"),
                            "target": idea.get("target"),
                            "fraction": idea.get("fraction"),
                            "new_stop": idea.get("new_stop"),
                            "ledger_id": idea.get("ledger_id"),
                            "horizon_days": idea.get("horizon_days"),
                            "conviction": idea.get("conviction"),
                            "thesis": (idea.get("thesis") or "")[:300],
                            "rejected_reason": idea.get("rejected_reason") or "",
                            "skip_reason": recorded_idea_skip_reason(idea),
                            "computed": idea.get("computed") or {},
                            "screen_evidence": idea.get("screen_evidence"),
                            "evidence_gaps": idea.get("evidence_gaps") or [],
                            "idea": idea,
                        }
                    )
                latest_plan = {
                    "id": plan.get("id"),
                    "title": plan.get("title"),
                    "date": plan.get("date"),
                    "n_ideas": plan.get("n_ideas"),
                    "n_for_order_review": sum(not recorded_idea_skip_reason(idea) for idea in saved_ideas),
                    "ideas": ideas,
                    "held_position_reviews": detail.get("held_position_reviews"),
                }
                review_notes = {
                    "missing_verdict": "The Desk Run did not provide an open-position verdict for {}.",
                    "conflicting_verdicts": "The Desk Run gave multiple verdicts for the same {} position.",
                    "rejected_verdict": "The Desk Run verdict for {} needs review after being refused.",
                }
                for review in detail.get("held_position_reviews") or []:
                    if message := review_notes.get(review["status"]):
                        notes.append(message.format(review["symbol"]))
                for idea in detail.get("trade_plan") or []:
                    if idea.get("action") not in ("open", "add") and idea.get("evidence_gaps") and idea.get("symbol"):
                        notes.append(f"Desk research for {idea['symbol']} is incomplete. "
                                     "Missing: " + ", ".join(idea["evidence_gaps"]) + ".")
                break
    except Exception:  # noqa: BLE001
        pass

    # Q3-4: swap advice, only when the bucket is full or the pace bar blocks the idea.
    swaps: list[dict] = []
    try:
        from ...engine.setup_stats import digest as _measured_digest
        from ...engine.setup_stats import load as _load_measured
        from ...portfolio import swap as _swap

        open_ideas = [
            i.get("idea") or {}
            for i in ((latest_plan or {}).get("ideas") or [])
            if (i.get("action") or "open") in ("open", "add")
        ]
        by_id = {str(r.get("id")): r for r in open_rows}
        enriched_verdicts = [
            {**v, "setup_type": str((by_id.get(str(v.get("ledger_id"))) or {}).get("setup_type") or "")}
            for v in verdicts
        ]
        swaps = _swap.advise(
            open_ideas,
            enriched_verdicts,
            bucket_pct={k: v.get("pct") for k, v in (snap.get("buckets") or {}).items()},
            bucket_max=float(((policy.get("buckets") or {}).get("satellite") or {}).get("max", 0.2)),
            bar_r=float(((policy.get("cadence") or {}).get("planner") or {}).get("base_bar_r", 0.2)),
            setup_stats=_measured_digest(_load_measured()),
            min_edge_r=float((policy.get("cadence") or {}).get("swap_min_edge_r", 0.3)),
        )
    except Exception:  # noqa: BLE001 — advice is optional
        swaps = []

    return {
        "generated_at": time.time(),
        "review": {
            "stop_check": "unavailable" if stop_symbols is None else "checked",
            "unpriced_symbols": sorted({
                str(row["symbol"]).upper() for row in open_rows if row.get("symbol") and row.get("tradable", True)
                and str(row["symbol"]).upper() not in quotes
            }),
            "last_completed_session": latest_completed_session_date().isoformat(),
        },
        "mode": {
            "paper": mode != "live",
            "account_mode": mode,
            "live_enabled": live_enabled,
            "armed": is_armed,
            "armed_reason": armed_why,
            "halted": bool(st.get("halted")),
            "halt_reason": st.get("halt_reason") or "",
        },
        "equity": float(nav["household_nav"]) if nav.get("household_nav") else None,
        "nav": nav,
        "allocation": snap,
        "positions": open_rows,
        "verdicts": verdicts,
        "swaps": swaps,
        "stance": stance_now,
        "flags": flags.get("flags") or [],
        "flag_counts": flags.get("counts") or {},
        "pace": {
            "trades_this_week": trades,
            "max_trades_per_week": int((policy.get("cadence") or {}).get("max_trades_per_week", 10)),
            "soft": bool((policy.get("cadence") or {}).get("budget_is_soft", True)),
        },
        "latest_desk_plan": latest_plan,
        "reconcile_issues": _open_issues(ledger),
        "notes": notes,
    }


def _open_issues(ledger) -> list[dict]:
    try:
        return ledger.open_issues()[:10]
    except Exception:  # noqa: BLE001
        return []
