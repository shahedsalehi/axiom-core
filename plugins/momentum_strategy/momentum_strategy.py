"""Reference causal @strategy plugin (zero lookahead bias)."""

from __future__ import annotations

import pandas as pd

from app.engine.strategies import Strategy
from app.ext.sdk import Plugin, PluginContext, strategy


class MomentumStrategyPlugin(Plugin):
    slug = "momentum_strategy"
    version = "1.0.0"
    description = "Strictly causal MA-cross + trailing-return momentum strategy."
    permissions = ["strategy.register"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @strategy(
        name="ext_momentum_trend",
        label="Causal Momentum Trend",
        params_schema=[
            {"key": "fast", "type": "int", "default": 10, "min": 2, "label": "Fast MA"},
            {"key": "slow", "type": "int", "default": 30, "min": 3, "label": "Slow MA"},
            {"key": "lookback", "type": "int", "default": 20, "min": 2, "label": "Return Lookback"},
        ],
    )
    def build_strategy(self):
        class _CausalMomentum(Strategy):
            name = "ext_momentum_trend"
            label = "Causal Momentum Trend"
            params_schema = [
                {"key": "fast", "type": "int", "default": 10, "min": 2, "label": "Fast MA"},
                {"key": "slow", "type": "int", "default": 30, "min": 3, "label": "Slow MA"},
                {"key": "lookback", "type": "int", "default": 20, "min": 2, "label": "Return Lookback"},
            ]

            def generate_signals(self, df: pd.DataFrame) -> pd.Series:
                fast = int(self.params.get("fast", 10))
                slow = int(self.params.get("slow", 30))
                lookback = int(self.params.get("lookback", 20))
                close = df["Close"].astype(float)
                fast_ma = close.rolling(fast).mean()
                slow_ma = close.rolling(slow).mean()
                trend = ((fast_ma - slow_ma) / slow_ma.replace(0.0, float("nan"))).fillna(0.0)
                mom = close.pct_change(lookback).fillna(0.0)
                raw = 0.7 * trend.apply(lambda x: 1.0 if x > 0 else (-1.0 if x < 0 else 0.0)) + 0.3 * mom.clip(-1.0, 1.0)
                return raw.clip(-1.0, 1.0)

        return _CausalMomentum
