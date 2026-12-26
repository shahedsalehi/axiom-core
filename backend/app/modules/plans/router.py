"""Trade-plan endpoints, moved verbatim out of app/main.py (wave W7-B).

The original paths and status codes remain the contract with the frontend.
Plan detail also returns the count of proposals available for order review.
Covers the /api/plans family (11 routes):

    POST     /api/plans
    GET      /api/plans
    POST     /api/plans/diff
    POST     /api/plans/evaluate-history
    GET      /api/plans/calibration
    GET      /api/plans/{pid}
    GET      /api/plans/{plan_id}/outcomes
    POST     /api/plans/{plan_id}/evaluate
    GET      /api/plans/{pid}/evidence
    POST     /api/plans/{pid}/validate
    POST     /api/plans/{pid}/simulate
    DELETE   /api/plans/{pid}

Domain logic lives in ``app.agent.*`` and ``app.data.*`` and is imported
rather than copied. Shared helpers that stayed in the monolith
(``_evidence_step`` in ``app/main.py``) are imported lazily inside handlers
to avoid circular imports; everything else imports at module level or inside
the handler as in the original.
"""

from __future__ import annotations

import logging
import math
import time

import pandas as pd

from fastapi import APIRouter, Body, HTTPException, Query, Request

from ...core.accounts import current_owner

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


