"""P&L attribution (FundCount / Bloomberg-PORT style, feature #6).

Breaks down realized P&L from the actual trade/journal history into which
symbols, strategies, plans, and sectors drove profit over a period, and how
much of it came from following Axiom plans vs ad-hoc trades.

Data model this module reads (all fields optional / tolerant — a missing
field just skips gracefully, never crashes):

  Trade (journal ``TradeJournal`` or Alpaca order)::
    {symbol, side, entry, exit, qty, pnl, r_multiple, risk, date, ts, setup,
     strategy?, plan_id?, ...}

  Plan (agent/plan.py ``PlanStore``)::
    {id, ts, date, kind, title, strategy?, trade_plan: [...], ...}

  Trade idea (the plan's ``trade_plan`` ticket)::
    {symbol, instrument, side, entry, stop, target, size, risk_pct,
     confidence, strategy?, setup?, ...}

A trade counts as a *plan* trade when its symbol appears in any plan's
``trade_plan`` within the analysis period (matched by symbol); otherwise it is
*ad-hoc*. The strategy attribution for a plan trade comes from the matching
plan's strategy name (or the idea's own ``strategy``/``setup``), and falls back
to "Ad-hoc" for un-matched trades.

Stdlib-only. Every output value is JSON-safe (native floats / strings / ints /
bools; NaN/Inf -> None).
"""

from __future__ import annotations

import time

try:
    from .risk import SYMBOL_SECTOR
except Exception:  # noqa: BLE001 — never let an import break attribution
    SYMBOL_SECTOR = {}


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
# trade / plan helpers
# ---------------------------------------------------------------------------


def _symbol_of(item: dict) -> str:
    return str(item.get("symbol") or "").upper().strip()


def _date_of(item: dict) -> str:
    """A trade/plan date as 'YYYY-MM-DD' (best effort)."""
    d = item.get("date") or item.get("plan_date")
    if d:
        return str(d)[:10]
    ts = item.get("ts") or item.get("timestamp") or item.get("filled_at") or item.get("submitted_at")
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


def _trade_pnl(trade: dict) -> float | None:
    """Realized P&L for a trade. Prefers the stored ``pnl``; otherwise
    recomputes from entry/exit/qty/side. Returns None when unavailable."""
    pnl = _num(trade.get("pnl"))
    if pnl is not None:
        return pnl
    entry = _num(trade.get("entry"))
    exit_ = _num(trade.get("exit")) or _num(trade.get("exit_price"))
    qty = _num(trade.get("qty"))
    if entry is None or exit_ is None or qty is None:
        return None
    side = str(trade.get("side") or "long").lower()
    direction = 1.0 if side == "long" else -1.0
    return _f(direction * (exit_ - entry) * qty, 2)


def _strategy_of(item: dict) -> str:
    """The grouping key for a plan/idea: the idea/plan's strategy name when
    present, else the plan's kind, else a fallback."""
    for key in ("strategy", "plugin", "strategy_name", "setup"):
        v = item.get(key)
        if v:
            return str(v)
    return ""


def _sector_of(symbol: str) -> str:
    return str(SYMBOL_SECTOR.get(symbol) or "Other")


# ---------------------------------------------------------------------------
# matching trades to plans
# ---------------------------------------------------------------------------


def _plan_symbols(plans: list[dict]) -> set[str]:
    """All symbols covered by any plan's trade_plan (or the plan.symbol)."""
    out: set[str] = set()
    for p in plans or []:
        if not isinstance(p, dict):
            continue
        if p.get("symbol"):
            out.add(_symbol_of(p))
        for idea in p.get("trade_plan") or []:
            if isinstance(idea, dict) and idea.get("symbol"):
                out.add(_symbol_of(idea))
    return out


def _plan_for_trade(trade: dict, plans: list[dict], plans_by_symbol: dict[str, list[dict]]) -> dict | None:
    """Find the most plausible plan for a trade: any plan (newest first) whose
    trade_plan contains the trade's symbol. Returns the plan dict or None."""
    sym = _symbol_of(trade)
    cands = plans_by_symbol.get(sym) or []
    for p in cands:
        if not isinstance(p, dict):
            continue
        for idea in p.get("trade_plan") or []:
            if isinstance(idea, dict) and _symbol_of(idea) == sym:
                return p
    return None


# ---------------------------------------------------------------------------
# attribution overview
# ---------------------------------------------------------------------------


