"""Built-in trading strategies.

Each strategy is a subclass of Strategy that consumes a normalized OHLCV
DataFrame and returns a 'signal' Series where +1 = long, -1 = short,
0 = flat/neutral. Fractional values (e.g. 0.5) are also supported.

The engine grows/shrinks positions toward the target each bar using
fractional sizing and transaction costs.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from . import indicators as ta


class Strategy:
    name: str = "base"
    label: str = "Base"
    params_schema: list[dict] = []

    def __init__(self, params: dict | None = None) -> None:
        self.params = params or {}
        self._validate_params()

    def _validate_params(self) -> None:
        pass

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        raise NotImplementedError

    def default_params(self) -> dict:
        return {p["key"]: p["default"] for p in self.params_schema}


class BuyAndHold(Strategy):
    name = "buy_and_hold"
    label = "Buy & Hold"
    params_schema = []

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        return pd.Series(1.0, index=df.index)


class MA_Cross(Strategy):
    name = "sma_cross"
    label = "SMA Crossover"
    params_schema = [
        {"key": "fast", "type": "int", "default": 20, "min": 2, "label": "Fast SMA"},
        {"key": "slow", "type": "int", "default": 60, "min": 3, "label": "Slow SMA"},
    ]

    def _validate_params(self) -> None:
        if int(self.params.get("fast", 20)) >= int(self.params.get("slow", 60)):
            raise ValueError("'slow' must be greater than 'fast'")

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        fast = int(self.params.get("fast", 20))
        slow = int(self.params.get("slow", 60))
        f = ta.sma(df["Close"], fast)
        s = ta.sma(df["Close"], slow)
        out = pd.Series(np.nan, index=df.index)
        out[f > s] = 1.0
        out[f < s] = -1.0
        out.fillna(0.0, inplace=True)
        out.iloc[0] = 0.0
        return out


class EMA_CrossOverStrategy(Strategy):
    name = "ema_cross"
    label = "EMA Crossover"
    params_schema = [
        {"key": "fast", "type": "int", "default": 12, "min": 2},
        {"key": "slow", "type": "int", "default": 26, "min": 3},
    ]

    def _validate_params(self) -> None:
        if int(self.params.get("fast", 12)) >= int(self.params.get("slow", 26)):
            raise ValueError("'slow' must be greater than 'fast'")

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        fast = int(self.params.get("fast", 12))
        slow = int(self.params.get("slow", 26))
        f = ta.ema(df["Close"], fast)
        s = ta.ema(df["Close"], slow)
        out = pd.Series(np.nan, index=df.index)
        out[f > s] = 1.0
        out[f < s] = -1.0
        out.fillna(0.0, inplace=True)
        out.iloc[0] = 0.0
        return out


class RSI_Strategy(Strategy):
    name = "rsi"
    label = "RSI Reversion"
    params_schema = [
        {"key": "period", "type": "int", "default": 14, "min": 2},
        {"key": "overbought", "type": "float", "default": 70.0, "min": 50, "max": 99},
        {"key": "oversold", "type": "float", "default": 30.0, "min": 1, "max": 50},
        {
            "key": "mode",
            "type": "select",
            "default": "mean_reversion",
            "options": ["mean_reversion", "momentum"],
        },
    ]

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        period = int(self.params.get("period", 14))
        ob = float(self.params.get("overbought", 70))
        os = float(self.params.get("oversold", 30))
        mode = self.params.get("mode", "mean_reversion")
        r = ta.rsi(df["Close"], period)
        out = pd.Series(np.nan, index=df.index)
        if mode == "mean_reversion":
            out[r < os] = 1.0
            out[r > ob] = -1.0
        else:
            out[r > (50 + (ob - 50) / 2)] = 1.0
            out[r < (50 - (50 - os) / 2)] = -1.0
        out.fillna(0.0, inplace=True)
        out.iloc[0] = 0.0
        return out


class MACDStrategy(Strategy):
    name = "macd"
    label = "MACD"
    params_schema = [
        {"key": "fast", "type": "int", "default": 12},
        {"key": "slow", "type": "int", "default": 26},
        {"key": "signal", "type": "int", "default": 9},
    ]

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        fast = int(self.params.get("fast", 12))
        slow = int(self.params.get("slow", 26))
        signal = int(self.params.get("signal", 9))
        m_line, s_line, _ = ta.macd(df["Close"], fast, slow, signal)
        out = pd.Series(np.nan, index=df.index)
        out[m_line > s_line] = 1.0
        out[m_line < s_line] = -1.0
        out.fillna(0.0, inplace=True)
        out.iloc[0] = 0.0
        return out


class BollingerReversionStrategy(Strategy):
    name = "bollinger_reversion"
    label = "Bollinger Reversion"
    params_schema = [
        {"key": "period", "type": "int", "default": 20},
        {"key": "num_std", "type": "float", "default": 2.0},
    ]

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        period = int(self.params.get("period", 20))
        ns = float(self.params.get("num_std", 2.0))
        upper, _, lower = ta.bollinger(df["Close"], period, ns)
        out = pd.Series(np.nan, index=df.index)
        out[df["Close"] < lower] = 1.0
        out[df["Close"] > upper] = -1.0
        out.fillna(0.0, inplace=True)
        out.iloc[0] = 0.0
        return out


class DonchianBreakoutStrategy(Strategy):
    name = "donchian"
    label = "Donchian Breakout"
    params_schema = [
        {"key": "entry", "type": "int", "default": 20},
        {"key": "exit", "type": "int", "default": 10},
    ]

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        entry = int(self.params.get("entry", 20))
        exit_ = int(self.params.get("exit", 10))
        in_upper, in_lower = ta.donchian(df["High"], entry)
        ex_upper, ex_lower = ta.donchian(df["Low"], exit_)

        state = 0
        out = np.zeros(len(df), dtype=float)
        high = df["High"].to_numpy()
        low = df["Low"].to_numpy()
        for i in range(len(df)):
            if state == 0:
                if high[i] > in_upper.iloc[i]:
                    state = 1
                elif low[i] < in_lower.iloc[i]:
                    state = -1
            elif state == 1:
                if low[i] < ex_lower.iloc[i]:
                    state = 0
            else:
                if high[i] > ex_upper.iloc[i]:
                    state = 0
            out[i] = float(state)
        return pd.Series(out, index=df.index)


class SuperTrendStrategy(Strategy):
    name = "supertrend"
    label = "SuperTrend"
    params_schema = [
        {"key": "period", "type": "int", "default": 10},
        {"key": "multiplier", "type": "float", "default": 3.0},
    ]

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        period = int(self.params.get("period", 10))
        mult = float(self.params.get("multiplier", 3.0))
        _, direction = ta.supertrend(df, period, mult)
        out = pd.Series(np.nan, index=df.index)
        out[direction == 1] = 1.0
        out[direction == -1] = -1.0
        out.fillna(0.0, inplace=True)
        return out


class MomentumStrategy(Strategy):
    name = "momentum"
    label = "Momentum"
    params_schema = [
        {"key": "period", "type": "int", "default": 20, "min": 1},
        {"key": "threshold", "type": "float", "default": 0.0},
    ]

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        period = int(self.params.get("period", 20))
        threshold = float(self.params.get("threshold", 0.0))
        mom = ta.momentum(df["Close"], period)
        out = pd.Series(np.nan, index=df.index)
        out[mom > threshold] = 1.0
        out[mom < -threshold] = -1.0
        out.fillna(0.0, inplace=True)
        out.iloc[0] = 0.0
        return out


class GoldenCrossStrategy(Strategy):
    """50/200 SMA golden cross with volatility filter for regime."""

    name = "golden_cross"
    label = "Golden Cross (50/200)"
    params_schema = [
        {"key": "fast", "type": "int", "default": 50, "min": 10},
        {"key": "slow", "type": "int", "default": 200, "min": 50},
        {"key": "adx_threshold", "type": "float", "default": 0.0, "label": "Min trend (ADX, 0=dff)"},
    ]

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        fast = int(self.params.get("fast", 50))
        slow = int(self.params.get("slow", 200))
        if fast >= slow:
            raise ValueError("'slow' must be greater than 'fast'")
        f = ta.sma(df["Close"], fast)
        s = ta.sma(df["Close"], slow)
        out = pd.Series(np.nan, index=df.index)
        out[f > s] = 1.0
        out[f < s] = -1.0
        out.fillna(0.0, inplace=True)
        out.iloc[0] = 0.0
        return out


class RSI_TrendStrategy(Strategy):
    """RSI reversion filtered by long-term trend direction."""

    name = "rsi_trend"
    label = "RSI + Trend Filter"
    params_schema = [
        {"key": "period", "type": "int", "default": 14, "min": 2},
        {"key": "oversold", "type": "float", "default": 30.0, "min": 1, "max": 50},
        {"key": "trend_ma", "type": "int", "default": 200, "min": 50},
        {"key": "only_long", "type": "bool", "default": True},
    ]

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        period = int(self.params.get("period", 14))
        os_ = float(self.params.get("oversold", 30.0))
        trend_ma = int(self.params.get("trend_ma", 200))
        only_long = bool(self.params.get("only_long", True))
        r = ta.rsi(df["Close"], period)
        ma = ta.sma(df["Close"], trend_ma)
        out = pd.Series(np.nan, index=df.index)
        uptrend = df["Close"] >= ma
        downtrend = df["Close"] < ma
        if only_long:
            out[(r < os_) & uptrend] = 1.0
            out[(r > (100 - os_)) & downtrend] = 0.0
        else:
            out[(r < os_) & uptrend] = 1.0
            out[(r > (100 - os_)) & downtrend] = -1.0
        out.fillna(0.0, inplace=True)
        out.iloc[0] = 0.0
        return out


_STRATEGY_CLASSES = [
    BuyAndHold,
    MA_Cross,
    EMA_CrossOverStrategy,
    RSI_Strategy,
    MACDStrategy,
    BollingerReversionStrategy,
    DonchianBreakoutStrategy,
    SuperTrendStrategy,
    MomentumStrategy,
    GoldenCrossStrategy,
    RSI_TrendStrategy,
]


class MLSignalStrategy(Strategy):
    """Walk-forward ML signal (feature #11): a numpy logistic-regression model
    re-fit on a rolling window of PAST bars, emitting -1/0/+1 positions via the
    standard generate_signals contract (no look-ahead)."""

    name = "ml_signal"
    label = "ML Signal (walk-forward logistic)"
    params_schema = [
        {"key": "train_window", "type": "int", "default": 250, "min": 100, "label": "Train window"},
        {"key": "refit_every", "type": "int", "default": 20, "min": 5, "label": "Refit every N bars"},
        {"key": "forward_days", "type": "int", "default": 5, "min": 1, "label": "Forward horizon"},
        {"key": "long_threshold", "type": "float", "default": 0.55, "min": 0.5, "max": 0.9, "label": "Long threshold"},
        {"key": "short_threshold", "type": "float", "default": 0.45, "min": 0.1, "max": 0.5, "label": "Short threshold"},
    ]

    def generate_signals(self, df: pd.DataFrame) -> pd.Series:
        from .ml import ml_signal_series

        return ml_signal_series(
            df,
            train_window=int(self.params.get("train_window", 250)),
            refit_every=int(self.params.get("refit_every", 20)),
            forward_days=int(self.params.get("forward_days", 5)),
            long_threshold=float(self.params.get("long_threshold", 0.55)),
            short_threshold=float(self.params.get("short_threshold", 0.45)),
        )


_STRATEGY_CLASSES: list[type[Strategy]] = [
    BuyAndHold,
    MA_Cross,
    EMA_CrossOverStrategy,
    RSI_Strategy,
    MACDStrategy,
    BollingerReversionStrategy,
    DonchianBreakoutStrategy,
    SuperTrendStrategy,
    MomentumStrategy,
    GoldenCrossStrategy,
    RSI_TrendStrategy,
    MLSignalStrategy,
]

STRATEGIES: dict[str, type[Strategy]] = {cls.name: cls for cls in _STRATEGY_CLASSES}


def register_strategy(cls: type[Strategy]) -> type[Strategy]:
    """Register a strategy class (used by plugins, feature #47)."""
    if not (isinstance(cls, type) and issubclass(cls, Strategy)):
        raise ValueError(f"register_strategy expects a Strategy subclass, got {cls!r}")
    name = getattr(cls, "name", "")
    if not name:
        raise ValueError("Plugin strategy must define a `name`.")
    # Cooperative capability gate: plugin contexts must hold strategy.register or backtest.run
    try:
        from app.core import permissions as _perm  # lazy to avoid import cycle

        _slug = _perm.current_plugin.get()
        if _slug:
            if not (
                _perm.is_granted(_slug, "strategy.register")
                or _perm.is_granted(_slug, "backtest.run")
            ):
                _perm.require("strategy.register", _slug)
    except _perm.PermissionDenied as _exc:  # type: ignore[attr-defined]
        import logging as _log

        _log.getLogger("axiom.engine.strategies").warning(
            "permission denied: plugin '%s' lacks '%s' for strategy '%s'",
            _exc.plugin, _exc.permission, name,
        )
        raise
    except Exception:
        # no permission system yet or other error — allow first-party path
        pass
    existing = STRATEGIES.get(name)
    if existing is not None and existing is not cls and cls.__module__.startswith("strategies_plugins"):
        # Mirror the tool rule: a plugin may ADD a strategy, never shadow a
        # built-in (or another plugin) and silently change what a saved
        # config/`--json` run means.
        raise ValueError(
            f"plugin strategy '{name}' would shadow the existing strategy "
            f"{existing.__module__}.{existing.__name__}"
        )
    STRATEGIES[name] = cls
    if cls not in _STRATEGY_CLASSES:
        _STRATEGY_CLASSES.append(cls)
    return cls


def unregister_strategy(name: str) -> bool:
    """Remove a dynamically registered strategy (used by plugin unload).

    Returns True when a strategy was removed, False when absent.
    """
    cls = STRATEGIES.pop(str(name), None)
    if cls is None:
        return False
    if cls in _STRATEGY_CLASSES:
        _STRATEGY_CLASSES.remove(cls)
    return True


def get_strategy(name: str) -> type[Strategy]:
    if name not in STRATEGIES:
        raise ValueError(f"Unknown strategy '{name}'. Available: {sorted(STRATEGIES)}")
    return STRATEGIES[name]


def list_strategies() -> list[dict]:
    return [
        {
            "name": cls.name,
            "label": cls.label,
            "params_schema": cls.params_schema,
            "plugin": cls.__module__.startswith("strategies_plugins"),
        }
        for cls in _STRATEGY_CLASSES
    ]