def _level(value: object) -> float | None:
    """A positive, finite price level, or None.

    Trade plans are model output: a level can arrive as a string, as 0.0 (an
    option idea with no stop), or as NaN. Treating any of those as a real price
    made the validate route divide by zero and return a bare "internal error".
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None

# Contract freeze: every (method, path) this module serves, exactly as they
# existed in app/main.py before the W7-B migration. tests/test_plans_module.py
# asserts the live router matches this list 1:1.
ROUTE_INVENTORY: list[tuple[str, str]] = [
    ("POST", "/api/plans"),
    ("GET", "/api/plans"),
    ("POST", "/api/plans/diff"),
    ("POST", "/api/plans/evaluate-history"),
    ("GET", "/api/plans/calibration"),
    ("GET", "/api/plans/{pid}"),
    ("GET", "/api/plans/{plan_id}/outcomes"),
    ("POST", "/api/plans/{plan_id}/evaluate"),
    ("GET", "/api/plans/{pid}/evidence"),
    ("POST", "/api/plans/{pid}/validate"),
    ("POST", "/api/plans/{pid}/simulate"),
    ("DELETE", "/api/plans/{pid}"),
]

@router.post("/plans")
def api_plan_create(payload: dict):
    """Create a standalone research plan (market report + trade ideas) — the
    "analyst writes it, app keeps it ready" deliverable."""
    from ...agent.plan import plan_store

    return plan_store().create(
        title=str(payload.get("title") or "Research plan"),
        report=str(payload.get("report") or ""),
        market_report=str(payload.get("market_report") or ""),
        trade_plan=payload.get("trade_plan") or [],
        symbol=str(payload.get("symbol") or ""),
    )

@router.get("/plans")
def api_plan_list(request: Request, limit: int = Query(50, ge=1, le=1000)):
    """List research plans (newest first) with idea counts and latest eval,
    capped via ``limit`` (default 50, hard ceiling 1000 — ops hardening sweep).
    Returns {plans: [{id, date, kind, title, symbol, n_ideas, report_preview,
    session_id, latest_evaluation}]}.

    Scoped to the caller's memory partition (P1-4): their own plans plus the shared
    and pre-partition ones. Anonymous or auth-off callers see everything, and every
    plan written before partitioning reads as ``legacy``, so nothing is hidden
    until records are actually given a bucket."""
    from ...agent.plan import plan_store

    return {"plans": plan_store().list(limit=limit, owner=current_owner(request))}

@router.post("/plans/diff")
def api_plan_diff(payload: dict):
    """Brief-diffing (#69): compare two plans and report what changed in the
    trade ideas and report. If only `a` is given, diff it against the newest."""
    from ...agent.briefdiff import diff_plans
    from ...agent.plan import plan_store

    store = plan_store()
    a = store.get(str(payload.get("a") or ""))
    b_id = str(payload.get("b") or "")
    if not b_id:
        recent = store.list(limit=10)
        b = next((store.get(p["id"]) for p in recent if p["id"] != (payload.get("a") or "")), None)
    else:
        b = store.get(b_id)
    if a is None:
        raise HTTPException(status_code=404, detail="Plan 'a' not found.")
    if b is None:
        raise HTTPException(status_code=404, detail="Plan 'b' not found.")
    return diff_plans(a, b)

@router.get("/plans/calibration")
def api_plan_calibration():
    """Confidence calibration (#8): across all plans' simulated evaluations,
    measure whether the LLM's `confidence` (high/medium/low) actually predicts
    outcomes — hit rate + avg return per confidence bucket."""
    from ...agent.plan import plan_store

    rows = []
    for p in plan_store().list(limit=100):
        d = plan_store().get(p["id"])
        for ev in (d.get("evaluations") or []):
            ideas_by_sym = {i.get("symbol", "").upper(): i for i in (d.get("trade_plan") or [])}
            for idea in ev.get("ideas") or []:
                plan_idea = ideas_by_sym.get(idea.get("symbol", "").upper(), {})
                conf = plan_idea.get("confidence")
                ret = idea.get("return_pct")
                if conf and ret is not None:
                    rows.append({"confidence": conf, "return_pct": ret, "date": ev.get("date")})
    by = {}
    for r in rows:
        c = str(r["confidence"]).lower()
        by.setdefault(c, []).append(r["return_pct"])
    out = {}
    for c, rets in by.items():
        arr = rets
        out[c] = {
            "n": len(arr),
            "hit_rate": round(sum(1 for x in arr if x > 0) / len(arr), 4),
            "avg_return_pct": round(sum(arr) / len(arr), 2),
            "best": round(max(arr), 2),
            "worst": round(min(arr), 2),
        }
    return {"n_evaluated": len(rows), "by_confidence": out,
            "note": "hit rate = fraction of simulated open->close trades that were profitable."}

@router.get("/plans/{pid}")
def api_plan_get(pid: str, request: Request, research_export: bool = False):
    """Full saved plan: market_report, trade_plan ideas and evaluations.
    Returns the whole plan document; 404 if the plan doesn't exist or belongs to another user."""
    from ...agent.plan import plan_store
    from ...core.accounts import USERS, is_admin, owner_visible
    from ...execution.oms import recorded_idea_skip_reason

    plan = plan_store().get(pid)
    if plan is None:
        raise HTTPException(status_code=404, detail="Plan not found.")
    actor = current_owner(request)
    if actor and not owner_visible(plan.get("owner_user"), actor) and not is_admin(USERS.get(actor)):
        raise HTTPException(status_code=404, detail="Plan not found.")
    if research_export:
        from ...agent.research_export import export_plan
        return export_plan(pid, plan)
    return {**plan, "n_for_order_review": sum(
        not recorded_idea_skip_reason(idea) for idea in plan.get("trade_plan") or [] if isinstance(idea, dict)
    )}

@router.get("/plans/{plan_id}/outcomes")
def api_plan_outcomes(plan_id: str):
    """Get evaluated outcomes for a plan's trade ideas (decision-outcome loop).

    Returns {plan_id, outcomes: [...]}; 404 JSON if the plan doesn't exist.
    Lazy imports so missing deps never break import time."""
    from fastapi.responses import JSONResponse

    try:
        from ...agent.plan import plan_store

        plan = plan_store().get(plan_id)
        if plan is None:
            raise HTTPException(status_code=404, detail="Plan not found.")
        return {"plan_id": plan_id, "outcomes": plan.get("outcomes") or []}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"detail": f"Failed to load outcomes: {exc}"})

