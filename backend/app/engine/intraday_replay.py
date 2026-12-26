"""Single-session, long-only replay over recorded equity bars."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import pandas as pd

from ..data.market_hours import EASTERN, OPEN, is_session_date, session_close_time
from ..execution.day_risk import DEFAULT_DAY_POLICY, session_cutoff
from .intraday_setups import scan_orb, scan_vwap_pullback, simulate_gap_through_stop

_COLUMNS = ("Open", "High", "Low", "Close", "Volume")
_SCANNERS = {"orb": scan_orb, "vwap": scan_vwap_pullback}


@dataclass
class Position:
    shares: int
    entry: float
    stop: float
    realized: float = 0.0
    exit_reason: str = ""


def _recorded_prefix(frame: pd.DataFrame | None, opens: list[datetime]) -> tuple[list[dict], datetime | None]:
    if frame is None or frame.empty or not set(_COLUMNS).issubset(frame.columns):
        return [], opens[0]
    index = pd.DatetimeIndex(frame.index)
    if index.tz is not None:
        index = index.tz_convert(EASTERN).tz_localize(None)
    rows = frame.loc[:, list(_COLUMNS)].copy()
    rows.index = index
    duplicate = index[index.duplicated(keep=False)]
    rows = rows.loc[~index.duplicated(keep=False)].reindex([ts.replace(tzinfo=None) for ts in opens])
    bars = []
    for ts, values in zip(opens, rows.itertuples(index=False, name=None), strict=True):
        if ts.replace(tzinfo=None) in duplicate:
            return bars, ts
        try:
            o, h, low, c, v = map(float, values)
        except (TypeError, ValueError, OverflowError):
            return bars, ts
        if (not all(math.isfinite(x) for x in (o, h, low, c, v))
                or not 0 < low <= min(o, c) <= max(o, c) <= h <= 1e9 or not 0 <= v <= 1e15):
            return bars, ts
        bars.append({"open": o, "high": h, "low": low, "close": c, "volume": v})
    return bars, None


def replay_session(
    frame: pd.DataFrame | None, *, session_date: date, interval: str, setup: str,
    equity: float, spread_bps: float, slippage_bps: float, latency_bars: int, participation_pct: float,
) -> dict:
    """Use only completed bars. Inputs and fills are synthetic account assumptions."""
    if not is_session_date(session_date):
        raise ValueError("Choose a scheduled NYSE trading session.")
    bar_delta = timedelta(minutes={"1m": 1, "5m": 5}[interval])
    start = datetime.combine(session_date, OPEN, EASTERN)
    close = datetime.combine(session_date, session_close_time(session_date), EASTERN)
    pol = DEFAULT_DAY_POLICY
    nominal_cutoff = datetime.combine(session_date, time.fromisoformat(session_cutoff(pol, start)), EASTERN)
    cutoff = start + ((nominal_cutoff - start) // bar_delta) * bar_delta
    expected = [start + i * bar_delta for i in range((close - start) // bar_delta)]
    bars, first_gap = _recorded_prefix(frame, expected)
    cost_bps = spread_bps / 2 + slippage_bps
    cost = cost_bps / 10000
    risk_budget = equity * pol["risk_per_trade_pct"]
    limit = -equity * pol["daily_loss_limit_pct"]
    notional = equity * pol["allocation_cap_pct"]
    events = []
    position = None
    pending = None
    realized = 0.0
    consecutive_losses = 0
    blocked = ""
    triggered = False
    for i, bar in enumerate(bars):
        stamp = expected[i]
        at = stamp.isoformat()
        capacity = int(bars[i - 1]["volume"] * participation_pct / 100) if i else 0
        if pending and (blocked or stamp >= cutoff):
            events.append({"time": at, "kind": "skip", "reason": blocked or "cutoff"})
            pending = None
        if pending and i == pending[0]:
            _, stop = pending
            pending = None
            price = round(bar["open"] * (1 + cost), 4)
            risk = price - stop * (1 - cost)
            if bar["open"] > stop and risk > 0 and price > 0:
                requested = math.floor(min(risk_budget / risk, notional / price))
                shares = min(capacity, requested)
                if shares:
                    position = Position(shares, price, stop)
                    capacity -= shares
                    events.append({"time": at, "kind": "entry", "price": price, "shares": shares,
                                   "requested_shares": requested, "remaining_shares": shares, "stop": stop})
                else:
                    events.append({"time": at, "kind": "skip", "reason": "size_or_liquidity"})
            else:
                events.append({"time": at, "kind": "skip", "reason": "opened_at_or_below_stop"})
        if position:
            exit_price = round(bar["open"] * (1 - cost), 4)
            if not position.exit_reason:
                if stamp >= cutoff:
                    position.exit_reason = "cutoff"
                else:
                    stop_fill = simulate_gap_through_stop(
                        bar["open"], bar["low"], position.stop, slippage_bps=cost_bps,
                    )
                    if stop_fill["stopped"]:
                        position.exit_reason = "gap_stop" if stop_fill["gapped_through"] else "stop"
                        exit_price = stop_fill["fill_price"]
            if position.exit_reason and capacity:
                requested = position.shares
                shares = min(requested, capacity)
                pnl = (exit_price - position.entry) * shares
                realized += pnl
                position.realized += pnl
                position.shares -= shares
                events.append({"time": at, "kind": "exit", "price": exit_price, "shares": shares,
                               "requested_shares": requested, "remaining_shares": position.shares,
                               "reason": position.exit_reason, "realized_pnl": round(pnl, 2)})
                if not position.shares:
                    consecutive_losses = consecutive_losses + 1 if position.realized < 0 else 0
                    position = None
        marked = realized + ((bar["close"] * (1 - cost) - position.entry) * position.shares if position else 0)
        if not blocked and (marked <= limit or consecutive_losses >= pol["max_consecutive_losers"]):
            blocked = "daily_loss" if marked <= limit else "consecutive_losses"
            events.append({"time": (stamp + bar_delta).isoformat(), "kind": "risk_lock", "reason": blocked})
            if position and not position.exit_reason:
                position.exit_reason = blocked
        signal = _SCANNERS[setup](bars[:i + 1])
        if signal["triggered"] and not triggered and not blocked and not position and not pending and stamp < cutoff:
            executable = i + 1 + latency_bars
            if start + executable * bar_delta < cutoff:
                pending = (executable, signal["stop"])
                events.append({"time": (stamp + bar_delta).isoformat(), "kind": "signal", "stop": signal["stop"]})
        triggered = signal["triggered"]

    remaining = position.shares if position else 0
    status = "incomplete" if first_gap else "open_at_close" if remaining else "complete"
    fingerprint = [[ts.isoformat(), bar] for ts, bar in zip(expected, bars)]
    return {
        "simulation": True, "status": status, "date": session_date.isoformat(), "interval": interval, "setup": setup,
        "cutoff": cutoff.isoformat(), "session_close": close.isoformat(),
        "bars_used": len(bars), "bars_expected": len(expected),
        "first_missing_bar": first_gap.isoformat() if first_gap else None,
        "bars_sha256": hashlib.sha256(json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "realized_pnl": round(realized, 2), "open_shares": remaining,
        "open_stop": position.stop if position else None,
        "entry_pending_at_gap": pending is not None, "risk_lock": blocked or None, "events": events,
        "assumptions": {"equity": equity, "spread_bps": spread_bps, "slippage_bps": slippage_bps,
                        "latency_bars": latency_bars, "participation_pct": participation_pct,
                        "participation_source": "previous_completed_bar"},
    }
