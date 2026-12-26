"""Options strategy backtester on synthetic chains (feature #40).

Simulates the common income/defined-risk trades on the synthetic surface from
feature #39. Strategies are entered on a rolling schedule and held to expiry,
where P&L settles from intrinsic value (assignment for covered call / CSP).
Trade P&L is dollar-based per contract (100 shares) with per-contract
commission.

Supported strategies:
  covered_call      own 100 shares, sell 1 OTM call
  cash_secured_put  sell 1 OTM put against cash collateral
  bull_call_spread  buy ATM call, sell OTM call (same expiry)
  iron_condor       sell OTM call+put, buy further-OTM call+put

Equity curve compounds allocated capital per trade; metrics mirror the desk
set (total return, CAGR, max drawdown, win rate, profit factor, avg R).
"""

from __future__ import annotations

from typing import Any

from .synthetic import quote

CONTRACT = 100  # shares per contract


def _pick_strike(surface, date, dte, kind, target_delta):
    """Strike for a leg with |delta| nearest target_delta on the surface bar."""

    # find the bar
    bar = next((b for b in surface["bars"] if b["date"] == date), None)
    if bar is None:
        return None, None
    chain = next((c for c in bar["chains"] if c["dte"] == dte), None)
    if chain is None:
        return None, None
    strikes = chain["strikes"]
    side = chain["calls" if kind == "call" else "puts"]
    best_i, best_d = 0, 1e9
    for i, s in enumerate(side):
        d = abs(abs(s.get("delta", 0.0)) - target_delta)
        if d < best_d:
            best_d, best_i = d, i
    return strikes[best_i], side[best_i]


def _intrinsic_at_expiry(spot_x, K, kind):
    if kind == "call":
        return max(spot_x - K, 0.0)
    return max(K - spot_x, 0.0)


def _make_quote(surface, date, dte, strike, kind):
    q = quote(surface, date, dte, strike, kind)
    if q is None:
        return None
    return q