def link_outcomes_to_episode(plan_id: str, outcomes: list[dict]) -> bool:
    """Link evaluated plan outcomes back into the debate episode memory.

    Finds this plan's session debate episode and stores realized returns on
    it, so future briefs inject "your track record" with HIT/MISS labels.
    ``correct`` is computed from the direction-adjusted realized return
    (outcomes.py already flips the sign for shorts): positive = the call hit.
    Fully guarded; returns True only when an episode was updated.
    """
    try:
        if not outcomes:
            return False
        from ...agent.knowledge import EpisodeStore
        from ...agent.plan import plan_store

        plan = plan_store().get(plan_id) or {}
        sid = str(plan.get("session_id") or "")
        if not sid:
            return False
        eps = EpisodeStore()
        syms = sorted({str(o.get("symbol") or "").upper() for o in outcomes if o.get("symbol")})
        for ep in eps.for_symbols(syms, limit=20):
            if str(ep.get("session_id") or "") != sid or ep.get("outcomes"):
                continue
            out_rows = []
            for o in outcomes:
                try:
                    sym = str(o.get("symbol") or "").strip().upper()
                    rr = o.get("realized_return_pct")
                    if not sym or rr is None:
                        continue
                    rr_f = float(rr)
                    side = str(o.get("side") or o.get("direction") or "long").strip().lower()
                    out_rows.append(
                        {
                            "symbol": sym,
                            "side": side,
                            "realized_return_pct": round(rr_f, 4),
                            "correct": bool(rr_f > 0),
                        }
                    )
                except Exception:  # noqa: BLE001
                    continue
            if not out_rows:
                return False
            # Per-role correctness: the bull argues FOR the trades (inherits
            # the episode verdict) and the bear argues against (inverse).
            # Rows share one directional thesis per episode, so the FIRST
            # outcome row decides both.
            roles_correct = None
            try:
                first = out_rows[0]
                if first.get("correct") is not None:
                    roles_correct = {
                        "bull": bool(first["correct"]),
                        "bear": not bool(first["correct"]),
                    }
            except Exception:  # noqa: BLE001
                roles_correct = None
            return bool(eps.update_outcome(ep["id"], out_rows, roles_correct=roles_correct))
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("link_outcomes_to_episode failed for %s: %s", plan_id, exc)
        return False


@router.post("/plans/{plan_id}/evaluate")
def api_plan_evaluate(plan_id: str, payload: dict = Body(None)):
    """Evaluate a plan's trade ideas vs realized history (decision-outcome loop).

    Body optional {min_age_days}. Runs evaluate_plan_outcomes + reflect_on_outcome
    per outcome; returns the updated outcomes. 404 if plan missing; 500 JSON on
    failure (never a traceback). Lazy imports inside the function."""
    from fastapi.responses import JSONResponse

    try:
        from ...agent.outcomes import settle_plan
        from ...agent.plan import plan_store

        # 404 check before heavy work
        plan = plan_store().get(plan_id)
        if plan is None:
            raise HTTPException(status_code=404, detail="Plan not found.")
        min_age = 3
        if isinstance(payload, dict) and payload.get("min_age_days") is not None:
            try:
                min_age = int(payload.get("min_age_days"))
            except Exception:
                min_age = 3
        # One settlement path: evaluate + reflect + persist live in outcomes.settle_plan,
        # so the endpoint and the scheduled `outcomes` job cannot drift.
        result = settle_plan(plan_id, min_age_days=min_age)
        outcomes = result.get("outcomes") or []
        # Link evaluated outcomes back into the debate episode memory.
        # Additive: a failure here must never break the evaluation response.
        try:
            link_outcomes_to_episode(plan_id, outcomes)
        except Exception:  # noqa: BLE001
            pass
        return {"plan_id": plan_id, "evaluated": len(outcomes), "outcomes": outcomes}
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=500, content={"detail": f"Evaluation failed: {exc}"})

