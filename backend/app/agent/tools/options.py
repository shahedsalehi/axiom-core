"""Options tools: chains, pricing, analytics and scenarios (Trading OS #37).

Split out of what was a single 63 KB ``tools.py`` (feature #96 follow-up). The
registry, the JSON schemas and dispatch live in :mod:`app.agent.tools._registry`;
this module holds only handlers, which is why it is scannable. Bodies are
unchanged, and ``tests/test_tools_split.py`` pins the registry against a
recorded baseline so a dropped or reordered tool fails the build.
"""

from __future__ import annotations

from ._base import _clean, _first, _load


def t_option_iv_rank(params: dict) -> dict:
    """IV rank (#58): where current ATM IV sits vs the symbol's own history."""
    from ...options.chains import iv_rank

    return _clean(iv_rank(str(_first(params, "symbol", default="")).upper(), lookback_days=int(_first(params, "lookback", default=365))))


def t_option_term_structure(params: dict) -> dict:
    """Option term structure (#58): ATM IV across expiries from the last snapshot."""
    from ...options.chains import term_structure

    return _clean(term_structure(str(_first(params, "symbol", default="")).upper()))


def t_option_snapshot(params: dict) -> dict:
    """Persist a daily IV snapshot for a symbol (#58)."""
    from ...options.chains import snapshot_symbol

    return _clean(snapshot_symbol(str(_first(params, "symbol", default="")).upper()))


def t_option_expiries(params: dict) -> dict:
    """List option expiry dates for a symbol."""
    from ...options.chains import get_expiries

    symbol = str(_first(params, "symbol", default=""))
    if not symbol:
        return {"error": "Provide a symbol."}
    return {"symbol": symbol.upper(), "expiries": get_expiries(symbol)}


def t_option_analytics(params: dict) -> dict:
    """IV analytics snapshot for one expiry: put/call ratios, max pain, IV smile, ATM IV."""
    from ...options.chains import iv_analytics

    symbol = str(_first(params, "symbol", default=""))
    expiry = str(_first(params, "expiry", default=""))
    if not symbol or not expiry:
        return {"error": "Provide symbol and expiry (see option_expiries)."}
    try:
        return iv_analytics(symbol, expiry, spot=_first(params, "spot"), force=bool(params.get("force")))
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_option_price(params: dict) -> dict:
    """Price an option + greeks via Black-Scholes (feature #38)."""
    from ...options.bs import bs_greeks

    try:
        S = float(_first(params, "spot", default=0))
        K = float(_first(params, "strike", default=0))
        dte = float(_first(params, "days_to_expiry", default=0))
        r = float(_first(params, "rate", default=0.05))
        sigma = float(_first(params, "iv", default=0.25))
        kind = str(_first(params, "option_type", default="call")).lower()
        if not S or not K or dte <= 0:
            return {"error": "Provide spot, strike and positive days_to_expiry."}
        g = bs_greeks(S, K, dte / 365.0, r, sigma, kind)
        return {"spot": S, "strike": K, "option_type": kind, "days_to_expiry": dte, "iv": sigma,
                **{k: round(v, 6) for k, v in g.items()}}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_option_scenario(params: dict) -> dict:
    """Compute scenario P&L + payoff for a single option or multi-leg position."""
    from ...options.scenario import scenario_pl

    try:
        return scenario_pl(
            spot=float(_first(params, "spot", default=0)),
            legs=params.get("legs") or [],
            days_to_expiry=int(_first(params, "days_to_expiry", default=30)),
            rate=float(_first(params, "rate", default=0.05)),
            iv_override=params.get("iv"),
        )
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_options_backtest(params: dict) -> dict:
    """Backtest an options strategy (covered call, CSP, bull call spread, iron condor)
    on a synthetic historical options surface reconstructed from the underlying."""
    from ...options.strategies import backtest_options_strategy
    from ...options.synthetic import reconstruct_history

    try:
        symbol = str(_first(params, "symbol", default="")).upper()
        if not symbol:
            return {"error": "Provide a symbol."}
        df = _load(symbol, str(_first(params, "start", default="2010-01-01")), str(_first(params, "end", default="2026-12-31")))
        df = df.copy()
        df.attrs["symbol"] = symbol
        surface = reconstruct_history(df)
        result = backtest_options_strategy(
            surface,
            str(_first(params, "strategy", default="covered_call")),
            tenor_dte=int(_first(params, "tenor_dte", default=30)),
            target_delta=float(_first(params, "target_delta", default=0.30)),
            spread_width_pct=float(_first(params, "spread_width_pct", default=0.10)),
            capital=float(_first(params, "capital", default=100_000.0)),
            allocation_pct=float(_first(params, "allocation_pct", default=10.0)),
            start=_first(params, "start"),
            end=_first(params, "end"),
        )
        return {
            "metrics": result["metrics"],
            "n_trades": result["n_trades"],
            "iv_model": result["iv_model"],
            "first_trades": result["trades"][:5],
        }
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
