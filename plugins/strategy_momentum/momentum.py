"""MomentumStrategyPlugin: a real trend-following strategy shipped as an
axiom.ext marketplace plugin (task W4-L).

The strategy follows the exact ``app.engine.strategies.Strategy`` contract used
by every built-in (``generate_signals`` returning a Series of -1/0/+1 indexed
like the input frame, no look-ahead), and the plugin registers it into the
engine's strategy registry on ``setup()`` so backtests can pick it up like any
first-party strategy.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.engine.strategies import Strategy
from app.ext.sdk import Plugin, PluginContext


class MomentumStrategy(Strategy):
    """Long-only SMA momentum/trend filter.

    Enters long when ``Close > SMA(fast)`` and ``SMA(fast) > SMA(slow)``
    (price above a rising short average above a rising long average = confirmed
    uptrend). Stays long until the fast SMA crosses below the slow SMA
    (trend break), then goes flat. Never shorts.

    Signals use only information available at each bar close (rolling means end
    at the current bar), so there is no look-ahead. Warm-up bars where either
    SMA is still NaN are flat.
    """

    name = "strategy_momentum"
    label = "SMA Momentum Trend (plugin)"
    params_schema = [
        {"key": "fast", "type": "int", "default": 20, "min": 2, "label": "Fast SMA"},
        {"key": "slow", "type": "int", "default": 50, "min": 3, "label": "Slow SMA"},
    ]

    def _validate_params(self) -> None:
        fast = int(self.params.get("fast", 20))
        slow = int(self.params.get("slow", 50))
        if fast < 2 or slow < 3:
            raise ValueError("'fast' must be >= 2 and 'slow' must be >= 3")
        if fast >= slow:
            raise ValueError("'slow' must be greater than 'fast'")

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        from app.engine.indicators import sma

        if df is None or len(df) == 0 or "Close" not in df.columns:
            return pd.Series(dtype=float)

        fast = int(self.params.get("fast", 20))
        slow = int(self.params.get("slow", 50))
        min_bars = slow + 1  # need a full slow window plus one bar of slope
        if len(df) < min_bars:
            return pd.Series(0.0, index=df.index)

        close = df["Close"]
        f = sma(close, fast)
        s = sma(close, slow)
        c_arr = close.to_numpy(dtype=float)
        f_arr = f.to_numpy(dtype=float)
        s_arr = s.to_numpy(dtype=float)

        out = np.zeros(len(df), dtype=float)
        state = 0
        for i in range(len(df)):
            fi, si = f_arr[i], s_arr[i]
            # NaN warm-up bars (and any NaN closes) stay flat.
            if not (np.isfinite(fi) and np.isfinite(si) and np.isfinite(c_arr[i])):
                out[i] = 0.0
                continue
            if state == 1:
                if fi < si:  # exit on fast-below-slow cross-down
                    state = 0
            elif c_arr[i] > fi > si:
                state = 1
            out[i] = float(state)
        return pd.Series(out, index=df.index)


class MomentumStrategyPlugin(Plugin):
    slug = "strategy_momentum"
    version = "1.0.0"
    description = (
        "Trend-following SMA momentum: long when close > fast SMA > slow SMA, "
        "exit on fast-below-slow cross-down."
    )
    permissions = ["data.read"]

    def __init__(self) -> None:
        self.ctx: PluginContext | None = None
        self.off_brief = None

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx
        # Lazy import: keep module import side-effect free so the loader can
        # import us before the engine package is fully initialized.
        from app.engine.strategies import register_strategy

        register_strategy(MomentumStrategy)
        self.off_brief = ctx.subscribe("brief.completed", self._on_brief)
        ctx.log.info(
            "strategy_momentum ready: registered '%s' (fast=%s, slow=%s defaults)",
            MomentumStrategy.name,
            MomentumStrategy.params_schema[0]["default"],
            MomentumStrategy.params_schema[1]["default"],
        )

    def teardown(self) -> None:
        if self.off_brief is not None:
            try:
                self.off_brief()
            except Exception:  # noqa: BLE001 - teardown must never raise past cleanup
                if self.ctx:
                    self.ctx.log.exception("brief.completed unsubscribe failed")
            self.off_brief = None
        self._unregister()
        if self.ctx:
            self.ctx.log.info("strategy_momentum unloaded")
        self.ctx = None

    def _unregister(self) -> None:
        # No official unregister_strategy() exists yet; remove our entries the
        # same way tests do (STRATEGIES.pop + list removal) so reload/unload
        # leaves no ghost rows in /api/strategies listings.
        try:
            from app.engine import strategies as strat_mod

            strat_mod.STRATEGIES.pop(MomentumStrategy.name, None)
            if MomentumStrategy in strat_mod._STRATEGY_CLASSES:
                strat_mod._STRATEGY_CLASSES.remove(MomentumStrategy)
        except Exception:  # noqa: BLE001
            if self.ctx:
                self.ctx.log.exception("strategy unregistration failed")

    def _on_brief(self, payload: dict) -> None:
        if self.ctx:
            self.ctx.log.info("brief completed while momentum strategy live: %s", payload.get("brief_id"))