@router.get("/plans/{pid}/evidence")
def api_plan_evidence(pid: str):
    """Per-idea evidence trail for a research plan (audit view, read-only):
    each idea's idea_id + the tool steps that support it (step_id, tool, source
    URL), plus those resolved steps. Also returns structured coverage
    {trailed, missing, coverage_pct} and check pass|warn. Old plans without
    stamped ids get them derived from position; 404 if the plan doesn't exist."""
    import time as _time

    from ...main import _evidence_step
    from ...agent.morning import evidence_coverage, extract_evidence_trails
    from ...agent.plan import plan_idea_scope, plan_research_ids, plan_store
    from ...agent.store import annotate_ideas, session_store, steps_with_ids

    plan = plan_store().get(pid)
    if plan is None:
        raise HTTPException(status_code=404, detail="Plan not found.")
    all_steps: dict[str, dict] = {}
    for rid in plan_research_ids(plan):
        sess = session_store().get(rid)
        if sess is None:
            continue
        for st in steps_with_ids(sess):
            all_steps[st["step_id"]] = st
    referenced: set[str] = set()
    ideas = []
    for i in annotate_ideas(plan.get("trade_plan") or [], plan_idea_scope(plan), list(all_steps.values())):
        ev = i.get("evidence") or []
        for link in ev:
            if link.get("step_id"):
                referenced.add(link["step_id"])
        ideas.append({
            "idea_id": i["idea_id"],
            "symbol": str(i.get("symbol") or ""),
            "side": str(i.get("side") or ""),
            "evidence": ev,
        })
    # P0-5 unified coverage shape (delegates to same helper as session)
    trade_plan = plan.get("trade_plan") or []
    report = plan.get("report") or plan.get("market_report") or ""
    trails = plan.get("evidence_trails")
    if not isinstance(trails, list):
        try:
            trails = extract_evidence_trails(report) or []
        except Exception:
            trails = []
    cov = plan.get("evidence_coverage")
    if not isinstance(cov, dict):
        cov = evidence_coverage(trade_plan, trails, report)
    return {
        "plan_id": pid,
        "title": plan.get("title", ""),
        "date": plan.get("date"),
        "research_ids": plan_research_ids(plan),
        "ideas": ideas,
        "steps": [_evidence_step(st) for st in all_steps.values() if st["step_id"] in referenced],
        # P0-5 unified fields
        "trade_plan": trade_plan,
        "trails": trails,
        "coverage": cov,
        "check": cov.get("check", "pass"),
        "generated_at": _time.strftime("%Y-%m-%dT%H:%M:%S"),
    }

