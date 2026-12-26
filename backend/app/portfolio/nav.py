"""Household NAV and the two numbers the desk must not confuse (review #2 §4.1, Q1-1).

Before this module every caller passed **Alpaca equity** as "NAV" while reading a ledger that also
contained Questrade core rows. Core then read as hundreds of percent of NAV, bucket bands were
meaningless, and satellite sizing was measured against the wrong denominator.

Two numbers, each with one job:

* **household NAV** — every ledger row marked to market, FX-converted, plus broker cash and any
  declared external cash. Used for bucket bands, the allocation stance, risk-per-trade %, open
  risk, drawdown and the scoreboard.
* **tradable equity / buying power** — the Alpaca account. Used only for "can this order be
  funded" and the live notional caps.

Marks come from the best available source, in order: broker mark, bar-cache close, an imported
`market_value`, then cost — and a mark that fell through to cost is reported in `stale_marks`
rather than silently treated as live.
"""

from __future__ import annotations

import logging
import time
from typing import Any

log = logging.getLogger("axiom.portfolio.nav")

FX_PAIR = "CADUSD=X"


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def fx_cad_usd(fallback: float | None = None) -> tuple[float, str]:
    """CAD→USD from the bar cache, else the caller's rate. Returns (rate, source)."""
    try:
        from ..data.local_cache import LocalCache

        cache = LocalCache()
        df = cache.load(FX_PAIR)
        if df is not None and len(df):
            close = _f(df["Close"].iloc[-1] if "Close" in df else None)
            if close and close > 0:
                return float(close), "cache"
    except Exception:  # noqa: BLE001 — a missing FX pair must not break the page
        pass
    if fallback and fallback > 0:
        return float(fallback), "assumed"
    return 1.0, "assumed"


def mark_for(row: dict, marks: dict[str, float] | None) -> tuple[float | None, str]:
    """(price, source) for one ledger row."""
    marks = marks or {}
    sym = str(row.get("symbol") or "").upper()
    price = _f(marks.get(sym))
    if price:
        return price, "mark"
    price = _f(row.get("current_price")) or _f(row.get("last_price"))
    if price:
        return price, "broker"
    qty = abs(_f(row.get("qty")) or 0.0)
    mv = _f(row.get("market_value"))
    if mv and qty:
        return mv / qty, "imported_value"
    price = _f(row.get("avg_entry"))
    if price:
        return price, "cost"
    return None, "none"


def household_nav(
    rows: list[dict],
    *,
    account_equity: float | None = None,
    buying_power: float | None = None,
    marks: dict[str, float] | None = None,
    fx: float | None = None,
    external_cash: float = 0.0,
    policy: dict | None = None,
) -> dict:
    """Value the whole book and report the two NAVs separately.

    An explicit ``fx`` is authoritative (an operator or a request passed it); otherwise use the
    cached CADUSD bar, then the policy's stored fallback. The old order let a cached bar override
    the caller's explicit rate.
    """
    if fx is not None and _f(fx):
        rate, fx_source = float(_f(fx)), "explicit"
    else:
        policy_fx = _f(((policy or {}).get("core_external") or {}).get("fx_cad_usd"))
        rate, fx_source = fx_cad_usd(policy_fx)
    open_rows = [
        r
        for r in (rows or [])
        if str(r.get("status") or "open") in ("open", "pending", "closing")
    ]
    by_bucket: dict[str, float] = {}
    by_broker: dict[str, float] = {}
    stale: list[str] = []
    alpaca_value = 0.0
    external_value = 0.0
    for row in open_rows:
        qty = abs(_f(row.get("qty")) or 0.0)
        if qty <= 0:
            continue
        price, source = mark_for(row, marks)
        if price is None:
            stale.append(str(row.get("symbol") or "?"))
            continue
        value = qty * price
        if str(row.get("currency") or "USD").upper() == "CAD":
            value *= rate
        if source == "cost":
            stale.append(str(row.get("symbol") or "?"))
        broker = str(row.get("broker") or "alpaca")
        is_alpaca = broker == "alpaca" and bool(row.get("tradable", True))
        if is_alpaca:
            alpaca_value += value
        else:
            external_value += value
        bucket = str(row.get("bucket") or "satellite")
        by_bucket[bucket] = by_bucket.get(bucket, 0.0) + value
        by_broker[broker] = by_broker.get(broker, 0.0) + value

    cash = max(0.0, _f(external_cash) or 0.0)
    # The Alpaca account's equity already includes its positions and cash; summing both would
    # double count. External holdings (Questrade) are added on top.
    tradable = _f(account_equity)
    alpaca_component = tradable if tradable is not None else alpaca_value
    invested = alpaca_component + external_value
    household = invested + cash
    return {
        "household_nav": round(household, 2),
        "tradable_component": round(float(alpaca_component or 0.0), 2),
        "external_holdings": round(external_value, 2),
        "invested": round(invested, 2),
        "external_cash": round(cash, 2),
        "tradable_equity": round(tradable, 2) if tradable is not None else None,
        "buying_power": round(_f(buying_power) or 0.0, 2) if buying_power is not None else None,
        "by_bucket": {k: round(v, 2) for k, v in by_bucket.items()},
        "by_broker": {k: round(v, 2) for k, v in by_broker.items()},
        "fx_cad_usd": round(rate, 5),
        "fx_source": fx_source,
        "stale_marks": sorted(set(stale)),
        "marked_at": time.time(),
        "positions": len(open_rows),
        "note": (
            "household NAV = Alpaca equity + external holdings (FX-converted) + external cash; "
            "tradable_equity is the Alpaca account only"
        ),
    }


def nav_for_sizing(
    rows: list[dict],
    *,
    account_equity: float | None,
    policy: dict | None = None,
    marks: dict[str, float] | None = None,
    fx: float | None = None,
) -> dict:
    """The pair `oms.submit` needs: risk NAV and the tradable account."""
    pol = policy or {}
    ext_cash = _f(((pol.get("core_external") or {}).get("cash"))) or 0.0
    snap = household_nav(
        rows,
        account_equity=account_equity,
        buying_power=account_equity,
        marks=marks,
        external_cash=ext_cash,
        policy=pol,
        # Only an explicit query/operator rate is passed as authoritative. With no override,
        # household_nav uses the cache first and the policy's stored rate as the fallback.
        fx=_f(fx),
    )
    basis = str(((pol.get("risk") or {}).get("nav_basis") or "household")).lower()
    risk_nav = snap["household_nav"] if basis == "household" else (snap["tradable_equity"] or 0.0)
    if not risk_nav:
        risk_nav = snap["tradable_equity"] or 0.0
    return {"risk_nav": risk_nav, "account_equity": snap["tradable_equity"], "snapshot": snap}