def attribution_overview(trades: list[dict], plans: list[dict], period_days: int = 30) -> dict:
    """Compute realized P&L attribution across dimensions.

    Args:
        trades: list of trade dicts (journal ``TradeJournal`` shape).
        plans:  list of full plan dicts (``PlanStore.get`` shape).
        period_days: lookback window; trades dated within this many days of
            "now" are included (trades with no usable date are always kept).

    Returns::
        {
          by_symbol:   [{symbol, pnl, n_trades, win_rate}],
          by_plan:     [{plan_id, title, kind, date, pnl, n_trades}],
          by_strategy: [{strategy, pnl, n_trades}],
          plan_vs_adhoc: {plan: {pnl, n}, adhoc: {pnl, n}},
          by_sector:   [{sector, pnl, n_trades}],
          totals:      {total_pnl, n_trades, n_wins, win_rate, period_days, start, end},
        }

    Be defensive: any missing field -> skip gracefully, never crash. Every
    value is JSON-safe.
    """
    plans = [p for p in (plans or []) if isinstance(p, dict)]

    # Build a {SYMBOL: [plans]} index once.
    plans_by_symbol: dict[str, list[dict]] = {}
    for p in plans:
        syms = {_symbol_of(p)} if p.get("symbol") else set()
        syms.update(_symbol_of(i) for i in (p.get("trade_plan") or []) if isinstance(i, dict) and i.get("symbol"))
        for s in syms:
            if s:
                plans_by_symbol.setdefault(s, []).append(p)

    # Window: cutoff based on the latest trade/plan date (or now).
    cutoff_ts = time.time() - period_days * 86400.0

    rows: list[dict] = []
    for trade in trades or []:
        if not isinstance(trade, dict):
            continue
        pnl = _trade_pnl(trade)
        if pnl is None:
            continue  # no usable realized P&L
        sym = _symbol_of(trade)
        date = _date_of(trade)
        if date:
            ts = _epoch_of(date)
            if ts is not None and ts < cutoff_ts:
                continue  # outside the window
        plan = _plan_for_trade(trade, plans, plans_by_symbol)
        strategy = _strategy_of(trade)
        if not strategy and plan is not None:
            strategy = _strategy_of(plan)
        rows.append(
            {
                "symbol": sym or "—",
                "pnl": pnl,
                "strategy": strategy or "Ad-hoc",
                "is_plan": plan is not None,
                "plan": plan,
                "date": date,
            }
        )

    # ---- by_symbol ----
    by_symbol: dict[str, dict] = {}
    for r in rows:
        s = r["symbol"]
        b = by_symbol.setdefault(s, {"symbol": s, "pnl": 0.0, "n_trades": 0, "wins": 0})
        b["pnl"] += r["pnl"]
        b["n_trades"] += 1
        if r["pnl"] > 0:
            b["wins"] += 1

    # ---- by_plan ----
    by_plan: dict[str, dict] = {}
    for r in rows:
        p = r["plan"]
        if p is None:
            continue
        key = str(p.get("id") or "unknown")
        b = by_plan.setdefault(
            key,
            {
                "plan_id": key,
                "title": p.get("title") or "Untitled plan",
                "kind": p.get("kind") or "manual",
                "date": p.get("date") or "",
                "pnl": 0.0,
                "n_trades": 0,
            },
        )
        b["pnl"] += r["pnl"]
        b["n_trades"] += 1

    # ---- by_strategy ----
    by_strategy: dict[str, dict] = {}
    for r in rows:
        s = r["strategy"] or "Ad-hoc"
        b = by_strategy.setdefault(s, {"strategy": s, "pnl": 0.0, "n_trades": 0})
        b["pnl"] += r["pnl"]
        b["n_trades"] += 1

    # ---- plan vs ad-hoc ----
    plan_pnl = sum(r["pnl"] for r in rows if r["is_plan"])
    adhoc_pnl = sum(r["pnl"] for r in rows if not r["is_plan"])
    plan_n = sum(1 for r in rows if r["is_plan"])
    adhoc_n = len(rows) - plan_n

    # ---- by_sector ----
    by_sector: dict[str, dict] = {}
    for r in rows:
        s = _sector_of(r["symbol"])
        b = by_sector.setdefault(s, {"sector": s, "pnl": 0.0, "n_trades": 0})
        b["pnl"] += r["pnl"]
        b["n_trades"] += 1

    # ---- totals ----
    total_pnl = sum(r["pnl"] for r in rows)
    n = len(rows)
    wins = sum(1 for r in rows if r["pnl"] > 0)
    start = min((r["date"] for r in rows if r["date"]), default="")
    end = max((r["date"] for r in rows if r["date"]), default="")

    def _symbol_rows() -> list[dict]:
        out = []
        for b in by_symbol.values():
            out.append(
                {
                    "symbol": b["symbol"],
                    "pnl": _f(b["pnl"], 2),
                    "n_trades": b["n_trades"],
                    "win_rate": _f(b["wins"] / b["n_trades"], 4) if b["n_trades"] else None,
                }
            )
        out.sort(key=lambda x: x["pnl"], reverse=True)
        return out

    return {
        "by_symbol": _symbol_rows(),
        "by_plan": sorted(
            [{"plan_id": b["plan_id"], "title": b["title"], "kind": b["kind"], "date": b["date"],
              "pnl": _f(b["pnl"], 2), "n_trades": b["n_trades"]} for b in by_plan.values()],
            key=lambda x: x["pnl"],
            reverse=True,
        ),
        "by_strategy": sorted(
            [{"strategy": b["strategy"], "pnl": _f(b["pnl"], 2), "n_trades": b["n_trades"]}
             for b in by_strategy.values()],
            key=lambda x: x["pnl"],
            reverse=True,
        ),
        "plan_vs_adhoc": {
            "plan": {"pnl": _f(plan_pnl, 2), "n": plan_n},
            "adhoc": {"pnl": _f(adhoc_pnl, 2), "n": adhoc_n},
        },
        "by_sector": sorted(
            [{"sector": b["sector"], "pnl": _f(b["pnl"], 2), "n_trades": b["n_trades"]}
             for b in by_sector.values()],
            key=lambda x: x["pnl"],
            reverse=True,
        ),
        "totals": {
            "total_pnl": _f(total_pnl, 2),
            "n_trades": n,
            "n_wins": wins,
            "win_rate": _f(wins / n, 4) if n else None,
            "period_days": period_days,
            "start": start,
            "end": end,
        },
    }


def _epoch_of(date: str) -> float | None:
    """Best-effort epoch seconds for a 'YYYY-MM-DD' date string."""
    d = str(date or "").strip()
    if not d:
        return None
    try:
        return time.mktime(time.strptime(d[:10], "%Y-%m-%d"))
    except (ValueError, OSError):
        return None
