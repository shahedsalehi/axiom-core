"""Plan grading + per-strategy equity-curve analytics (closed-loop feedback).

After a trade plan executes (or its ideas close), grade it: hit rate,
R-multiple, expectancy, and max adverse/favorable excursion (MAE/MFE). Then
roll the graded ideas up into per-strategy cumulative-R curves so the desk can
see which plans/strategies actually pay.

Data model this module reads (all fields optional / tolerant):

  Plan (agent/plan.py ``PlanStore``)::
    {id, ts, date, kind, title, trade_plan: [...], ...}

  Trade idea (the "ticket" shape of feature #43 / #47)::
    {symbol, instrument, side, entry, stop, target, size, risk_pct,
     confidence, strategy?, setup?, ...}

  Trade (journal ``TradeJournal`` or Alpaca order)::
    {symbol, side, entry, exit, qty, pnl, r_multiple, risk, date, ts, ...}

  Bars (any OHLC records; ``to_records`` shape or {date/open/high/low/close})::
    [{t, o, h, l, c}, ...]  or  [{date, open, high, low, close}, ...]

Stdlib-only. Every output value is JSON-safe (native floats / strings / ints /
bools; NaN/Inf -> None).
"""

from __future__ import annotations

import time
from typing import Any

_CLOSED_OUTCOMES = ("win", "loss")


# ---------------------------------------------------------------------------
# small JSON-safe numeric helpers
# ---------------------------------------------------------------------------


def _num(v) -> float | None:
    """Coerce a value to a finite float, else None (JSON-safe)."""
    try:
        if v is None or v == "":
            return None
        f = float(v)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _f(v, n: int = 4):
    """Round a float to ``n`` decimals (or pass None through unchanged)."""
    if v is None:
        return None
    return round(v, n)


# ---------------------------------------------------------------------------
# context / strategy / date extraction
# ---------------------------------------------------------------------------


def _idea_context(plan: dict) -> dict:
    """Normalize whatever the caller handed to ``grade_plan`` into one idea.

    A whole plan (with a non-empty ``trade_plan`` and no inline ``entry``)
    degrades to its first idea; otherwise the dict is treated as a single
    idea-shaped context. The parent plan's id / date / kind / strategy are
    stamped onto the idea when the idea doesn't carry them itself.
    """
    p = dict(plan or {})
    pid = str(p.get("plan_id") or p.get("id") or "")
    if not p.get("entry") and isinstance(p.get("trade_plan"), list) and p.get("trade_plan"):
        idea = dict(p["trade_plan"][0])
        idea.setdefault("plan_id", pid)
        if not idea.get("date"):
            idea["date"] = p.get("date")
        if not idea.get("ts"):
            idea["ts"] = p.get("ts")
        if not idea.get("kind"):
            idea["kind"] = p.get("kind")
        if not idea.get("strategy"):
            idea["strategy"] = p.get("strategy")
        return idea
    p.setdefault("plan_id", pid)
    return p


def _strategy_of(item: dict) -> str:
    """The grouping key for a graded idea: the idea/plan's strategy name when
    present, else the plan's kind (morning/weekly/manual), else 'unassigned'."""
    for key in ("strategy", "plugin", "strategy_name", "setup"):
        v = item.get(key)
        if v:
            return str(v)
    kind = str(item.get("kind") or "")
    return kind or "unassigned"


def _date_of(item: dict) -> str:
    """A plan/idea/trade date as 'YYYY-MM-DD' (best effort)."""
    d = item.get("date") or item.get("plan_date")
    if d:
        return str(d)[:10]
    ts = item.get("ts") or item.get("timestamp") or item.get("filled_at") or item.get("submitted_at") or item.get("run_started_at")
    if ts:
        s = str(ts)
        if "T" in s:
            return s.split("T")[0]
        try:
            f = float(s)
            if f > 1e11:
                f = f / 1000.0  # epoch millis
            return time.strftime("%Y-%m-%d", time.localtime(f))
        except (TypeError, ValueError, OSError):
            return s
    return ""


# ---------------------------------------------------------------------------
# bars handling
# ---------------------------------------------------------------------------


