"""Position monitor: the deterministic half of "should I close this?".

The research agent gives a *judgement* on a position; this module gives the facts that
judgement is made from, and the alarms that must not depend on a model at all. Every rule is
pure (rows + quotes in, flags out) so it can be tested and so it can run on a 15:45 timer
without an LLM.

Severity is deliberate: ``critical`` means capital is at risk right now (no stop, stop
breached), ``warn`` means act soon (time stop, earnings, decay), ``info`` means a proposal
(trail to breakeven).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .policy import normalize

log = logging.getLogger("axiom.portfolio.monitor")


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _flag(rule: str, row: dict, severity: str, message: str, **suggest: Any) -> dict:
    return {
        "rule": rule,
        "symbol": row.get("symbol"),
        "ledger_id": row.get("id"),
        "bucket": row.get("bucket"),
        "severity": severity,
        "message": message,
        "suggest": suggest,
    }


def _r_multiple(row: dict, price: float | None) -> float | None:
    entry = _f(row.get("avg_entry")) or _f(row.get("entry_plan"))
    stop = _f(row.get("stop_plan"))
    if not entry or not stop or stop == entry or price is None:
        return None
    return (price - entry) / abs(entry - stop)


def evaluate(
    rows: list[dict],
    *,
    quotes: dict[str, float] | None = None,
    policy: dict | None = None,
    stop_symbols: set[str] | None = None,
    earnings_in_days: dict[str, int] | None = None,
    option_dte: dict[str, int] | None = None,
    now: float | None = None,
    daily_loss_pct: float | None = None,
) -> dict:
    """Evaluate every open row and return the flags, worst first.

    ``stop_symbols`` is the set of symbols with a live broker-side stop; a tradable equity row
    with a planned stop and no entry there is the single most important alarm in the app.
    """
    pol = normalize(policy)
    quotes = {str(k).upper(): float(v) for k, v in (quotes or {}).items() if _f(v) is not None}
    # None means "we could not read the broker's open orders" — do not accuse every position
    # of being unprotected in that case. An empty set means "checked; there are no stops".
    stop_known = stop_symbols is not None
    stop_symbols = {str(s).upper() for s in (stop_symbols or set())}
    earnings_in_days = {str(k).upper(): v for k, v in (earnings_in_days or {}).items()}
    option_dte = {str(k).upper(): v for k, v in (option_dte or {}).items()}
    now = now or time.time()

    flags: list[dict] = []
    halt_cfg = pol.get("risk") or {}
    drawdown_halt = float(halt_cfg.get("drawdown_halt_pct", 8.0))
    daily_halt = float(halt_cfg.get("daily_loss_halt_pct", 2.0))
    if daily_loss_pct is not None and daily_loss_pct <= -abs(daily_halt):
        flags.append(
            {
                "rule": "halt",
                "symbol": None,
                "ledger_id": None,
                "bucket": None,
                "severity": "critical",
                "message": f"the account is down {abs(daily_loss_pct):.2f}% today (halt threshold {daily_halt:g}%)",
                "suggest": {"action": "halt"},
            }
        )

    for row in rows or []:
        if str(row.get("status") or "open") not in ("open", "pending"):
            continue
        symbol = str(row.get("symbol") or "").upper()
        if not symbol:
            continue
        tradable = bool(row.get("tradable", True))
        price = quotes.get(symbol)
        entry = _f(row.get("avg_entry")) or _f(row.get("entry_plan"))
        stop = _f(row.get("stop_plan"))
        target = _f(row.get("target_plan"))
        is_option = bool(str(row.get("instrument") or "").lower().startswith("option")) or bool(row.get("occ"))

        # 1. a tradable equity position with a planned stop but no live stop leg
        if tradable and stop is not None and not is_option and stop_known and symbol not in stop_symbols:
            flags.append(
                _flag(
                    "no_broker_stop",
                    row,
                    "critical",
                    f"{symbol} has a planned stop at {stop:.2f} but no live stop order at the broker",
                    action="replace_stop",
                    stop=stop,
                )
            )

        # 2. breaches
        if price is not None and stop is not None and price <= stop:
            flags.append(
                _flag("stop_hit", row, "critical", f"{symbol} is at {price:.2f}, at/below its stop {stop:.2f}", action="close")
            )
        if price is not None and target is not None and price >= target:
            flags.append(
                _flag("target_hit", row, "warn", f"{symbol} is at {price:.2f}, at/above its target {target:.2f}", action="close")
            )

        # 3. time stop
        horizon = row.get("horizon_days")
        opened = _f(row.get("opened_at"))
        if horizon and opened and price is not None:
            held_days = (now - opened) / 86400.0
            r = _r_multiple(row, price)
            if held_days > float(horizon) and (r is None or r < 0.5):
                flags.append(
                    _flag(
                        "time_stop",
                        row,
                        "warn",
                        f"{symbol} has been held {held_days:.0f} days of a {int(float(horizon))}-day horizon "
                        f"and is only {(r or 0):+.2f}R",
                        action="review",
                    )
                )

        # 4. an event inside the window
        days = earnings_in_days.get(symbol)
        if days is not None and 0 <= int(days) <= 3 and not row.get("earnings_idea"):
            flags.append(
                _flag(
                    "earnings_ahead",
                    row,
                    "warn",
                    f"{symbol} reports in {int(days)} day(s) — decide before the event, not after",
                    action="review",
                )
            )

        # 5. trailing proposals
        r_mult = _r_multiple(row, price)
        if r_mult is not None:
            if r_mult >= 2.0:
                flags.append(
                    _flag(
                        "trail_atr",
                        row,
                        "info",
                        f"{symbol} is {r_mult:+.1f}R; consider trailing the stop",
                        action="trail",
                    )
                )
            elif r_mult >= 1.0 and entry:
                flags.append(
                    _flag(
                        "trail_to_breakeven",
                        row,
                        "info",
                        f"{symbol} is {r_mult:+.1f}R; consider moving the stop to breakeven ({entry:.2f})",
                        action="breakeven",
                        stop=entry,
                    )
                )

        # 6. options: premium decay is the stop
        if is_option:
            premium = _f(row.get("premium")) or _f(row.get("entry_plan"))
            dte = option_dte.get(symbol) or _f(row.get("dte"))
            if premium and price is not None and price <= premium * 0.5:
                flags.append(
                    _flag(
                        "long_option_decay",
                        row,
                        "warn",
                        f"{symbol} has lost more than half its premium ({price:.2f} vs {premium:.2f})",
                        action="close",
                    )
                )
            if dte is not None and float(dte) < 10:
                flags.append(
                    _flag(
                        "long_option_decay",
                        row,
                        "warn",
                        f"{symbol} has {int(float(dte))} days to expiry — time decay accelerates from here",
                        action="close",
                    )
                )

        # 7. a rule-checkable invalidation
        inval = str(row.get("invalidation") or "").lower()
        level = _f(row.get("invalidation_level"))
        if level is not None and price is not None and price <= level:
            flags.append(
                _flag(
                    "invalidation",
                    row,
                    "critical",
                    f"{symbol} closed below its invalidation level {level:.2f}",
                    action="close",
                )
            )
        elif inval and "close below" in inval and price is None:
            flags.append(
                _flag(
                    "invalidation_unchecked",
                    row,
                    "info",
                    f"{symbol} has an invalidation rule that could not be checked (no quote)",
                )
            )

    order = {"critical": 0, "warn": 1, "info": 2}
    flags.sort(key=lambda f: order.get(f["severity"], 3))
    counts = {key: sum(1 for f in flags if f["severity"] == key) for key in order}
    return {
        "flags": flags,
        "counts": counts,
        "critical": counts["critical"],
        "needs_attention": counts["critical"] + counts["warn"],
        "drawdown_halt_pct": drawdown_halt,
        "note": "" if flags else "no position needs attention",
    }


def unprotected_symbols(rows: list[dict], stop_symbols: set[str] | None) -> list[str]:
    """Tradable equity rows with a planned stop and no live stop leg (the 15:45 check).

    ``stop_symbols=None`` means the broker could not be read. Return no accusations: an unknown
    book is not evidence that every position is naked, and a false critical alert trains the
    owner to ignore the one that matters.
    """
    if stop_symbols is None:
        return []
    return [
        str(r.get("symbol") or "").upper()
        for r in rows or []
        if str(r.get("status") or "open") in ("open", "pending")
        and r.get("tradable", True)
        and _f(r.get("stop_plan")) is not None
        and not str(r.get("instrument") or "").lower().startswith("option")
        and str(r.get("symbol") or "").upper() not in {str(s).upper() for s in stop_symbols}
    ]
