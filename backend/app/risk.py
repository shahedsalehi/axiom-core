"""Pre-trade risk gate logic.

All rule functions are pure: they take account/positions/orders/history data
and return a check dict.  The endpoint in ``app.main`` is responsible for
fetching live data from Alpaca and never raising.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

# Simple symbol -> sector mapping for concentration checks.  Determining the
# real sector from Alpaca would require an extra asset query; this mapping is
# intentionally lightweight and optional.
SYMBOL_SECTOR: dict[str, str] = {
    "SPY": "Equities",
    "QQQ": "Equities",
    "IWM": "Equities",
    "DIA": "Equities",
    "XLF": "Financials",
    "XLK": "Technology",
    "XLE": "Energy",
    "XLU": "Utilities",
    "XLI": "Industrials",
    "XLP": "Consumer Staples",
    "XLB": "Materials",
    "XRT": "Consumer Discretionary",
    "GLD": "Commodities",
    "SLV": "Commodities",
    "USO": "Commodities",
    "TLT": "Treasuries",
    "IEF": "Treasuries",
    "HYG": "Credit",
    "LQD": "Credit",
    "AAPL": "Technology",
    "MSFT": "Technology",
    "GOOGL": "Technology",
    "AMZN": "Technology",
    "TSLA": "Consumer Discretionary",
    "JPM": "Financials",
    "BAC": "Financials",
    "XOM": "Energy",
    "JNJ": "Health Care",
    "PFE": "Health Care",
    "UNH": "Health Care",
}


def _f(v) -> float | None:
    """JSON-safe float coercion."""
    try:
        if v is None or v == "":
            return None
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _equity(account: dict | None) -> float | None:
    if not account:
        return None
    return _f(account.get("equity")) or _f(account.get("portfolio_value"))


def _check(rule: str, severity: str, status: str, message: str) -> dict[str, Any]:
    return {"rule": rule, "severity": severity, "status": status, "message": message}


def check_position_size(
    qty: float | None,
    entry: float,
    stop: float,
    risk_pct: float,
    account: dict | None,
    multiplier: float = 1.0,
) -> tuple[dict[str, Any], float | None]:
    """Rule 1: position size vs. risk-per-trade budget.

    Returns the check dict and the suggested quantity that keeps risk at
    exactly ``risk_pct`` of equity. For a long option ``multiplier=100`` and the
    premium *is* the max loss, so risk/contract is ``entry * 100`` — using the
    premium stop distance understated the loss by 100x.
    """
    equity = _equity(account)
    is_option = float(multiplier or 1.0) > 1.0
    risk_per_share = (entry * float(multiplier)) if is_option else (abs(entry - stop) if stop is not None else 0.0)
    if risk_per_share <= 0 or not equity or equity <= 0:
        return (
            _check(
                "position_size",
                "warn",
                "pass",
                "Cannot size risk: entry == stop or equity unavailable.",
            ),
            None,
        )

    max_risk_dollars = equity * (risk_pct / 100.0)
    # Floor the suggestion: a rounded-up 4th decimal can put the suggested quantity a
    # fraction of a cent over the budget, so "use suggested" would fail the very check
    # that produced it.
    if is_option:
        suggested_qty = float(math.floor(max_risk_dollars / risk_per_share))
    else:
        suggested_qty = math.floor((max_risk_dollars / risk_per_share) * 10_000.0) / 10_000.0

    if qty is None:
        if is_option and suggested_qty < 1:
            return (
                _check(
                    "position_size",
                    "warn",
                    "pass",
                    f"No contract fits: one costs ${risk_per_share:,.2f}, above the "
                    f"${max_risk_dollars:,.2f} ({risk_pct:g}% of equity) risk budget.",
                ),
                0.0,
            )
        return (
            _check(
                "position_size",
                "warn",
                "pass",
                f"No qty provided; suggested {suggested_qty:,.2f} {'contracts' if is_option else 'shares'} "
                f"risks ${max_risk_dollars:,.2f} ({risk_pct:g}% of equity).",
            ),
            suggested_qty,
        )

    # Contracts are indivisible: a zero suggestion is not "0.00 contracts suggested", it is
    # "the cheapest contract does not fit this budget".
    if is_option and suggested_qty < 1:
        return (
            _check(
                "position_size",
                "block",
                "fail",
                f"one contract costs ${risk_per_share:,.2f}, above the "
                f"${max_risk_dollars:,.2f} ({risk_pct:g}% of equity) risk budget.",
            ),
            0.0,
        )

    risk_dollars = qty * risk_per_share
    if risk_dollars > 2 * max_risk_dollars:
        return (
            _check(
                "position_size",
                "block",
                "fail",
                f"Risk ${risk_dollars:,.2f} exceeds {2 * risk_pct:g}% of equity "
                f"({suggested_qty:,.2f} {'contracts' if is_option else 'shares'} suggested).",
            ),
            suggested_qty,
        )
    if risk_dollars > max_risk_dollars:
        return (
            _check(
                "position_size",
                "block",
                "fail",
                f"Risk ${risk_dollars:,.2f} exceeds {risk_pct:g}% of equity "
                f"({suggested_qty:,.2f} {'contracts' if is_option else 'shares'} suggested).",
            ),
            suggested_qty,
        )

    return (
        _check(
            "position_size",
            "warn",
            "pass",
            f"Risk ${risk_dollars:,.2f} within {risk_pct:g}% of equity budget.",
        ),
        suggested_qty,
    )


def check_account_risk(
    account: dict | None,
    configured: bool,
    sizing_equity: float | None = None,
) -> dict[str, Any]:
    """Rule 2: account-level sanity / availability.

    ``sizing_equity`` is the number the caller is actually sizing against (the ticket's
    Account value). It is reported only when it differs from the broker equity, so the
    message cannot look like it is contradicting the suggested quantity.
    """
    equity = _equity(account)
    if not configured:
        return _check(
            "account_risk",
            "warn",
            "pass",
            "Alpaca not configured — risk checks limited.",
        )
    if equity is None:
        return _check(
            "account_risk",
            "warn",
            "pass",
            "Account equity unavailable — risk checks limited.",
        )
    message = f"Account equity ${equity:,.2f}."
    if sizing_equity and abs(float(sizing_equity) - equity) > 0.5:
        message = f"Account equity ${equity:,.2f} (sizing against ${float(sizing_equity):,.2f})."
    return _check(
        "account_risk",
        "warn",
        "pass",
        message,
    )


def check_max_position_value(
    qty: float | None,
    entry: float,
    account: dict | None,
    multiplier: float = 1.0,
) -> dict[str, Any]:
    """Rule 3: concentration in a single trade."""
    equity = _equity(account)
    if qty is None or equity is None or equity <= 0:
        return _check(
            "max_position_value",
            "warn",
            "pass",
            "Cannot evaluate position value: qty or equity unavailable.",
        )
    value = qty * entry * float(multiplier or 1.0)
    pct = value / equity * 100.0
    if pct > 50.0:
        return _check(
            "max_position_value",
            "block",
            "fail",
            f"Position value ${value:,.2f} is {pct:.1f}% of equity (>50% limit).",
        )
    if pct > 25.0:
        return _check(
            "max_position_value",
            "warn",
            "fail",
            f"Position value ${value:,.2f} is {pct:.1f}% of equity (>25% guideline).",
        )
    return _check(
        "max_position_value",
        "warn",
        "pass",
        f"Position value ${value:,.2f} is {pct:.1f}% of equity.",
    )


def check_concentration(
    symbol: str,
    qty: float | None,
    entry: float,
    account: dict | None,
    positions: list[dict] | None,
    multiplier: float = 1.0,
) -> dict[str, Any]:
    """Rule 4: existing symbol/sector concentration plus this trade."""
    equity = _equity(account)
    if equity is None or equity <= 0:
        return _check(
            "concentration",
            "warn",
            "pass",
            "Equity unavailable; concentration skipped.",
        )
    if not positions:
        return _check(
            "concentration",
            "warn",
            "pass",
            "No open positions; concentration check clear.",
        )

    sym = (symbol or "").upper()
    sector = _sector_of(sym)

    sym_mv = sum(_f(p.get("market_value")) or 0.0 for p in positions if (p.get("symbol") or "").upper() == sym)
    sector_mv = 0.0
    if sector:
        sector_mv = sum(
            (_f(p.get("market_value")) or 0.0)
            for p in positions
            if _sector_of((p.get("symbol") or "").upper()) == sector
        )

    new_value = (qty or 0.0) * entry * float(multiplier or 1.0)
    sym_total = sym_mv + new_value
    sector_total = sector_mv + new_value if sector else sym_total

    # Use the more concentrated exposure for the check.
    if sector and sector_total > sym_total:
        exposure = sector_total
        label = f"{sector} sector"
    else:
        exposure = sym_total
        label = sym

    pct = exposure / equity * 100.0
    if pct > 35.0:
        return _check(
            "concentration",
            "block",
            "fail",
            f"{label} exposure would be {pct:.1f}% of equity (>35% limit).",
        )
    if pct > 20.0:
        return _check(
            "concentration",
            "warn",
            "fail",
            f"{label} exposure would be {pct:.1f}% of equity (>20% guideline).",
        )
    return _check(
        "concentration",
        "warn",
        "pass",
        f"{label} exposure {pct:.1f}% of equity within limits.",
    )


def check_daily_loss(account: dict | None, history_1d: dict | None) -> dict[str, Any]:
    """Rule 5: today's drawdown vs yesterday's close."""
    equity = _equity(account)
    if equity is None or equity <= 0:
        return _check(
            "daily_loss",
            "warn",
            "pass",
            "Equity unavailable; daily loss check skipped.",
        )

    yest = None
    points = (history_1d or {}).get("points") or []
    if len(points) >= 2:
        # second-to-last point is yesterday's close; last is current
        yest = _f(points[-2].get("equity"))
    if yest is None and account:
        yest = _f(account.get("last_equity"))

    if yest is None or yest <= 0:
        return _check(
            "daily_loss",
            "warn",
            "pass",
            "Yesterday's equity unavailable; daily loss check skipped.",
        )

    loss_pct = (yest - equity) / yest * 100.0
    if loss_pct > 8.0:
        return _check(
            "daily_loss",
            "block",
            "fail",
            f"Account is down {loss_pct:.2f}% today (>8% limit).",
        )
    if loss_pct > 5.0:
        return _check(
            "daily_loss",
            "warn",
            "fail",
            f"Account is down {loss_pct:.2f}% today (>5% warning).",
        )
    return _check(
        "daily_loss",
        "warn",
        "pass",
        f"Account is down {loss_pct:.2f}% today.",
    )


def check_drawdown(account: dict | None, history_3m: dict | None) -> dict[str, Any]:
    """Rule 6: trailing drawdown from 3-month equity peak."""
    equity = _equity(account)
    points = (history_3m or {}).get("points") or []
    peak = None
    if points:
        peak = max((_f(p.get("equity")) or 0.0) for p in points)
    if peak is None and equity:
        peak = equity

    if not peak or peak <= 0 or equity is None or equity <= 0:
        return _check(
            "drawdown",
            "warn",
            "pass",
            "Portfolio history unavailable; drawdown check skipped.",
        )

    dd_pct = (peak - equity) / peak * 100.0
    if dd_pct > 15.0:
        return _check(
            "drawdown",
            "block",
            "fail",
            f"Drawdown is {dd_pct:.2f}% from 3M peak (>15% limit).",
        )
    if dd_pct > 10.0:
        return _check(
            "drawdown",
            "warn",
            "fail",
            f"Drawdown is {dd_pct:.2f}% from 3M peak (>10% warning).",
        )
    return _check(
        "drawdown",
        "warn",
        "pass",
        f"Drawdown is {dd_pct:.2f}% from 3M peak.",
    )


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    s = str(value)
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def count_day_trades(orders: list[dict] | None, lookback_days: int = 5) -> int:
    """Conservative day-trade counter for margin accounts.

    A day trade is counted when both a buy and a sell filled for the same
    symbol on the same calendar day within the lookback window.
    """
    if not orders:
        return 0
    cutoff = datetime.now(timezone.utc)
    # strip tz if naive for comparison
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=timezone.utc)
    cutoff_date = cutoff.date()

    by_sym_date: dict[tuple[str, str], set[str]] = {}
    for o in orders:
        filled_at = o.get("filled_at") or o.get("submitted_at") or o.get("created_at")
        dt = _parse_dt(filled_at)
        if dt is None:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if (cutoff_date - dt.date()).days > lookback_days:
            continue
        sym = (o.get("symbol") or "").upper()
        side = (o.get("side") or "").lower()
        if side not in ("buy", "sell"):
            continue
        key = (sym, dt.date().isoformat())
        by_sym_date.setdefault(key, set()).add(side)

    return sum(1 for sides in by_sym_date.values() if {"buy", "sell"} <= sides)


def check_pdt(
    account: dict | None,
    orders: list[dict] | None,
) -> dict[str, Any]:
    """Rule 7: pattern-day-trader warning for margin accounts."""
    if not account:
        return _check(
            "pdt",
            "warn",
            "pass",
            "Account data unavailable; PDT check skipped.",
        )

    # Treat pattern_day_trader flag or a margin-style account as in scope.
    # Alpaca's /v2/account does not expose account_type directly, so the flag
    # is the best signal we have from our parsed account dict.
    is_margin = bool(account.get("pattern_day_trader"))
    if not is_margin:
        return _check(
            "pdt",
            "warn",
            "pass",
            "Account is not flagged as a pattern day trader; PDT check clear.",
        )

    count = count_day_trades(orders)
    if count + 1 > 3:
        return _check(
            "pdt",
            "warn",
            "fail",
            f"Pattern day trader with {count} day trade(s) in the last 5 days; this trade could exceed the 3-in-5 limit.",
        )
    return _check(
        "pdt",
        "warn",
        "pass",
        f"Pattern day trader with {count} day trade(s) in the last 5 days; within 3-in-5 limit.",
    )


def _sector_of(symbol: str) -> str | None:
    """Sector for a symbol: the universe catalog first, then the legacy map.

    The catalog already carries a sector per row, so the hand-written 30-ticker dict is only
    a fallback for a symbol that is not in it (it used to be the only source, which meant
    concentration was blind to everything outside those 30 names).
    """
    sym = (symbol or "").upper()
    try:
        from .universe import build_universe

        row = build_universe().get(sym)
        if row and row.get("sector"):
            return str(row["sector"])
    except Exception:  # noqa: BLE001 — a missing catalog must not break the gate
        pass
    return SYMBOL_SECTOR.get(sym)


def precheck_for(client: Any, order: dict, risk_pct: float = 1.0) -> dict[str, Any]:
    """Run the pre-trade gate for one planned order using a broker client.

    This is the shared path ``execute_orders(enforce_risk=True)`` uses. Every broker fetch
    is isolated so an unreachable broker yields a gate result (with limited checks) instead
    of an exception; ``run_precheck`` is pure. Fail-closed callers treat a missing
    ``pass`` as a block.
    """
    idea = order.get("idea") or {}
    symbol = str(order.get("symbol") or "").upper()
    intent = str(order.get("intent") or "")
    entry = _f(order.get("limit_price")) or _f(idea.get("entry"))
    stop = _f(order.get("stop_loss")) or _f(idea.get("stop"))
    target = _f(order.get("take_profit")) or _f(idea.get("target"))
    if entry is None:
        try:
            q = client.quote(symbol) or {}
            entry = _f(q.get("last")) or _f(q.get("ask"))
        except Exception:  # noqa: BLE001
            entry = None
    entry = entry or 0.0
    stop = stop if stop is not None else entry
    target = target if target is not None else entry
    rp = _f(idea.get("risk_pct")) or _f(risk_pct) or 1.0
    qty = None if intent == "trim" else _f(order.get("qty"))

    configured = False
    account = positions = orders = history_1d = history_3m = None
    try:
        configured = bool(getattr(client, "configured", False))
    except Exception:  # noqa: BLE001
        configured = False
    if configured:
        for name, setter in (
            ("account", "account"),
            ("positions", "positions"),
            ("orders", "orders"),
        ):
            try:
                fn = getattr(client, setter)
                val = fn() if setter != "orders" else fn(status="all", limit=100)
                if name == "account":
                    account = val
                elif name == "positions":
                    positions = val
                else:
                    orders = val
            except Exception:  # noqa: BLE001
                pass
        try:
            history_1d = client.portfolio_history(period="1M", timeframe="1D")
        except Exception:  # noqa: BLE001
            history_1d = None
        try:
            history_3m = client.portfolio_history(period="3M", timeframe="1D")
        except Exception:  # noqa: BLE001
            history_3m = None

    side = "short" if str(order.get("action")) == "sell" and intent != "trim" else "long"
    instrument = str(idea.get("instrument") or order.get("instrument") or "").lower()
    multiplier = 100.0 if "option" in instrument else 1.0
    return run_precheck(
        symbol=symbol,
        side=side,
        qty=qty,
        entry=entry,
        stop=stop,
        target=target,
        risk_pct=rp,
        configured=configured,
        account=account,
        positions=positions,
        orders=orders,
        history_3m=history_3m,
        history_1d=history_1d,
        multiplier=multiplier,
    )


def run_precheck(
    symbol: str,
    side: str,
    qty: float | None,
    entry: float,
    stop: float,
    target: float,
    risk_pct: float,
    configured: bool,
    account: dict | None,
    positions: list[dict] | None,
    orders: list[dict] | None,
    history_3m: dict | None,
    history_1d: dict | None,
    multiplier: float = 1.0,
    equity_override: float | None = None,
) -> dict[str, Any]:
    """Run every pre-trade rule and return the gate result.

    ``equity_override`` is the ticket's Account value: the sizing rules (position size,
    max position value, concentration) use it, while today's P&L, drawdown and PDT stay
    measured against the broker's real account. Overwriting ``account['equity']`` instead
    would compare a $25k ticket against a $100k ``last_equity`` and report a fake 75% loss.
    """
    sizing_account = account
    if equity_override and float(equity_override) > 0:
        sizing_account = dict(account or {})
        sizing_account["equity"] = float(equity_override)
    pos_check, suggested_qty = check_position_size(
        qty, entry, stop, risk_pct, sizing_account, multiplier=multiplier
    )
    checks = [
        pos_check,
        check_account_risk(account, configured, sizing_equity=equity_override),
        check_max_position_value(qty, entry, sizing_account, multiplier=multiplier),
        check_concentration(
            symbol, qty, entry, sizing_account, positions, multiplier=multiplier
        ),
        check_daily_loss(account, history_1d),
        check_drawdown(account, history_3m),
        check_pdt(account, orders),
    ]

    blocked = any(c["severity"] == "block" and c["status"] == "fail" for c in checks)
    return {
        "pass": not blocked,
        "checks": checks,
        "suggested_qty": round(suggested_qty, 4) if suggested_qty is not None else None,
    }
