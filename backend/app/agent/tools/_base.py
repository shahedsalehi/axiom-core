"""Shared imports, constants and helpers for the tool handlers.

Extracted from the pre-split ``tools.py``. Every handler module imports **exactly
the names it uses** from here, computed from the AST rather than hand-listed, so a
missing name is a lint error instead of a ``NameError`` when a tool is called.

``__all__`` is explicit for the same reason: it is the surface the generator
matches against, and it keeps any future ``from ._base import *`` honest.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any

import pandas as pd

from ...data.market_hours import EASTERN, is_market_open

try:
    from ... import analytics
    from ...data.fetcher import get_quotes
    from ...data.local_cache import LocalCache
    from ...data.series_priors import prior_warnings_for, priors_enabled
    from ...engine.engine import BacktestConfig, run_backtest
    from ...engine.portfolio import PortfolioConfig, run_portfolio
    from ...engine.screener import build_diversified_basket, compare as run_symbol_compare
    from ...engine.screener import screen as run_screen
except ImportError:  # pragma: no cover - tool tests may run standalone
    # Standalone-run fallback. Every name a handler reaches for is still bound, so
    # importing this module can never fail at import time — which is exactly why a
    # missing name here is dangerous: it surfaces only when a tool is CALLED.
    analytics = None
    get_quotes = None
    LocalCache = None
    BacktestConfig = None
    run_backtest = None
    PortfolioConfig = None
    run_portfolio = None
    build_diversified_basket = None
    run_symbol_compare = None
    run_screen = None

    def prior_warnings_for(symbol: str, df=None, quote=None, priors=None) -> list:  # type: ignore[misc]
        return []

    def priors_enabled() -> bool:  # type: ignore[misc]
        return False


Cache = LocalCache()


_cached_cache: LocalCache | None = None


def _cache() -> LocalCache:
    """The LocalCache the tools read from - resolved through the PACKAGE ROOT.

    Deliberate indirection. Before the split the storage was a module global on
    ``app.agent.tools``, and ``test_series_priors`` substitutes it with
    ``monkeypatch.setattr(tools, "_cached_cache", cache)`` to point the tools at a
    fixture cache. Copying the value into this module would make that patch a no-op:
    the tools would build their own cache and the test would fail with a confusing
    key error rather than a clear assertion. Reading through the package keeps
    ``tools._cached_cache`` the single knob it always was.
    """
    import sys

    root = sys.modules.get("app.agent.tools")
    if root is not None:
        cached = getattr(root, "_cached_cache", None)
        if cached is not None:
            return cached

    global _cached_cache
    if _cached_cache is None:
        _cached_cache = LocalCache()
    if root is not None:
        # Publish to the root so both spellings refer to one object from here on.
        root._cached_cache = _cached_cache
    return _cached_cache


def _num(v) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (math.inf, -math.inf):
        return None
    return f


def _clean(d: Any) -> Any:
    """Recursively make an object JSON-safe (nan/inf -> None)."""
    if isinstance(d, dict):
        return {k: _clean(v) for k, v in d.items()}
    if isinstance(d, (list, tuple)):
        return [_clean(v) for v in d]
    if isinstance(d, float):
        return _num(d)
    if isinstance(d, pd.Series):
        return _clean(d.to_dict())
    return d


def _load(symbol: str, start: str, end: str, auto_fetch: bool = True, refresh: bool = False) -> pd.DataFrame:
    now = datetime.now(EASTERN)
    df = _cache().load(symbol, start=start, end=end)
    live_window = str(end or "")[:10] >= now.date().isoformat()
    if auto_fetch and (refresh or live_window):
        # A live-window request (today's technicals, a backtest ending today) must not serve a
        # two-day-old cache. DataFetcher's own freshness policy decides whether a network call
        # is actually needed; this only asks it to check.
        try:
            from ...data.fetcher import DataFetcher

            DataFetcher(_cache()).fetch(symbol, start=start, end=end, force=False)
            df = _cache().load(symbol, start=start, end=end)
        except Exception:  # noqa: BLE001 — a fetch failure must fall back to the cache
            pass
    if (df is None or df.empty) and auto_fetch:
        from ...data.fetcher import DataFetcher

        DataFetcher(_cache()).fetch(symbol, start=start, end=end, force=False)
        df = _cache().load(symbol, start=start, end=end)
    if df is not None and not df.empty and live_window:
        # During the session Yahoo's daily history can include today's unfinished bar. A
        # backtest must not treat a partial session as a close (the technicals tool appends
        # today separately and labels it `partial_bar`).
        try:
            if is_market_open(now):
                df = df[df.index < pd.Timestamp(now.date())]
        except Exception:  # noqa: BLE001 — a clock failure must not discard real bars
            pass
    if df is None or df.empty:
        raise ValueError(f"No data available for '{symbol}'.")
    return df


def _load_dfs(symbols: list[str], start: str, end: str, auto_fetch: bool = True) -> dict[str, pd.DataFrame]:
    out = {}
    for sym in symbols:
        try:
            out[sym] = _load(sym, start, end, auto_fetch)
        except ValueError:
            continue
    return out


def _first(params: dict, *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in params:
            v = params[k]
            if v is not None and v != "":
                return v
    return default


def _as_list(v, default=None) -> list:
    if v in (None, ""):
        return default if default is not None else []
    if isinstance(v, str):
        return [s.strip() for s in v.replace(",", " ").split() if s.strip()]
    if isinstance(v, (list, tuple)):
        return list(v)
    return [v]


def _as_number_list(v, default=None) -> list[float]:
    if v in (None, ""):
        return default if default is not None else []
    if isinstance(v, (list, tuple)):
        out = [_num(x) for x in v]
    elif isinstance(v, str):
        out = [_num(x) for x in v.replace(",", " ").split() if x.strip()]
    else:
        out = [_num(v)]
    return [x for x in out if x is not None]


# --------------------------------------------------------------------------
# Tool handlers
# --------------------------------------------------------------------------


def _build_cfg(params: dict) -> BacktestConfig:
    symbol = str(_first(params, "symbol"))
    strategy = str(_first(params, "strategy", default="sma_cross"))
    start = str(_first(params, "start", default="2010-01-01"))
    end = str(_first(params, "end", default=datetime.now(EASTERN).date().isoformat()))
    return BacktestConfig(
        symbol=symbol,
        strategy=strategy,
        strategy_params=dict(_first(params, "strategy_params", default={}) or {}),
        start=start,
        end=end,
        initial_capital=float(_first(params, "initial_capital", default=100_000)),
        commission_pct=float(_first(params, "commission_pct", default=0.0)),
        slippage_bps=float(_first(params, "slippage_bps", default=0.0)),
        sizing_mode=str(_first(params, "sizing_mode", default="fixed_fraction")),
        sizing_params=dict(_first(params, "sizing_params", default={}) or {}),
        risk_params=dict(_first(params, "risk_params", default={}) or {}),
        benchmark=str(_first(params, "benchmark", default="SPY")),
        execution=str(_first(params, "execution", default="close")),
    )


def _alpaca(paper: bool = True):
    from ...data.alpaca import AlpacaClient
    from ...agent.config import AgentConfig

    # The settings file is the source of truth, not the environment. This helper used to build
    # `AlpacaClient(paper=paper)` with no keys, so every broker tool in chat/Telegram answered
    # "Alpaca credentials are not configured" even though the desk was trading the paper account.
    cfg = AgentConfig()
    return AlpacaClient(
        api_key=cfg.alpaca_key_for(bool(paper)),
        secret=cfg.alpaca_secret_for(bool(paper)),
        paper=bool(paper),
    )


def _policy_mode() -> str:
    """The account mode the desk is configured for (review #2 Q0-7).

    The agent's broker tools were hard-wired to paper, so after graduation they would have
    silently traded the wrong account.
    """
    try:
        from ...portfolio.policy import load as _load_policy

        from ...portfolio.context import resolve_mode

        return resolve_mode(_load_policy(""))
    except Exception:  # noqa: BLE001 — no policy means the safe default
        return "paper"


def _policy_client():
    """A broker client for the configured mode, with the live gate applied on writes."""
    mode = _policy_mode()
    return _alpaca(mode != "live"), mode


def _live_block(mode: str) -> str:
    """Refusal text for a live write without enable+arm, else ""."""
    if str(mode) != "live":
        return ""
    try:
        from ...agent.config import AgentConfig
        from ...execution import state as exec_state

        if not AgentConfig().alpaca_live_enabled():
            return "live trading is disabled (alpaca_live_enabled)"
        armed, why = exec_state.armed("")
        if not armed:
            return f"live trading is not armed: {why}"
    except Exception:  # noqa: BLE001 — fail closed
        return "could not confirm that live trading is armed"
    return ""


__all__ = ["Any", "BacktestConfig", "Cache", "LocalCache", "PortfolioConfig", "_alpaca", "_as_list", "_as_number_list", "_build_cfg", "_cache", "_cached_cache", "_clean", "_first", "_load", "_load_dfs", "_num", "analytics", "build_diversified_basket", "date", "get_quotes", "math", "pd", "prior_warnings_for", "priors_enabled", "run_backtest", "run_portfolio", "run_screen", "run_symbol_compare"]
