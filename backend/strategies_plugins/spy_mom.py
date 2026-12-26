"""Auto-generated strategy plugin for SPY (feature #47/#50)."""

from app.engine.strategies import Strategy


class SpyMom(Strategy):
    name = "spy_mom"
    label = "SPY momentum"
    params_schema = [
        {"key": "lookback", "type": "int", "default": 20, "min": 2, "label": "Lookback"},
        {"key": "fast", "type": "int", "default": 10, "min": 2, "label": "Fast MA"},
        {"key": "slow", "type": "int", "default": 30, "min": 3, "label": "Slow MA"},
    ]

    def generate_signals(self, df):
        """SPY trend/momentum: sign of fast/slow MA cross with a
        momentum tilt. Returns +1/-1/0 series on df.index."""
        fast = int(self.params.get("fast", 10))
        slow = int(self.params.get("slow", 30))
        lb = int(self.params.get("lookback", 20))
        fast_ma = df["Close"].rolling(fast).mean()
        slow_ma = df["Close"].rolling(slow).mean()
        cross = (fast_ma - slow_ma)
        mom = df["Close"].pct_change(lb)
        signal = cross / (slow_ma.replace(0, float("nan")))
        signal = signal.fillna(0.0) + 0.3 * mom.fillna(0.0)
        return signal.clip(-1, 1)