@router.post("/plans/{pid}/validate")
def api_plan_validate(pid: str):
    """Revalidate a saved plan's trade ideas against live prices + trend
    (the 'does yesterday's plan still make sense?' check). Each idea gets a
    status: OK / NEAR STOP / STOPPED / NEAR TARGET / NO QUOTE, plus distance
    from entry/stop/target and a 20-day EMA trend read."""
    from ...agent.plan import plan_store
    from ...data.fetcher import get_quotes
    from ...data.local_cache import LocalCache

    plan = plan_store().get(pid)
    if plan is None:
        raise HTTPException(status_code=404, detail="Plan not found.")
    ideas = plan.get("trade_plan") or []
    if not ideas:
        return {"plan_id": pid, "as_of": None, "ideas": []}

    symbols = list({str(i.get("symbol") or "").upper() for i in ideas if i.get("symbol")})
    quotes = {q["symbol"]: q for q in get_quotes(symbols)} if symbols else {}
    cache = LocalCache()

    out = []
    for idea in ideas:
        sym = str(idea.get("symbol") or "").upper()
        q = quotes.get(sym)
        price = q.get("price") if q else None
        side = str(idea.get("side") or "long").lower()
        instrument = str(idea.get("instrument") or "stock").lower().strip()
        # 0.0 is "no level", not a price of zero. Coercing strings too keeps a
        # model-emitted "129.78" from raising on arithmetic.
        entry = _level(idea.get("entry"))
        stop = _level(idea.get("stop"))
        target = _level(idea.get("target"))
        is_option = instrument in ("call", "put", "option", "options")

        # 20-day EMA trend read from cache (last cached close)
        trend = None
        ema20 = None
        last_close = None
        try:
            df = cache.load(sym)
            if df is not None and len(df) >= 20:
                ema20 = float(df["Close"].rolling(20).mean().iloc[-1])
                last_close = float(df["Close"].iloc[-1])
                trend = "up" if last_close > ema20 else ("down" if last_close < ema20 else "flat")
        except Exception:  # noqa: BLE001
            pass

        note = ""
        if is_option:
            # The quote is the UNDERLYING. Comparing it with an option premium
            # (entry 730 for an AMZN spread) or its strike is meaningless.
            status = "NO QUOTE"
            note = "Option idea: revalidate the contract premium, not the underlying quote."
        elif price is None:
            status = "NO QUOTE"
        else:
            hit_target = target is not None and (
                (side == "long" and price >= target) or (side == "short" and price <= target)
            )
            hit_stop = stop is not None and (
                (side == "long" and price <= stop) or (side == "short" and price >= stop)
            )
            if hit_stop:
                status = "STOPPED"
            elif hit_target:
                # distinguish 'exceeded by a lot' from 'just hit' for longs
                status = "TARGET HIT" if abs(price / target - 1.0) <= 0.05 else "TARGET EXCEEDED"
            elif stop is not None and abs(price / stop - 1.0) <= 0.03:
                status = "NEAR STOP"
            elif target is not None and abs(price / target - 1.0) <= 0.05:
                status = "NEAR TARGET"
            else:
                status = "OK"

        out.append(
            {
                "symbol": sym,
                "instrument": idea.get("instrument"),
                "side": side,
                "entry": entry if entry is not None else idea.get("entry"),
                "stop": stop if stop is not None else idea.get("stop"),
                "target": target if target is not None else idea.get("target"),
                "current_price": (
                    round(price, 4) if price is not None and not is_option else None
                ),
                "underlying_price": round(price, 4) if price is not None and is_option else None,
                "change_pct": q.get("change_pct") if q else None,
                "dist_from_entry": (
                    round(price / entry - 1.0, 4)
                    if (price is not None and entry is not None and not is_option)
                    else None
                ),
                "dist_from_stop": (
                    round(price / stop - 1.0, 4)
                    if (price is not None and stop is not None and not is_option)
                    else None
                ),
                "dist_from_target": (
                    round(price / target - 1.0, 4)
                    if (price is not None and target is not None and not is_option)
                    else None
                ),
                "status": status,
                "note": note,
                "trend_20ema": trend,
                "ema20": round(ema20, 2) if ema20 is not None else None,
                "last_close": round(last_close, 2) if last_close is not None else None,
            }
        )
    return {
        "plan_id": pid,
        "title": plan.get("title"),
        "as_of": time.strftime("%Y-%m-%d %H:%M"),
        "ideas": out,
        "summary": {
            "ok": sum(1 for i in out if i["status"] == "OK"),
            "stopped": sum(1 for i in out if i["status"] == "STOPPED"),
            "near_stop": sum(1 for i in out if i["status"] == "NEAR STOP"),
            "near_target": sum(1 for i in out if i["status"] in ("NEAR TARGET", "TARGET HIT", "TARGET EXCEEDED")),
            "no_quote": sum(1 for i in out if i["status"] == "NO QUOTE"),
        },
    }

