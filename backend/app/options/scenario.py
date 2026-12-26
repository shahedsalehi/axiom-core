"""Options scenario P&L + payoff diagrams (feature #41).

For a single option or a multi-leg position, compute the P&L at expiry across
a range of underlying prices, plus today's P&L at intermediate price levels
(using the position's greeks: delta/gamma/theta/vega), so the user sees both
the expiry payoff and near-term behavior. Pure computation over the BS pricer.
"""

from __future__ import annotations

from typing import Any

from .bs import bs_greeks

LEG_KINDS = {"call", "put"}


def _position_value_at_expiry(spot_x: float, legs: list[dict]) -> float:
    """Total expiry value of a leg list (per share), sign-aware."""
    total = 0.0
    for leg in legs:
        kind = str(leg.get("option_type", "call")).lower()
        K = float(leg["strike"])
        qty = float(leg.get("qty", 1))
        side = 1.0 if leg.get("side", "long") == "long" else -1.0
        if kind == "call":
            total += side * qty * max(spot_x - K, 0.0)
        else:
            total += side * qty * max(K - spot_x, 0.0)
    return total


def scenario_pl(
    spot: float,
    legs: list[dict],
    days_to_expiry: int,
    rate: float = 0.05,
    iv_override: float | None = None,
    lo_pct: float = 0.6,
    hi_pct: float = 1.4,
    n_points: int = 41,
) -> dict[str, Any]:
    """Payoff + greeks for a multi-leg option position.

    `legs`: [{"option_type": "call"|"put", "strike": float, "side": "long"|"short",
              "qty": float (contracts, default 1), "iv": float (optional)}]
    Returns per-share and per-contract P&L grids + breakeven + greeks.

    PER CONTRACT = 100 shares; P&L below is per-share; contract P&L = 100x.
    """
    if days_to_expiry <= 0:
        raise ValueError("days_to_expiry must be > 0.")
    if not legs:
        raise ValueError("Provide at least one option leg.")
    T = days_to_expiry / 365.0

    # initial net cost from BS (sum of leg premiums * side * qty)
    cost = 0.0
    position_greeks = {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0, "rho": 0.0}
    for leg in legs:
        kind = str(leg.get("option_type", "call")).lower()
        if kind not in LEG_KINDS:
            raise ValueError(f"leg option_type must be call|put, got {kind}")
        K = float(leg["strike"])
        qty = float(leg.get("qty", 1))
        side = 1.0 if leg.get("side", "long") == "long" else -1.0
        iv = float(iv_override if iv_override is not None else leg.get("iv", 0.25))
        g = bs_greeks(spot, K, T, rate, iv, kind)
        cost += side * qty * g["price"]
        for k in position_greeks:
            position_greeks[k] += side * qty * g[k]

    # expiry payoff grid
    strikes = [float(lo_pct * spot), float(spot), float(hi_pct * spot)]
    step = (strikes[2] - strikes[0]) / max(n_points - 1, 1)
    grid = [strikes[0] + i * step for i in range(n_points)]

    expiry_pl = [round(_position_value_at_expiry(px, legs) - cost, 4) for px in grid]
    # today P&L at the same prices = change in option value vs initial cost
    today_pl = []
    for px in grid:
        val = 0.0
        for leg in legs:
            kind = str(leg.get("option_type", "call")).lower()
            K = float(leg["strike"])
            qty = float(leg.get("qty", 1))
            side = 1.0 if leg.get("side", "long") == "long" else -1.0
            iv = float(iv_override if iv_override is not None else leg.get("iv", 0.25))
            g = bs_greeks(px, K, T, rate, iv, kind)
            val += side * qty * g["price"]
        today_pl.append(round(val - cost, 4))

    # breakevens (expiry): underlying prices where expiry P&L crosses zero
    breakevens = []
    for i in range(1, len(grid)):
        a, b = expiry_pl[i - 1], expiry_pl[i]
        if a == 0:
            breakevens.append(round(grid[i - 1], 2))
        if a * b < 0:
            # linear interpolate
            x = grid[i - 1] + (grid[i] - grid[i - 1]) * (0 - a) / (b - a)
            breakevens.append(round(x, 2))

    max_profit = max(expiry_pl)
    max_loss = min(expiry_pl)

    return {
        "spot": spot,
        "days_to_expiry": days_to_expiry,
        "legs": legs,
        "net_cost_per_share": round(cost, 4),
        "net_cost_per_contract": round(cost * 100, 2),
        "breakevens": sorted(set(breakevens)),
        "max_profit_per_contract": round(max_profit * 100, 2),
        "max_loss_per_contract": round(max_loss * 100, 2),
        "risk_reward": round(abs(max_profit / max_loss), 3) if max_loss else None,
        "greeks": {k: round(v, 5) for k, v in position_greeks.items()},
        "grid": [round(px, 2) for px in grid],
        "payoff_at_expiry": expiry_pl,      # per share
        "pl_today": today_pl,               # per share at current time-to-expiry
        "payoff_at_expiry_per_contract": [round(v * 100, 2) for v in expiry_pl],
        "pl_today_per_contract": [round(v * 100, 2) for v in today_pl],
    }