def _norm_bars(bars: list[dict] | None) -> list[dict]:
    """Normalize OHLC bar records to {date, high, low, close} sorted by date.

    Accepts the compact ``to_records`` shape ({t,o,h,l,c}) as well as the
    expanded {date, open, high, low, close} shape (any case).
    """
    out: list[dict] = []
    for b in bars or []:
        if not isinstance(b, dict):
            continue
        date = str(b.get("date") or b.get("t") or b.get("timestamp") or b.get("ts") or "")
        date = date.split("T")[0].strip()
        high = _num(b.get("h") if b.get("h") is not None else b.get("high"))
        low = _num(b.get("l") if b.get("l") is not None else b.get("low"))
        close = _num(b.get("c") if b.get("c") is not None else b.get("close"))
        o = _num(b.get("o") if b.get("o") is not None else b.get("open"))
        if high is None:
            high = max([x for x in (o, close) if x is not None], default=None)
        if low is None:
            low = min([x for x in (o, close) if x is not None], default=None)
        if date and (high is not None or low is not None or close is not None):
            out.append({"date": date, "high": high, "low": low, "close": close})
    out.sort(key=lambda b: b["date"])
    return out


# ---------------------------------------------------------------------------
# trade matching
# ---------------------------------------------------------------------------


def _match_trade(trades: list[dict] | None, symbol: str, date: str = "") -> dict | None:
    """Pick the trade most plausibly tied to an idea: same symbol, prefer
    closed trades, prefer trades at/after the plan date, earliest first."""
    if not trades or not symbol:
        return None
    sym = symbol.upper()
    cands = [t for t in trades if isinstance(t, dict) and str(t.get("symbol") or "").upper() == sym]
    if not cands:
        return None
    closed = [t for t in cands if t.get("exit") is not None or t.get("pnl") is not None]
    pool = closed or cands
    if date:
        dated = [t for t in pool if _date_of(t) >= date]
        if dated:
            pool = dated
    pool = sorted(pool, key=lambda t: _date_of(t))
    return pool[0]


# ---------------------------------------------------------------------------
# grade_plan
# ---------------------------------------------------------------------------


def grade_plan(plan: dict, trades: list[dict] | None = None, bars: list[dict] | None = None) -> dict:
    """Grade one trade idea (plan/idea context) once it has executed or closed.

    Returns::

        {plan_id, symbol, side, strategy, date, status, hit, r_multiple,
         mae_r, mfe_r, exit_price, exit_date, outcome}

    * ``hit`` — True when the exit reached the target / trade P&L was positive,
      False when it stopped out / P&L was negative, else None.
    * ``r_multiple`` — realized P&L / (entry - stop) dollar risk (R-multiple).
      Uses the trade's own ``r_multiple`` when available; otherwise computed
      from the actual fill/exit prices, or inferred from the plan vs later bars
      when no trade exists.
    * ``mae_r`` / ``mfe_r`` — max adverse / favorable excursion in R units
      between entry and exit (None when no bars are supplied).
    * ``outcome`` — "win" | "loss" | "open" | "unresolved".
    """
    idea = _idea_context(plan)
    plan_id = str(idea.get("plan_id") or "")
    symbol = str(idea.get("symbol") or "").upper()
    side = str(idea.get("side") or "long").lower()
    strategy = _strategy_of(idea)
    date = _date_of(idea)

    entry = _num(idea.get("entry"))
    stop = _num(idea.get("stop"))
    target = _num(idea.get("target"))
    direction = 1.0 if side == "long" else -1.0
    qty = _num(idea.get("qty")) or 1.0

    base: dict[str, Any] = {
        "plan_id": plan_id,
        "symbol": symbol,
        "side": side,
        "strategy": strategy,
        "date": date,
        "status": "unresolved",
        "hit": None,
        "r_multiple": None,
        "mae_r": None,
        "mfe_r": None,
        "exit_price": None,
        "exit_date": None,
        "outcome": "unresolved",
    }

    trade = _match_trade(trades, symbol, date)
    trade_open = bool(
        trade is not None and trade.get("exit") is None and trade.get("pnl") is None
    )

    risk_per_share = None
    if entry is not None and stop is not None:
        risk_per_share = abs(entry - stop)
    elif trade is not None and entry is not None:
        r = _num(trade.get("risk"))
        if r is not None and r > 0:
            risk_per_share = r / qty
    if risk_per_share is None or risk_per_share <= 0:
        # no defined risk -> cannot express an R-multiple
        base["mae_r"], base["mfe_r"] = _excursion(bars, date, side, entry, None, None)
        return base

    exit_price: float | None = None
    pnl: float | None = None
    exit_date: str = ""
    if trade is not None:
        pnl = _num(trade.get("pnl"))
        exit_price = _num(trade.get("exit")) or _num(trade.get("exit_price"))
        exit_date = _date_of(trade)
        if pnl is None and exit_price is not None and entry is not None:
            pnl = direction * (exit_price - entry) * qty

    if trade is not None and pnl is not None:
        # ---- resolved from actual fill / exit prices ----
        r_mul = _num(trade.get("r_multiple"))
        if r_mul is None:
            r_mul = pnl / (risk_per_share * qty) if risk_per_share * qty else None
        base["r_multiple"] = _f(r_mul)
        base["hit"] = bool(pnl > 0)
        base["exit_price"] = _f(exit_price)
        base["exit_date"] = exit_date or date
        base["status"] = "resolved"
        base["outcome"] = "win" if pnl > 0 else "loss"
    else:
        # ---- infer from the plan vs later bars (or leave open/unresolved) ----
        resolved = _resolve_from_bars(
            bars, date, side, entry, stop, target, direction, risk_per_share, qty,
            has_open_trade=trade_open,
        )
        base.update(resolved)

    base["mae_r"], base["mfe_r"] = _excursion(
        bars, date, side, entry, risk_per_share, base.get("exit_date")
    )
    return base


