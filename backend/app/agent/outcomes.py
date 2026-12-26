"""Decision-outcome loop ("trading memory") — W6-A.

Closes the loop between a trade idea and what actually happened.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime
from typing import Any

import pandas as pd

log = logging.getLogger("axiom.agent.outcomes")

#: Sessions a decision is scored over when neither the idea nor the caller says.
#: Matches the evaluation grid's default so the two measurements agree.
DEFAULT_HORIZON_DAYS = 5


def _parse_date(value: Any) -> date | None:
    """Parse a plan/idea date tolerantly.

    Accepts datetime/date instances, epoch seconds (int/float) and strings
    whose first 10 chars look like YYYY-MM-DD. Malformed or missing values
    fall back to None — this function NEVER raises.
    """
    try:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        if isinstance(value, (int, float)):
            f = float(value)
            # reject NaN/Inf/huge epochs: fromtimestamp would raise or lie
            if not math.isfinite(f) or abs(f) > 4102444800 * 10:  # ~2100 ceiling x10 headroom
                return None
            return datetime.fromtimestamp(f).date()
        s = str(value).strip()
        if not s:
            return None
        # try YYYY-MM-DD prefix
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def _finite(value: Any) -> float | None:
    """Coerce to a finite float; NaN/Inf/unparseable → None (JSON safety)."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _load_history(symbol: str) -> pd.DataFrame | None:
    """Fetch cached history for a symbol (try/except friendly).

    Tries LocalCache first (no network), then DataFetcher as fallback.
    Returns None when no data exists. This indirection is the single
    patch point for tests (monkeypatch this function to inject fake bars).
    """
    sym = (symbol or "").strip().upper()
    if not sym:
        return None
    # primary: local cache (never fetches)
    try:
        from ..data.local_cache import LocalCache

        df = LocalCache().load(sym)
        if df is not None and not df.empty:
            return df
    except Exception:
        pass
    # fallback: fetcher (may hit cache or network, but guarded)
    try:
        from ..data.fetcher import DataFetcher

        df = DataFetcher().fetch(sym)
        if df is not None and not df.empty:
            return df
    except Exception:
        pass
    return None


def _find_bounds(df: pd.DataFrame, start_date: date | None, end_date: date | None):
    """Return (start_ts, end_ts, start_close, end_close, window_df) or Nones."""
    if df is None or df.empty:
        return None, None, None, None, None
    if not isinstance(df.index, pd.DatetimeIndex):
        try:
            df.index = pd.to_datetime(df.index)
        except Exception:
            return None, None, None, None, None
    # normalize to date
    idx = pd.DatetimeIndex(df.index).normalize()
    # start: first bar STRICTLY AFTER start_date. A decision reads that day's
    # close/news, so entering on the decision close is look-ahead (AGENTS.md).
    if start_date is not None:
        s_ts = None
        for ts in idx:
            if ts.date() > start_date:
                s_ts = ts
                break
        if s_ts is None:
            return None, None, None, None, None
    else:
        s_ts = idx.min()
    # end: last bar <= end_date, else latest
    if end_date is not None:
        e_ts = None
        for ts in reversed(idx):
            if ts.date() <= end_date:
                e_ts = ts
                break
        if e_ts is None:
            return None, None, None, None, None
    else:
        e_ts = idx.max()
    if s_ts > e_ts:
        return None, None, None, None, None
    try:
        # Use original df index (which is normalized)
        s_close = float(df.loc[s_ts, "Close"]) if s_ts in df.index else None
        e_close = float(df.loc[e_ts, "Close"]) if e_ts in df.index else None
        if s_close is None or e_close is None:
            # try via idx search
            s_close = float(df.iloc[idx.get_loc(s_ts)]["Close"])
            e_close = float(df.iloc[idx.get_loc(e_ts)]["Close"])
    except Exception:
        return None, None, None, None, None
    # window slice for high/low checks
    try:
        window = df.loc[s_ts:e_ts]
    except Exception:
        window = df
    return s_ts, e_ts, s_close, e_close, window