def backtest_options_strategy(
    surface: dict[str, Any],
    strategy: str,
    tenor_dte: int = 30,
    target_delta: float = 0.30,
    spread_width_pct: float = 0.10,
    capital: float = 100_000.0,
    allocation_pct: float = 10.0,
    commission_per_contract: float = 0.65,
    start: str | None = None,
    end: str | None = None,
    r: float = 0.05,
) -> dict[str, Any]:
    """Run a rolling options strategy over the synthetic surface.

    Sequential (non-overlapping) trades: open on bar 0, settle at expiry, open
    the next immediately after. `target_delta` selects OTM strikes (call legs
    use call delta, put legs use |put delta|). For spreads the width of the
    second leg is ``spread_width_pct`` further OTM.
    """
    bars = surface["bars"]
    if not bars:
        raise ValueError("Empty synthetic surface.")

    lo = next((i for i, b in enumerate(bars) if start is None or b["date"] >= start), 0)
    hi = len(bars)
    if end is not None:
        for i, b in enumerate(bars):
            if b["date"] > end:
                hi = i
                break

    valid = {"covered_call", "cash_secured_put", "bull_call_spread", "iron_condor"}
    if strategy not in valid:
        raise ValueError(f"Unknown options strategy '{strategy}'.")

    allocation = capital * allocation_pct / 100.0
    equity = capital
    curve = [{"date": bars[lo]["date"], "equity": round(equity, 2)}]
    trades = []

    i = lo
    while i < hi:
        entry_date = bars[i]["date"]
        exp_idx = i + tenor_dte
        # Do not open a tenor that runs past the last bar: the old clamp settled a
        # 30-day option after 1 bar, booking an artificial total loss of premium.
        if exp_idx > hi - 1:
            break
        expiry_date = bars[exp_idx]["date"]
        spot_in = bars[i]["spot"]
        spot_x = bars[exp_idx]["spot"]
        n_contracts = max(1, int(allocation / (CONTRACT * spot_in))) if spot_in > 0 else 1
        leg_in = 0.0
        legs = []  # (kind, strike, side: 1 long, -1 short)

        try:
            if strategy == "covered_call":
                kc, qc = _pick_strike(surface, entry_date, tenor_dte, "call", target_delta)
                if kc is None:
                    i += 1
                    continue
                legs = [("call", kc, -1)]
                leg_in = qc["price"]
                stock_pnl = (kc - spot_in) if spot_x > kc else (spot_x - spot_in)
                trade_pl = CONTRACT * (stock_pnl + leg_in)
            elif strategy == "cash_secured_put":
                kp, qp = _pick_strike(surface, entry_date, tenor_dte, "put", target_delta)
                if kp is None:
                    i += 1
                    continue
                legs = [("put", kp, -1)]
                leg_in = qp["price"]
                if spot_x < kp:
                    trade_pl = CONTRACT * ((spot_x - kp) + leg_in)
                else:
                    trade_pl = CONTRACT * leg_in
            elif strategy == "bull_call_spread":
                ka, qa = _pick_strike(surface, entry_date, tenor_dte, "call", 0.50)
                kb, qb = _pick_strike(surface, entry_date, tenor_dte, "call", target_delta)
                if ka is None or kb is None:
                    i += 1
                    continue
                legs = [("call", ka, 1), ("call", kb, -1)]
                leg_in = qa["price"] - qb["price"]
                trade_pl = CONTRACT * (max(spot_x - ka, 0) - max(spot_x - kb, 0) + leg_in)
            elif strategy == "iron_condor":
                ksc, qsc = _pick_strike(surface, entry_date, tenor_dte, "call", target_delta)
                kpc, qpc = _pick_strike(surface, entry_date, tenor_dte, "put", target_delta)
                if ksc is None or kpc is None:
                    i += 1
                    continue
                # protect further OTM by spread_width_pct of spot
                step = max(1.0, round(spot_in * spread_width_pct))
                kb_call = ksc + step
                kb_put = kpc - step
                qb_c = _make_quote(surface, entry_date, tenor_dte, kb_call, "call")
                qb_p = _make_quote(surface, entry_date, tenor_dte, kb_put, "put")
                if qb_c is None or qb_p is None:
                    i += 1
                    continue
                legs = [("call", ksc, -1), ("call", kb_call, 1), ("put", kpc, -1), ("put", kb_put, 1)]
                leg_in = qsc["price"] + qpc["price"] - qb_c["price"] - qb_p["price"]
                trade_pl = CONTRACT * (
                    -max(spot_x - ksc, 0) + max(spot_x - kb_call, 0)
                    - max(kpc - spot_x, 0) + max(kb_put - spot_x, 0)
                    + leg_in
                )
            else:  # pragma: no cover - guarded above
                i += 1
                continue
        except Exception:  # noqa: BLE001 - skip unusable bar
            i += 1
            continue

        # settle: size the trade to the allocation, charge per-contract commission
        commission = commission_per_contract * n_contracts * len(legs)
        pl_dollars = trade_pl * n_contracts - commission
        equity += pl_dollars
        curve.append({"date": expiry_date, "equity": round(equity, 2)})
        trades.append(
            {
                "entry_date": entry_date,
                "expiry_date": expiry_date,
                "strategy": strategy,
                "spot_in": round(spot_in, 2),
                "spot_expiry": round(spot_x, 2),
                "contracts": n_contracts,
                "legs": [{"kind": k, "strike": float(s), "side": sd} for k, s, sd in legs],
                "premium_in": round(leg_in, 4),
                "pnl": round(pl_dollars, 2),
                "pnl_pct": round(pl_dollars / (allocation) * 100, 2) if allocation else None,
            }
        )
        i = exp_idx + 1  # sequential; next trade opens after this expires

    metrics = _metrics(trades, capital, equity)
    return {
        "symbol": surface.get("symbol", ""),
        "strategy": strategy,
        "tenor_dte": tenor_dte,
        "target_delta": target_delta,
        "n_trades": len(trades),
        "trades": trades,
        "equity_curve": curve,
        "metrics": metrics,
        "iv_model": surface.get("iv_model"),
    }


def _metrics(trades: list[dict], capital: float, final_equity: float) -> dict[str, Any]:
    if not trades:
        return {"total_return": None, "win_rate": None, "n_trades": 0}
    pls = [t["pnl"] for t in trades]
    wins = [p for p in pls if p > 0]
    losses = [p for p in pls if p < 0]
    total = sum(pls)
    total_return = total / capital
    win_rate = len(wins) / len(pls) if pls else None
    gross_win = sum(wins) or 0.0
    gross_loss = abs(sum(losses)) or 0.0
    profit_factor = gross_win / gross_loss if gross_loss else None
    avg_loss = gross_loss / len(losses) if losses else None
    avg_r = (gross_win / len(wins)) / avg_loss if (wins and avg_loss) else None
    return {
        "total_return": round(total_return, 4),
        "n_trades": len(trades),
        "win_rate": round(win_rate, 4) if win_rate is not None else None,
        "avg_win": round(gross_win / len(wins), 2) if wins else None,
        "avg_loss": round(avg_loss, 2) if avg_loss else None,
        "profit_factor": round(profit_factor, 3) if profit_factor is not None else None,
        "avg_r": round(avg_r, 3) if avg_r is not None else None,
        "best_trade": round(max(pls), 2),
        "worst_trade": round(min(pls), 2),
        "final_equity": round(final_equity, 2),
    }