def _resolve_from_bars(
    bars: list[dict] | None,
    date: str,
    side: str,
    entry: float | None,
    stop: float | None,
    target: float | None,
    direction: float,
    risk_per_share: float,
    qty: float,
    has_open_trade: bool = False,
) -> dict:
    """Resolve an idea against later bars: first bar where stop (loss) or
    target (win) is touched decides. On a bar where both are touched the stop
    is assumed to fill first (conservative). Never resolved -> still "open"
    when there is a matched open trade or bars after the entry date, else
    "unresolved"."""
    base = {"status": "unresolved", "hit": None, "r_multiple": None,
            "exit_price": None, "exit_date": None, "outcome": "unresolved"}
    norm = _norm_bars(bars)
    if stop is None and target is None:
        return base
    after = [b for b in norm if b["date"] >= date] if date else norm
    if not after:
        if has_open_trade:
            base["status"] = "open"
            base["outcome"] = "open"
        return base
    for b in after:
        hi = b["high"] if b["high"] is not None else b["close"]
        lo = b["low"] if b["low"] is not None else b["close"]
        stop_hit = lo is not None and stop is not None and (
            (side == "long" and lo <= stop) or (side == "short" and hi >= stop)
        )
        tgt_hit = hi is not None and target is not None and (
            (side == "long" and hi >= target) or (side == "short" and lo <= target)
        )
        if stop_hit:
            r = direction * (stop - entry) / risk_per_share
            base.update({
                "status": "resolved",
                "hit": False,
                "r_multiple": _f(r),
                "exit_price": _f(stop),
                "exit_date": b["date"],
                "outcome": "loss",
            })
            return base
        if tgt_hit:
            r = direction * (target - entry) / risk_per_share
            base.update({
                "status": "resolved",
                "hit": True,
                "r_multiple": _f(r),
                "exit_price": _f(target),
                "exit_date": b["date"],
                "outcome": "win",
            })
            return base
    if has_open_trade or after:
        base["status"] = "open"
        base["outcome"] = "open"
    return base


def _excursion(
    bars: list[dict] | None,
    date: str,
    side: str,
    entry: float | None,
    risk_per_share: float | None,
    exit_date: str | None = None,
):
    """MAE / MFE in R units between entry and exit. Returns (mae_r, mfe_r)."""
    if entry is None or not risk_per_share or risk_per_share <= 0:
        return None, None
    norm = _norm_bars(bars)
    if not norm:
        return None, None
    after = [b for b in norm if b["date"] >= date] if date else norm
    if not after:
        return None, None
    if exit_date:
        after = [b for b in after if b["date"] <= exit_date]
    lows = [b["low"] for b in after if b["low"] is not None]
    highs = [b["high"] for b in after if b["high"] is not None]
    if not lows and not highs:
        closes = [b["close"] for b in after if b["close"] is not None]
        if not closes:
            return None, None
        lows = highs = closes
    min_low = min(lows)
    max_high = max(highs)
    if side == "long":
        mae = max(0.0, entry - min_low)
        mfe = max(0.0, max_high - entry)
    else:
        mae = max(0.0, max_high - entry)
        mfe = max(0.0, entry - min_low)
    return _f(mae / risk_per_share), _f(mfe / risk_per_share)