def _horizon_bounds(df: pd.DataFrame, start_date: date, horizon_days: int):
    """Entry at the first close after the decision, exit ``horizon_days`` bars later.

    This is the same protocol as ``eval.score_cell``: a decision made after the
    close cannot be entered at that close, and a hold window that has not traded
    is ``pending_future`` rather than a number that changes every day.
    """
    if df is None or df.empty:
        return None
    idx = pd.DatetimeIndex(df.index).normalize()
    ahead = idx[idx.date > start_date]
    if len(ahead) <= horizon_days:
        return None
    entry_ts = ahead[0]
    exit_ts = ahead[horizon_days]
    try:
        entry_close = float(df.loc[entry_ts, "Close"])
        exit_close = float(df.loc[exit_ts, "Close"])
        window = df.loc[entry_ts:exit_ts]
    except Exception:  # noqa: BLE001
        return None
    return entry_ts, exit_ts, entry_close, exit_close, window


def evaluate_idea_outcome(
    idea: dict, as_of: date | None = None, horizon_days: int | None = None
) -> dict:
    """Compute outcome for a single trade-plan idea from cached history.

    Returns a JSON-safe dict with realized_return_pct, benchmark, alpha,
    hit_target/hit_stop and status ("open", "closed_win", "closed_loss", "no_data").
    Never raises — on any data miss returns {"status": "no_data"}.
    """
    try:
        if not isinstance(idea, dict):
            return {"status": "no_data"}
        # A swing idea carries its own horizon; scoring every idea over 5 sessions marked a
        # 20-day trade as a miss on day 5 (plan P2-8).
        if horizon_days is None:
            try:
                from .idea_schema import _f  # local: avoids a cycle at import time

                horizon_days = int(_f(idea.get("horizon_days")) or 0) or None
            except Exception:  # noqa: BLE001
                horizon_days = None
        symbol = str(idea.get("symbol") or idea.get("ticker") or "").strip().upper()
        if not symbol:
            return {"status": "no_data"}
        side_raw = str(idea.get("side") or idea.get("direction") or "long").strip().lower()
        is_long = side_raw not in ("short", "bear", "sell", "underweight")
        side = "long" if is_long else "short"

        # idea date
        date_val = (
            idea.get("date")
            or idea.get("plan_date")
            or idea.get("created_at")
            or idea.get("ts")
            or idea.get("timestamp")
        )
        start_date = _parse_date(date_val)
        # if idea has no date but plan date was injected as "plan_date", try that
        if start_date is None:
            # fallback: if we have no date at all, treat as no_data (cannot compute window)
            return {"status": "no_data", "symbol": symbol, "side": side}

        # as_of
        if isinstance(as_of, str):
            as_of_date = _parse_date(as_of)
        elif isinstance(as_of, datetime):
            as_of_date = as_of.date()
        elif isinstance(as_of, date):
            as_of_date = as_of
        else:
            as_of_date = _parse_date(as_of) if as_of is not None else None

        # load symbol history
        df = _load_history(symbol)
        if df is None or df.empty:
            return {"status": "no_data", "symbol": symbol, "side": side}

        # determine end date
        if as_of_date is None:
            # latest bar
            end_date = df.index.max().date() if isinstance(df.index, pd.DatetimeIndex) else None
        else:
            end_date = as_of_date
            # A back-dated evaluation may not read bars after its `as_of`. The horizon path
            # used the whole cached frame, so a historical run was scored with future prices.
            if isinstance(df.index, pd.DatetimeIndex):
                df = df.loc[: pd.Timestamp(as_of_date)]

        s_ts, e_ts, s_close, e_close, window = None, None, None, None, None
        horizon = int(horizon_days or 0)
        if horizon > 0:
            bounds = _horizon_bounds(df, start_date, horizon)
            if bounds is None:
                return {
                    "status": "pending_future",
                    "symbol": symbol,
                    "side": side,
                    "start_date": str(start_date),
                }
            s_ts, e_ts, s_close, e_close, window = bounds
        else:
            s_ts, e_ts, s_close, e_close, window = _find_bounds(df, start_date, end_date)
        if s_close is None or e_close is None or s_close == 0:
            last_bar = df.index.max().date() if isinstance(df.index, pd.DatetimeIndex) and len(df) else None
            status = "pending_future" if last_bar is not None and start_date and last_bar <= start_date else "no_data"
            return {"status": status, "symbol": symbol, "side": side}

        # realized (directional)
        raw_ret = (e_close / s_close - 1.0) * 100.0
        realized = raw_ret if is_long else -raw_ret

        # benchmark ^GSPC over same window
        bench_ret = None
        alpha = None
        try:
            bdf = _load_history("^GSPC")
            if bdf is not None and not bdf.empty:
                bench_end = e_ts.date() if isinstance(e_ts, pd.Timestamp) else end_date
                _, _, bs, be, _ = _find_bounds(bdf, start_date, bench_end)
                if bs is not None and be is not None and bs != 0:
                    bench_ret = (be / bs - 1.0) * 100.0
                    alpha = realized - bench_ret
        except Exception:
            bench_ret = None
            alpha = None

        # hit checks over window
        hit_target = False
        hit_stop = False
        try:
            stop = idea.get("stop")
            target = idea.get("target")
            # ensure numeric
            def _f(v):
                try:
                    return float(v) if v is not None else None
                except Exception:
                    return None
            target_f = _f(target)
            stop_f = _f(stop)
            if window is not None and not window.empty:
                highs = window["High"] if "High" in window.columns else window["Close"]
                lows = window["Low"] if "Low" in window.columns else window["Close"]
                # The entry bar's high/low happened before the entry close, so
                # levels can only be touched from the next bar onward. Walk them
                # in order; when both fall inside one bar, assume the stop first.
                params = list(zip(highs.tolist(), lows.tolist(), strict=False))[1:]
                for high, low in params:
                    try:
                        hi, lo = float(high), float(low)
                    except (TypeError, ValueError):
                        continue
                    if is_long:
                        target_hit = target_f is not None and hi >= target_f
                        stop_hit = stop_f is not None and lo <= stop_f
                    else:
                        target_hit = target_f is not None and lo <= target_f
                        stop_hit = stop_f is not None and hi >= stop_f
                    if stop_hit:
                        hit_stop = True
                        break
                    if target_hit:
                        hit_target = True
                        break
        except Exception:
            hit_target = False
            hit_stop = False

        # status — calendar window, not bar-span (W6-A spec: window <3 days = open)
        try:
            if start_date and end_date:
                days = (end_date - start_date).days
            elif isinstance(s_ts, pd.Timestamp) and isinstance(e_ts, pd.Timestamp):
                days = (e_ts.date() - s_ts.date()).days
            else:
                days = 0
        except Exception:
            days = 0
        if days < 3:
            status = "open"
        else:
            status = "closed_win" if realized > 0 else "closed_loss"

        # JSON-safe floats
        def _jf(x):
            if x is None:
                return None
            try:
                v = float(x)
                if v != v or v in (float("inf"), float("-inf")):
                    return None
                return round(v, 4)
            except Exception:
                return None

        return {
            "symbol": symbol,
            "side": side,
            "direction": side,
            "entry": idea.get("entry"),
            "stop": idea.get("stop"),
            "target": idea.get("target"),
            "start_date": str(start_date),
            "end_date": (
                str(e_ts.date())
                if isinstance(e_ts, pd.Timestamp)
                else (str(end_date) if end_date else None)
            ),
            "days_held": int(days),
            "horizon_days": horizon or None,
            "realized_return_pct": _jf(realized),
            "benchmark_return_pct": _jf(bench_ret),
            "alpha_pct": _jf(alpha),
            "hit_target": bool(hit_target),
            "hit_stop": bool(hit_stop),
            "status": status,
        }
    except Exception as exc:
        log.debug("evaluate_idea_outcome failed: %s", exc)
        try:
            sym = str(idea.get("symbol") or "") if isinstance(idea, dict) else ""
            return {"status": "no_data", "symbol": sym}
        except Exception:
            return {"status": "no_data"}