@router.post("/plans/{pid}/simulate")
def api_plan_simulate(pid: str, payload: dict):
    """Hypothetical-execution backtest of a plan (the 'would this plan have
    made money?' check). For each idea: enter at the given date's OPEN, exit at
    that date's CLOSE (live quote if date=today, cached OHLC otherwise). Reports
    per-idea return, stop/target hits (intraday), vs SPY, and stores the result
    on the plan as an evaluation for later lookback."""
    from ...agent.plan import plan_store
    from ...data.fetcher import get_quotes
    from ...data.local_cache import LocalCache

    plan = plan_store().get(pid)
    if plan is None:
        raise HTTPException(status_code=404, detail="Plan not found.")
    ideas = plan.get("trade_plan") or []
    if not ideas:
        raise HTTPException(status_code=400, detail="Plan has no trade ideas to simulate.")

    date = str(payload.get("date") or time.strftime("%Y-%m-%d"))
    today = time.strftime("%Y-%m-%d")
    use_live = date >= today  # live quotes for today or later (market current)

    cache = LocalCache()
    symbols = list({str(i.get("symbol") or "").upper() for i in ideas if i.get("symbol")})
    quotes = {q["symbol"]: q for q in get_quotes(symbols + ["SPY"])} if use_live else {}

    def px_for(sym, kind, date_):
        """Return (price, ok) for open/close of a symbol on a date."""
        if use_live:
            q = quotes.get(sym)
            if not q:
                return None, False
            if kind == "open":
                return q.get("open"), q.get("open") is not None
            return q.get("price"), q.get("price") is not None  # current (~close)
        df = cache.load(sym)
        if df is None:
            return None, False
        rows = df[df.index <= pd.Timestamp(date_)]
        if rows.empty:
            return None, False
        if kind == "open":
            return float(rows["Open"].iloc[-1]), True
        return float(rows["Close"].iloc[-1]), True

    def day_range(sym, date_):
        if use_live:
            q = quotes.get(sym)
            if q:
                return q.get("day_low"), q.get("day_high")
            return None, None
        df = cache.load(sym)
        if df is None:
            return None, None
        rows = df[df.index <= pd.Timestamp(date_)]
        if rows.empty:
            return None, None
        return float(rows["Low"].iloc[-1]), float(rows["High"].iloc[-1])

    out = []
    for idea in ideas:
        sym = str(idea.get("symbol") or "").upper()
        side = str(idea.get("side") or "long").lower()
        instrument = str(idea.get("instrument") or "stock").lower().strip()
        if instrument in ("call", "put", "option", "options"):
            # The cache/quote is the underlying; simulating an option premium
            # against it (and against its strike) is not a P&L measurement.
            out.append(
                {
                    "symbol": sym,
                    "instrument": idea.get("instrument"),
                    "side": side,
                    "status": "OPTION",
                    "note": "Option idea: not simulated from the underlying quote.",
                }
            )
            continue
        entry = _level(idea.get("entry"))
        stop = _level(idea.get("stop"))
        target = _level(idea.get("target"))
        op, ok_open = px_for(sym, "open", date)
        cl, ok_close = px_for(sym, "close", date)
        if not (ok_open and ok_close):
            out.append({"symbol": sym, "status": "NO DATA", "open": None, "close": None})
            continue
        direction = 1.0 if side == "long" else -1.0
        ret = direction * (cl / op - 1.0)
        lo, hi = day_range(sym, date)
        stop_hit = bool(
            lo is not None
            and stop is not None
            and ((side == "long" and lo <= stop) or (side == "short" and hi >= stop))
        )
        target_hit = bool(
            hi is not None
            and target is not None
            and ((side == "long" and hi >= target) or (side == "short" and lo <= target))
        )
        out.append(
            {
                "symbol": sym,
                "instrument": idea.get("instrument"),
                "side": side,
                "open": round(op, 4),
                "close": round(cl, 4),
                "return": round(ret, 6),
                "return_pct": round(ret * 100, 2),
                "stop_hit": stop_hit,
                "target_hit": target_hit,
                "stop": stop if stop is not None else idea.get("stop"),
                "target": target if target is not None else idea.get("target"),
                "plan_entry": entry if entry is not None else idea.get("entry"),
                "status": "OK",
            }
        )

    # SPY same-day return for context
    spy_open, spy_ok = px_for("SPY", "open", date)
    spy_close, _ = px_for("SPY", "close", date)
    spy_ret = (spy_close / spy_open - 1.0) if (spy_ok and spy_open and spy_close) else None

    ok_ideas = [r for r in out if r.get("status") == "OK"]
    total_ret = sum(r["return_pct"] for r in ok_ideas) / len(ok_ideas) if ok_ideas else None

    evaluation = {
        "ts": time.time(),
        "date": date,
        "as_of": time.strftime("%Y-%m-%d %H:%M"),
        "method": "live" if use_live else "cached",
        "ideas": out,
        "spy_return_pct": round(spy_ret * 100, 2) if spy_ret is not None else None,
        "plan_avg_return_pct": round(total_ret, 2) if total_ret is not None else None,
        "plan_would_have": (
            "profit" if (total_ret and total_ret > 0)
            else ("loss" if (total_ret and total_ret < 0) else "flat")
        ),
    }
    plan_store().add_evaluation(pid, evaluation)
    return evaluation