# ---------------------------------------------------------------------------
# strategy curves
# ---------------------------------------------------------------------------


def strategy_curves(
    plans: list[dict],
    trades: list[dict] | None = None,
    bars_by_symbol: dict[str, list[dict]] | None = None,
) -> dict:
    """Roll graded plan ideas into per-strategy analytics (feature: closed-loop).

    Grades every idea of every plan, then groups the **closed** grades
    (win/loss — plans with no outcome are skipped) by strategy name and builds::

        {
          "strategies": [
            {name, count, win_rate, expectancy_r, avg_r, total_r,
             curve: [{date, cumulative_r}, ...]},
            ...
          ],
          "overall": {n_plans, n_ideas, wins, losses, win_rate, avg_r,
                      total_r, expectancy_r}
        }

    ``bars_by_symbol`` is an optional {SYMBOL: bars} map used for bar-based
    grading and MAE/MFE.
    """
    bars_by_symbol = bars_by_symbol or {}
    graded: list[dict] = []
    for plan in plans or []:
        if not isinstance(plan, dict):
            continue
        ideas = plan.get("trade_plan")
        if not isinstance(ideas, list) or not ideas:
            if plan.get("symbol") or plan.get("entry"):
                graded.append(
                    grade_plan(plan, trades, bars_by_symbol.get(str(plan.get("symbol") or "").upper()))
                )
            continue
        for idea in ideas:
            if not isinstance(idea, dict):
                continue
            ctx = dict(idea)
            ctx["plan_id"] = str(ctx.get("plan_id") or plan.get("id") or "")
            if not ctx.get("date"):
                ctx["date"] = plan.get("date")
            if not ctx.get("ts"):
                ctx["ts"] = plan.get("ts")
            if not ctx.get("kind"):
                ctx["kind"] = plan.get("kind")
            if not ctx.get("strategy"):
                ctx["strategy"] = plan.get("strategy")
            graded.append(
                grade_plan(ctx, trades, bars_by_symbol.get(str(ctx.get("symbol") or "").upper()))
            )

    closed = [g for g in graded if g.get("outcome") in _CLOSED_OUTCOMES]
    by_name: dict[str, list[dict]] = {}
    for g in closed:
        by_name.setdefault(g.get("strategy") or "unassigned", []).append(g)

    strategies = []
    for name, entries in sorted(by_name.items()):
        entries.sort(key=lambda e: (e.get("date") or "", e.get("plan_id") or ""))
        curve = []
        cum = 0.0
        for e in entries:
            r = _num(e.get("r_multiple")) or 0.0
            cum += r
            curve.append({"date": e.get("date") or "", "cumulative_r": _f(cum)})
        r_all = [r for r in (_num(e.get("r_multiple")) for e in entries) if r is not None]
        n = len(r_all)
        wins = [r for r in r_all if r > 0]
        losses = [abs(r) for r in r_all if r < 0]
        win_rate = len(wins) / n if n else 0.0
        avg_win = sum(wins) / len(wins) if wins else 0.0
        avg_loss = sum(losses) / len(losses) if losses else 0.0
        expectancy = win_rate * avg_win - (1.0 - win_rate) * avg_loss
        strategies.append(
            {
                "name": name,
                "count": n,
                "win_rate": _f(win_rate),
                "expectancy_r": _f(expectancy),
                "avg_r": _f(sum(r_all) / n) if n else None,
                "total_r": _f(sum(r_all)),
                "curve": curve,
            }
        )

    overall = _overall_stats(closed)
    return {"strategies": strategies, "overall": overall}


def _overall_stats(closed: list[dict]) -> dict:
    """Aggregate stats over all closed (graded) ideas."""
    n = len(closed)
    wins = sum(1 for g in closed if g.get("outcome") == "win")
    r_all = [r for r in (_num(g.get("r_multiple")) for g in closed) if r is not None]
    total_r = sum(r_all) if r_all else 0.0
    plan_ids = {g.get("plan_id") for g in closed if g.get("plan_id")}
    return {
        "n_plans": len(plan_ids),
        "n_ideas": n,
        "wins": wins,
        "losses": n - wins,
        "win_rate": _f(wins / n) if n else None,
        "avg_r": _f(total_r / n) if n else None,
        "total_r": _f(total_r),
        "expectancy_r": _f(total_r / n) if n else None,
    }