def evaluate_plan_outcomes(
    plan_id: str, min_age_days: int = 3, horizon_days: int | None = None
) -> dict:
    """Evaluate every old-enough idea in a plan, persist to plan["outcomes"].

    Returns {plan_id, evaluated: n, outcomes: [...] }. Never raises for
    missing plan? Callers (endpoints) map missing to 404; here we raise
    FileNotFoundError for missing so endpoint can translate.
    """
    from .plan import plan_store

    store = plan_store()
    plan = store.get(plan_id)
    if plan is None:
        raise FileNotFoundError(f"Plan '{plan_id}' not found")
    # parse plan date
    plan_date_str = str(plan.get("date") or "")[:10]
    plan_date = _parse_date(plan_date_str)
    if plan_date is None:
        ts = plan.get("ts")
        plan_date = _parse_date(ts)
    today = date.today()
    if plan_date is not None:
        plan_age = (today - plan_date).days
    else:
        plan_age = 999

    trade_plan = plan.get("trade_plan") or []
    outcomes: list[dict] = []
    # A settled (closed) outcome is evidence: re-running the job tomorrow must
    # not move its entry window forward and rewrite yesterday's recorded return.
    previous = {
        str(o.get("idea_id")): o
        for o in (plan.get("outcomes") or [])
        if isinstance(o, dict) and o.get("idea_id")
    }
    for idx, idea in enumerate(trade_plan):
        if not isinstance(idea, dict):
            continue
        sym = str(idea.get("symbol") or "").strip()
        if not sym:
            continue
        # per-idea age: use idea date if present else plan age
        idea_date_val = idea.get("date") or idea.get("plan_date") or plan_date_str or plan.get("ts")
        idea_date = _parse_date(idea_date_val)
        if idea_date is not None:
            age = (today - idea_date).days
        else:
            age = plan_age
        if age < int(min_age_days):
            continue
        idea_id = str(idea.get("idea_id") or f"I-{str(plan_id)[:8]}-{idx+1}")
        prior = previous.get(idea_id)
        if prior and str(prior.get("status") or "").startswith("closed_"):
            outcome = dict(prior)
        else:
            # inject date for outcome calc
            idea_with_date = dict(idea)
            if not idea_with_date.get("date"):
                idea_with_date["date"] = plan_date_str or (str(idea_date) if idea_date else None)
                idea_with_date["plan_date"] = plan_date_str
            outcome = evaluate_idea_outcome(
                idea_with_date,
                as_of=None,
                horizon_days=int(idea.get("horizon_days") or horizon_days or DEFAULT_HORIZON_DAYS),
            )
        # enrich with index/id
        outcome["idea_index"] = idx
        outcome["idea_id"] = idea_id
        # keep original fields for context building
        outcome["symbol"] = str(idea.get("symbol") or outcome.get("symbol") or "").upper()
        outcome["side"] = str(idea.get("side") or idea.get("direction") or outcome.get("side") or "long").lower()
        outcome["entry"] = idea.get("entry")
        outcome["stop"] = idea.get("stop")
        outcome["target"] = idea.get("target")
        # include idea snapshot for reflection
        outcome["idea"] = dict(idea)
        outcomes.append(outcome)

    # persist (replace)
    plan["outcomes"] = outcomes
    try:
        store.update(plan_id, outcomes=outcomes)
    except Exception as exc:
        log.warning("Failed to persist outcomes for %s: %s", plan_id, exc)
    # Decision ledger (feature #94): stamp the realized outcome onto the decisions
    # this plan produced, so the ledger closes its own loop. Guarded — losing the
    # audit stamp must never lose the outcome itself.
    try:
        from .decisions import record_decision_outcomes

        record_decision_outcomes(
            plan_id=plan_id,
            session_id=str(plan.get("session_id") or ""),
            outcomes=outcomes,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to stamp decision outcomes for %s: %s", plan_id, exc)
    return {"plan_id": plan_id, "evaluated": len(outcomes), "outcomes": outcomes}


def settle_plan(plan_id: str, min_age_days: int = 3, horizon_days: int | None = None) -> dict:
    """Evaluate, reflect on, and persist one plan's outcomes.

    The endpoint, the scheduled job and any CLI surface share this, so a lesson is written
    the same way however settlement was triggered. Reflection is per idea and fail-soft: a
    model error leaves the outcome intact with no lesson rather than dropping the outcome.
    """
    result = evaluate_plan_outcomes(
        plan_id, min_age_days=min_age_days, horizon_days=horizon_days
    )
    outcomes = result.get("outcomes") or []
    lessons = 0
    for out in outcomes:
        try:
            idea = out.get("idea") or {
                "symbol": out.get("symbol"),
                "side": out.get("side"),
                "entry": out.get("entry"),
            }
            lesson = reflect_on_outcome(idea, out)
            if lesson:
                out["lesson"] = lesson
                out["reflection"] = lesson
                lessons += 1
        except Exception as exc:  # noqa: BLE001 - one idea's lesson is not the batch
            log.warning("reflection failed for %s: %s", out.get("symbol"), exc)
    if lessons:
        try:
            from .plan import plan_store

            plan_store().update(plan_id, outcomes=outcomes)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not persist lessons for %s: %s", plan_id, exc)
    return {**result, "lessons": lessons}


def reflect_on_outcome(idea: dict, outcome: dict) -> str:
    """One quick LLM call mirroring runner's critic pattern.

    Prompt: "You are reviewing your own past trade idea now that the
    outcome is known. Raw return X%, alpha vs S&P 500 Y%. Was the
    directional call correct? Which part of the thesis held or failed?
    One concrete lesson. 2-4 sentences, plain prose."
    If LLM fails → deterministic template (never raises).
    """
    # extract numbers for prompt/template
    try:
        realized = outcome.get("realized_return_pct")
        if realized is None:
            realized = outcome.get("realized") or 0
        alpha = outcome.get("alpha_pct")
        if alpha is None:
            alpha = outcome.get("alpha") or 0
        try:
            r_f = float(realized)
        except Exception:
            r_f = 0.0
        try:
            a_f = float(alpha)
        except Exception:
            a_f = 0.0
    except Exception:
        r_f, a_f = 0.0, 0.0

    prompt = (
        f"You are reviewing your own past trade idea now that the outcome is known. "
        f"Raw return {r_f:.2f}%, alpha vs S&P 500 {a_f:.2f}%. "
        f"Was the directional call correct? Which part of the thesis held or failed? "
        f"One concrete lesson. 2-4 sentences, plain prose."
    )
    # try LLM
    try:
        from .config import AgentConfig
        from .llm import make_client, call as llm_call

        cfg = AgentConfig()
        # Reflection is a one-paragraph summarisation, so it uses the optional cheap
        # target when one is configured (AXIOM_QUICK_PROVIDER/MODEL, or the Settings
        # fields). Unset, `quick_config()` returns the main config — unchanged
        # behaviour for anyone who has not opted in.
        client = make_client(cfg.quick_config())
        messages = [
            {"role": "system", "content": prompt},
            {
                "role": "user",
                "content": (
                    f"Idea: {json.dumps(idea or {}, default=str)} "
                    f"Outcome: {json.dumps(outcome or {}, default=str)}"
                ),
            },
        ]
        reply = llm_call(client, messages, [], role="outcome_reflect")
        text = (reply.get("report") or reply.get("raw") or reply.get("content") or "").strip()
        if text:
            # plain prose, trimmed
            return text[:2000]
        raise ValueError("empty LLM reply")
    except Exception as exc:
        log.debug("reflect_on_outcome LLM failed: %s", exc)
        # deterministic template
        try:
            sym = str((idea or {}).get("symbol") or (outcome or {}).get("symbol") or "idea")
            side = str(
                (idea or {}).get("side")
                or (idea or {}).get("direction")
                or (outcome or {}).get("side")
                or "long"
            )
            status = str((outcome or {}).get("status") or "")
            if status == "closed_win":
                correct = "correct"
            elif status == "closed_loss":
                correct = "incorrect"
            else:
                correct = "correct" if r_f > 0 else "incorrect" if r_f < 0 else "unresolved"
            return (
                f"Review of {sym} {side}: raw return {r_f:.2f}% (alpha {a_f:.2f}% vs S&P 500). "
                f"Directional call was {correct}. Lesson: validate thesis against realized "
                "price action and adjust risk management accordingly."
            )
        except Exception:
            return (
                f"Review: raw return {r_f:.2f}% (alpha {a_f:.2f}% vs S&P 500). "
                "Lesson: review thesis vs outcome and refine entry/stop discipline."
            )


def recent_call_context(symbols: list[str] | None = None, limit: int = 5) -> str:
    """Compact markdown block of past calls & outcomes (newest first).

    Returns "" when nothing to show. Never raises.
    """
    try:
        from .plan import plan_store

        store = plan_store()
        # list() is newest first (by mtime)
        plans = store.list(limit=50)
        # normalize filter
        sym_filter: set[str] | None = None
        if symbols:
            try:
                sym_filter = {str(s).strip().upper() for s in symbols if str(s).strip()}
                if not sym_filter:
                    sym_filter = None
            except Exception:
                sym_filter = None
        entries: list[str] = []
        for p in plans:
            try:
                full = store.get(p["id"])
            except Exception:
                continue
            if not full:
                continue
            outcomes = full.get("outcomes") or []
            if not outcomes:
                continue
            plan_date = str(full.get("date") or "")[:10]
            if not plan_date:
                try:
                    ts = full.get("ts")
                    if ts:
                        plan_date = _parse_date(ts).isoformat() if _parse_date(ts) else ""
                except Exception:
                    plan_date = ""
            for out in outcomes:
                try:
                    sym = str(out.get("symbol") or "").strip().upper()
                    if not sym:
                        continue
                    if sym_filter and sym not in sym_filter:
                        continue
                    side = str(out.get("side") or out.get("direction") or "long").lower()
                    entry = out.get("entry")
                    realized = out.get("realized_return_pct")
                    alpha = out.get("alpha_pct")
                    lesson = str(out.get("lesson") or out.get("reflection") or "").strip()
                    # format returns
                    if isinstance(realized, (int, float)):
                        r_str = f"{realized:+.1f}%"
                    else:
                        r_str = "N/A"
                    if isinstance(alpha, (int, float)):
                        a_str = f"{alpha:+.1f}%"
                    else:
                        a_str = "N/A"
                    entry_str = f" @ entry {entry}" if entry is not None else ""
                    lesson_part = f" — lesson: {lesson[:160]}" if lesson else ""
                    # ensure we have a date
                    dstr = plan_date or str(out.get("start_date") or "")[:10] or "unknown"
                    entries.append(f"- {dstr} {sym} {side}{entry_str} → {r_str} (alpha {a_str}){lesson_part}")
                    if len(entries) >= int(limit):
                        break
                except Exception:
                    continue
            if len(entries) >= int(limit):
                break
        if not entries:
            return ""
        header = "## PAST CALLS & OUTCOMES (learn from these)"
        return header + "\n" + "\n".join(entries[: int(limit)]) + "\n"
    except Exception as exc:
        log.debug("recent_call_context failed: %s", exc)
        return ""


def calibration_stats(symbol: str | None = None, days: int = 120) -> dict:
    """Empirical hit-rate from past evaluated plans.

    Scans ``plan_store().list(limit=100)`` → full docs, collecting every entry
    in ``plan["outcomes"]`` that has a non-null ``realized_return_pct`` (and
    matching ``symbol`` case-insensitively when given, else all symbols),
    within ``days``.

    Hit = ``realized_return_pct > 0`` (outcomes.py already flips sign for
    shorts). Never raises — even for a NaN/Inf/bool ``days`` argument.
    """
    # canonical window: tolerate garbage (NaN/Inf/huge) without raising
    window_days = 120
    try:
        if isinstance(days, (int, float)) and math.isfinite(float(days)):
            window_days = int(days)
    except (TypeError, ValueError, OverflowError):
        window_days = 120
    # canonical empty shape
    def _empty():
        return {
            "n": 0,
            "hits": 0,
            "misses": 0,
            "hit_rate": None,
            "avg_return_pct": None,
            "by_side": {},
            "window_days": window_days,
        }

    try:
        from datetime import timedelta

        from .plan import plan_store

        # cutoff for window filtering (inclusive)
        cutoff = None
        try:
            if window_days is not None and window_days > 0:
                cutoff = date.today() - timedelta(days=int(window_days))
            elif window_days == 0:
                cutoff = date.today()
        except Exception:
            cutoff = None

        # symbol filter normalized
        sym_filter: str | None = None
        if symbol is not None:
            try:
                s = str(symbol).strip()
                if s:
                    sym_filter = s.upper()
            except Exception:
                sym_filter = None

        store = plan_store()
        try:
            metas = store.list(limit=100)
        except Exception:
            metas = []

        all_returns: list[float] = []
        by_side_returns: dict[str, list[float]] = {"long": [], "short": []}

        for meta in metas:
            try:
                if not isinstance(meta, dict):
                    continue
                pid = meta.get("id")
                if not pid:
                    continue
                try:
                    full = store.get(str(pid))
                except Exception:
                    continue
                if not isinstance(full, dict):
                    continue
                outcomes = full.get("outcomes")
                if not isinstance(outcomes, list):
                    continue
                # fallback plan date for filtering when outcome has no date
                plan_date_raw = full.get("date") or full.get("ts")
                for out in outcomes:
                    try:
                        if not isinstance(out, dict):
                            continue
                        rr = out.get("realized_return_pct")
                        if rr is None:
                            continue
                        try:
                            rr_f = float(rr)
                        except Exception:
                            continue
                        # filter NaN / Inf
                        if rr_f != rr_f or rr_f in (float("inf"), float("-inf")):
                            continue
                        # symbol filter
                        if sym_filter is not None:
                            out_sym = str(out.get("symbol") or "").strip().upper()
                            if out_sym != sym_filter:
                                continue
                        # window filter
                        if cutoff is not None:
                            # prefer outcome-specific date, fallback to plan date
                            raw_date = (
                                out.get("start_date")
                                or out.get("end_date")
                                or out.get("date")
                                or plan_date_raw
                            )
                            parsed = _parse_date(raw_date)
                            if parsed is not None and parsed < cutoff:
                                continue
                        all_returns.append(rr_f)
                        side_raw = str(out.get("side") or out.get("direction") or "long").strip().lower()
                        is_long = side_raw not in ("short", "bear", "sell", "underweight")
                        side_key = "long" if is_long else "short"
                        by_side_returns[side_key].append(rr_f)
                    except Exception:
                        continue
            except Exception:
                continue

        n = len(all_returns)
        if n == 0:
            return _empty()
        hits = sum(1 for r in all_returns if r > 0)
        misses = n - hits
        # div-by-zero impossible here (n > 0), but still route every float
        # through _finite so NaN/Inf can never leak into the JSON response.
        hit_rate = round(hits / n, 4) if n else None
        avg = round(sum(all_returns) / n, 4) if n else None

        def _stats_for(rets: list[float]) -> dict:
            nn = len(rets)
            if nn == 0:
                return {"n": 0, "hits": 0, "misses": 0, "hit_rate": None, "avg_return_pct": None}
            hh = sum(1 for r in rets if r > 0)
            mm = nn - hh
            hr = _finite(round(hh / nn, 4)) if nn else None
            av = _finite(round(sum(rets) / nn, 4)) if nn else None
            return {"n": nn, "hits": hh, "misses": mm, "hit_rate": hr, "avg_return_pct": av}

        by_side: dict[str, dict] = {}
        for k in ("long", "short"):
            rets = by_side_returns.get(k) or []
            if rets:
                by_side[k] = _stats_for(rets)

        return {
            "n": int(n),
            "hits": int(hits),
            "misses": int(misses),
            "hit_rate": _finite(hit_rate),
            "avg_return_pct": _finite(avg),
            "by_side": by_side,
            "window_days": window_days,
        }
    except Exception as exc:
        log.debug("calibration_stats failed: %s", exc)
        try:
            return _empty()
        except Exception:
            return {
                "n": 0,
                "hits": 0,
                "misses": 0,
                "hit_rate": None,
                "avg_return_pct": None,
                "by_side": {},
                "window_days": 120,
            }


def calibration_block(symbols: list[str] | None = None, days: int = 120) -> str:
    """Markdown block for brief injection (calibrated hit rates).

    Returns "" when no data at all. Never raises.
    """
    try:
        window_days = int(days) if isinstance(days, (int, float)) else 120
        overall = calibration_stats(symbol=None, days=window_days)
        n = int(overall.get("n") or 0)
        if n == 0:
            return ""

        lines: list[str] = []
        lines.append(f"## Calibration (last {window_days} days)")

        # All ideas line
        hits = int(overall.get("hits") or 0)
        misses = int(overall.get("misses") or 0)
        hr = overall.get("hit_rate")
        avg = overall.get("avg_return_pct")
        if hr is not None:
            pct = int(round(hr * 100))
            pct_str = f"{pct}%"
        else:
            pct_str = "N/A"
        if avg is not None:
            try:
                avg_f = float(avg)
                avg_str = f"{avg_f:+.1f}%"
            except Exception:
                avg_str = "N/A"
        else:
            avg_str = "N/A"
        # e.g. All ideas: 58% hit rate (21 hits / 15 misses), avg +0.8%.
        lines.append(f"All ideas: {pct_str} hit rate ({hits} hits / {misses} misses), avg {avg_str}.")

        # By-side line(s)
        by_side = overall.get("by_side") or {}
        side_parts: list[str] = []
        for side_key in ("long", "short"):
            sd = by_side.get(side_key)
            if not sd or not isinstance(sd, dict):
                continue
            nn = int(sd.get("n") or 0)
            if nn == 0:
                continue
            hh = int(sd.get("hits") or 0)
            mm = int(sd.get("misses") or 0)
            hr_s = sd.get("hit_rate")
            if hr_s is not None:
                pct_s = int(round(float(hr_s) * 100))
                pct_s_str = f"{pct_s}%"
            else:
                pct_s_str = "N/A"
            # e.g. Long ideas: 61% (17/11).
            side_parts.append(f"{side_key.capitalize()} ideas: {pct_s_str} ({hh}/{mm}).")
        if side_parts:
            # Join with space to keep single line as in example, but also handle multiline
            lines.append(" ".join(side_parts))

        # Per-symbol breakdown — only for requested symbols
        if symbols:
            try:
                uniq: list[str] = []
                seen: set[str] = set()
                for s in symbols:
                    try:
                        u = str(s).strip().upper()
                    except Exception:
                        continue
                    if not u or u in seen:
                        continue
                    seen.add(u)
                    uniq.append(u)
            except Exception:
                uniq = []
            for sym in uniq:
                try:
                    st = calibration_stats(symbol=sym, days=window_days)
                    nn = int(st.get("n") or 0)
                    if nn == 0:
                        # omit sections with zero data
                        continue
                    if nn < 3:
                        lines.append(f"{sym}-specific: {nn} evaluated, too few to calibrate.")
                    else:
                        hh = int(st.get("hits") or 0)
                        mm = int(st.get("misses") or 0)
                        hr_s = st.get("hit_rate")
                        if hr_s is not None:
                            pct_s = int(round(float(hr_s) * 100))
                            pct_s_str = f"{pct_s}%"
                        else:
                            pct_s_str = "N/A"
                        avg_s = st.get("avg_return_pct")
                        if avg_s is not None:
                            try:
                                avg_f = float(avg_s)
                                avg_s_str = f"{avg_f:+.1f}%"
                            except Exception:
                                avg_s_str = "N/A"
                        else:
                            avg_s_str = "N/A"
                        lines.append(f"{sym}: {pct_s_str} hit rate ({hh} hits / {mm} misses), avg {avg_s_str}.")
                except Exception:
                    continue

        if len(lines) <= 1:
            # only header, no data lines — treat as empty
            return ""
        return "\n".join(lines) + "\n"
    except Exception as exc:
        log.debug("calibration_block failed: %s", exc)
        return ""
