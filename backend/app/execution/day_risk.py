"""Day-trading risk guardian: PDT enforcement, intraday loss breaker & 15:50 ET auto-flat."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

DEFAULT_DAY_POLICY: dict[str, Any] = {
    "allocation_cap_pct": 0.05,
    "risk_per_trade_pct": 0.0025,
    "max_concurrent_positions": 3,
    "daily_loss_limit_pct": 0.01,
    "max_consecutive_losers": 3,
    "auto_flat_et": "15:50",
    "pdt_equity_floor": 25000.0,
    "pdt_max_day_trades_5d": 3,
}


def _hhmm_now_et(override: str | None = None) -> str:
    if override:
        return str(override).strip()
    return datetime.now(ET).strftime("%H:%M")


def session_cutoff(policy: dict, day: datetime | None = None) -> str:
    from ..data.market_hours import session_close_time

    day = day or datetime.now(ET)
    close = datetime.combine(day.date(), session_close_time(day.date()), tzinfo=ET)
    configured = datetime.combine(day.date(), time.fromisoformat(policy["auto_flat_et"]), tzinfo=ET)
    return min(configured, close - timedelta(minutes=10)).strftime("%H:%M")


def is_day_sleeve(position: dict) -> bool:
    return any(str(position.get(field) or "").strip().lower() == "day" for field in ("sleeve", "bucket"))


def check_pdt_guard(
    equity: float,
    day_trades_5d: int,
    *,
    is_margin: bool = True,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Enforce FINRA Pattern Day Trader (PDT) limit on margin accounts below $25,000."""
    pol = {**DEFAULT_DAY_POLICY, **(policy or {})}
    floor = float(pol["pdt_equity_floor"])
    max_dt = int(pol["pdt_max_day_trades_5d"])
    below_floor = bool(is_margin and float(equity) < floor)
    blocked = bool(below_floor and int(day_trades_5d) >= max_dt)
    remaining = max(0, max_dt - int(day_trades_5d)) if below_floor else None
    return {
        "blocked": blocked,
        "below_floor": below_floor,
        "equity": float(equity),
        "pdt_equity_floor": floor,
        "day_trades_5d": int(day_trades_5d),
        "remaining_day_trades": remaining,
        "reason": (
            f"PDT guard: {day_trades_5d} day trades used in rolling 5d on margin equity ${equity:,.0f} (< ${floor:,.0f})"
            if blocked
            else ""
        ),
    }


def check_day_entry(
    *,
    equity: float,
    intraday_pnl_pct: float,
    consecutive_losers: int,
    open_day_positions: int,
    day_trades_5d: int = 0,
    is_margin: bool = True,
    now_et_hhmm: str | None = None,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic pre-trade gate for new ``sleeve='day'`` entries."""
    pol = {**DEFAULT_DAY_POLICY, **(policy or {})}
    blocks: list[str] = []
    warnings: list[str] = []
    if equity <= 0:
        blocks.append("Day entries require positive account equity.")

    pdt = check_pdt_guard(equity, day_trades_5d, is_margin=is_margin, policy=pol)
    if pdt["blocked"]:
        blocks.append(pdt["reason"])
    elif pdt["below_floor"] and pdt["remaining_day_trades"] == 1:
        warnings.append("1 rolling day trade remaining before PDT threshold ($25,000).")

    loss_limit = -abs(float(pol["daily_loss_limit_pct"]))
    if float(intraday_pnl_pct) <= loss_limit:
        blocks.append(
            f"Intraday daily loss circuit breaker hit ({intraday_pnl_pct * 100:.2f}% <= {loss_limit * 100:.2f}%)."
        )

    max_losers = int(pol["max_consecutive_losers"])
    if int(consecutive_losers) >= max_losers:
        blocks.append(
            f"Consecutive-losers cooldown active ({consecutive_losers} >= {max_losers} red day trades)."
        )

    max_pos = int(pol["max_concurrent_positions"])
    if int(open_day_positions) >= max_pos:
        blocks.append(f"Max concurrent day positions reached ({open_day_positions} >= {max_pos}).")

    cur_hhmm = _hhmm_now_et(now_et_hhmm)
    cutoff = str(pol["auto_flat_et"]) if now_et_hhmm else session_cutoff(pol)
    if not now_et_hhmm:
        from ..data.market_hours import is_market_open

        if not is_market_open():
            blocks.append("The regular market session is closed.")
    if cur_hhmm >= cutoff:
        blocks.append(f"Past auto-flat cutoff ({cur_hhmm} ET >= {cutoff} ET); no new day entries.")

    risk_budget_dollars = round(float(equity) * float(pol["risk_per_trade_pct"]), 2)
    max_sleeve_notional = round(float(equity) * float(pol["allocation_cap_pct"]), 2)
    return {
        "allowed": len(blocks) == 0,
        "blocks": blocks,
        "warnings": warnings,
        "pdt": pdt,
        "now_et": cur_hhmm,
        "risk_budget_dollars": risk_budget_dollars,
        "max_sleeve_notional": max_sleeve_notional,
        "policy": pol,
    }


def positions_requiring_flat(
    open_positions: list[dict[str, Any]],
    *,
    now_et_hhmm: str | None = None,
    policy: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Flag all open ``sleeve == 'day'`` positions once ET clock reaches ``auto_flat_et`` (15:50)."""
    pol = {**DEFAULT_DAY_POLICY, **(policy or {})}
    cur_hhmm = _hhmm_now_et(now_et_hhmm)
    cutoff = str(pol["auto_flat_et"]) if now_et_hhmm else session_cutoff(pol)
    if cur_hhmm < cutoff:
        return []
    flagged: list[dict[str, Any]] = []
    for pos in open_positions or []:
        if is_day_sleeve(pos):
            flagged.append(
                {
                    "symbol": pos.get("symbol"),
                    "ledger_id": pos.get("id") or pos.get("ledger_id") or "",
                    "qty": pos.get("qty"),
                    "reason": f"day sleeve auto-flat cutoff reached ({cur_hhmm} >= {cutoff} ET)",
                }
            )
    return flagged