@router.post("/plans/evaluate-history")
def api_plans_evaluate_history(request: Request, payload: dict | None = None):
    """Run the historical open→close evaluation for every past plan that lacks one.

    "Past" means the plan's own date is before today; today's plans are left for
    the live path. A plan counts as evaluated when it already has an evaluation
    for its plan date, so re-running is idempotent. Cached bars are used (no
    network), which is what makes a backfill of hundreds of plans practical.

    Body: ``{limit?: int, dry_run?: bool}``. Returns per-plan results.
    """
    from ...agent.plan import plan_store

    body = payload or {}
    try:
        limit = max(1, min(int(body.get("limit") or 200), 1000))
    except (TypeError, ValueError):
        limit = 200
    dry_run = bool(body.get("dry_run"))

    store = plan_store()
    # One extra row detects whether the scan was truncated.
    summaries = store.list(limit=limit + 1, owner=current_owner(request))
    truncated = len(summaries) > limit
    summaries = summaries[:limit]
    today = time.strftime("%Y-%m-%d")

    results: list[dict] = []
    counts = {"evaluated": 0, "would_run": 0, "skipped": 0, "errors": 0}

    for summary in summaries:
        pid = str(summary.get("id") or "")
        plan_date = str(summary.get("date") or "")[:10]
        base = {
            "plan_id": pid,
            "date": plan_date,
            "title": summary.get("title") or "",
        }
        if not pid:
            continue
        if not plan_date or plan_date >= today:
            results.append({**base, "status": "today_or_future"})
            counts["skipped"] += 1
            continue
        plan = store.get(pid)
        if plan is None:
            results.append({**base, "status": "missing"})
            counts["skipped"] += 1
            continue
        if not (plan.get("trade_plan") or []):
            results.append({**base, "status": "no_ideas"})
            counts["skipped"] += 1
            continue
        evaluations = plan.get("evaluations")
        if isinstance(evaluations, list) and any(
            isinstance(e, dict) and str(e.get("date") or "")[:10] == plan_date
            for e in evaluations
        ):
            results.append({**base, "status": "already_evaluated"})
            counts["skipped"] += 1
            continue
        if dry_run:
            results.append({**base, "status": "would_run"})
            counts["would_run"] += 1
            continue
        try:
            evaluation = api_plan_simulate(pid, {"date": plan_date})
        except HTTPException as exc:
            results.append({**base, "status": "error", "error": str(exc.detail)})
            counts["errors"] += 1
            continue
        except Exception as exc:  # noqa: BLE001 — one bad plan must not stop the backfill
            log.warning("historical evaluation failed for %s: %s", pid, exc)
            results.append({**base, "status": "error", "error": str(exc)[:200]})
            counts["errors"] += 1
            continue
        results.append(
            {
                **base,
                "status": "evaluated",
                "plan_would_have": evaluation.get("plan_would_have"),
                "plan_avg_return_pct": evaluation.get("plan_avg_return_pct"),
                "spy_return_pct": evaluation.get("spy_return_pct"),
            }
        )
        counts["evaluated"] += 1

    return {
        "as_of": time.strftime("%Y-%m-%d %H:%M"),
        "today": today,
        "dry_run": dry_run,
        "considered": len(summaries),
        "truncated": truncated,
        **counts,
        "results": results,
    }


@router.delete("/plans/{pid}")
def api_plan_delete(pid: str, request: Request):
    """Delete a saved research plan by id; 404 if not found or not yours.

    Same `can_manage` policy as sessions and learnings: own bucket or admin.
    """
    from ...agent.plan import plan_store
    from ...core.accounts import USERS, can_manage, current_owner, is_admin

    store = plan_store()
    plan = store.get(pid)
    if plan is None:
        raise HTTPException(status_code=404, detail="Plan not found.")
    actor = current_owner(request)
    if actor and not can_manage(plan.get("owner_user"), actor, is_admin(USERS.get(actor))):
        raise HTTPException(status_code=403, detail="This plan belongs to another user.")
    if not store.delete(pid):
        raise HTTPException(status_code=404, detail="Plan not found.")
    return {"ok": True}

