"""Risk management, position sizing and trade-level stop handling.

The engine converts a strategy signal (target as fraction of equity, in
[-1,+1]) into an actual dollar notional, subject to sizing mode and
portfolio risk limits (kill-switch).
"""

from __future__ import annotations


class PositionSizer:
    """Maps a strategy signal to target dollar exposure (notional)."""

    MODES = ["fixed_capital", "fixed_fraction", "volatility_target"]

    def __init__(self, params: dict | None = None) -> None:
        p = params or {}
        self.mode = p.get("mode", "fixed_fraction")
        self.base_capital = float(p.get("base_capital", 100_000))
        self.fraction = float(p.get("fraction", 0.95))
        self.shares = float(p.get("shares", 100.0))
        self.atr_period = int(p.get("atr_period", 20))
        self.risk_per_trade = float(p.get("risk_pct_of_equity", 2.0)) / 100.0
        self.max_leverage = float(p.get("max_leverage", 2.0))

    def target_exposure(
        self,
        signal: float,
        equity: float,
        close: float,
        atr_val: float | None,
    ) -> float:
        """Dollar notional to hold now (signed). 0 = flat."""
        if equity <= 0 or close is None or close <= 0:
            return 0.0
        magnitude = abs(float(signal))
        sign = 1.0 if signal >= 0 else -1.0

        if self.mode == "fixed_capital":
            raw = self.shares * close * magnitude
        elif self.mode == "volatility_target":
            if not atr_val or atr_val <= 0:
                return 0.0
            risk_dollars = self.risk_per_trade * equity
            shares_target = risk_dollars / atr_val
            raw = shares_target * close * magnitude
        else:  # fixed_fraction
            raw = equity * self.fraction * magnitude

        raw = min(raw, equity * max(self.max_leverage, 0.0))
        return raw * sign


class TradeClock:
    """Tracks equity peak to power a max-drawdown kill-switch."""

    def __init__(self, max_drawdown_pct: float = 0.0) -> None:
        self.max_dd = float(max_drawdown_pct)  # 0 = disabled
        self.peak = 0.0
        self.halted = False

    def on_equity(self, equity: float) -> bool:
        if equity > self.peak:
            self.peak = equity
        if self.max_dd > 0 and self.peak > 0:
            dd = (self.peak - equity) / self.peak
            if dd >= self.max_dd / 100.0:
                self.halted = True
        return self.halted


class TradeManager:
    """Applies per-position stop-loss / take-profit / trailing-stop rules.

    Feature #66 adds three professional-grade exits on top of the fixed
    percentage stops:

    - ``atr_stop_mult``: stop at ``entry +/- mult * ATR(entry)`` (volatility-
      aware stop; adapts to the market's own noise scale).
    - ``time_exit_days``: force-close the trade after N calendar days in it.
    - ``breakeven_r``: after a favourable move of ``R`` (R = the initial stop
      distance), ratchet the stop up to breakeven so a winning trade can't
      round-trip back into a loss.

    All are read from ``risk_params`` by the engine and passed in here.
    """

    def __init__(
        self,
        enabled: bool = False,
        stop_loss_pct: float = 0.0,
        take_profit_pct: float = 0.0,
        trailing_stop_pct: float = 0.0,
        atr_stop_mult: float = 0.0,
        time_exit_days: int = 0,
        breakeven_r: float = 0.0,
    ) -> None:
        self.enabled = enabled
        self.stop_loss_pct = float(stop_loss_pct)
        self.take_profit_pct = float(take_profit_pct)
        self.trailing_stop_pct = float(trailing_stop_pct)
        self.atr_stop_mult = float(atr_stop_mult)
        self.time_exit_days = int(time_exit_days)
        self.breakeven_r = float(breakeven_r)
        self._position_high = 0.0
        self._entry_atr: float | None = None
        self._stop_distance: float | None = None
        self._breakeven_armed = False
        self.reason = "signal"

    def reset(self) -> None:
        self._position_high = 0.0
        self._entry_atr = None
        self._stop_distance = None
        self._breakeven_armed = False
        self.reason = "signal"

    def evaluate(
        self,
        signal: float,
        entry_price: float | None,
        current_price: float,
        current_position: float,
        atr: float | None = None,
        days_held: int = 0,
    ) -> tuple[float, bool]:
        """Return (sorted_signal, force_exit)."""
        if not self.enabled or not entry_price or not current_price:
            return float(signal), False

        direction = _sign(signal)
        if direction == 0:
            return float(signal), False

        # A one-bar long->short flip carries the previous leg's trailing high.
        # Without this reset every short leg inherited the long's peak and was
        # stopped out on its first bar.
        position_sign = _sign(current_position)
        if position_sign != 0 and position_sign != direction:
            self.reset()
            return float(signal), False

        # (re)capture position context when a position is first held
        if current_position not in (None, 0):
            if self._entry_atr is None and atr is not None:
                self._entry_atr = float(atr)
            if self._stop_distance is None:
                if self.atr_stop_mult > 0 and (self._entry_atr or 0) > 0:
                    self._stop_distance = self.atr_stop_mult * self._entry_atr
                elif self.stop_loss_pct > 0:
                    self._stop_distance = self.stop_loss_pct / 100.0 * float(entry_price)
        else:
            self.reset()
            return float(signal), False

        move = (current_price - entry_price) / entry_price * direction

        # trailing stop
        if self.trailing_stop_pct > 0:
            self._position_high = max(self._position_high, move)
            trail_off = self._position_high - self.trailing_stop_pct / 100.0
            if move <= trail_off:
                self.reason = "trailing_stop"
                return 0.0, True

        # breakeven ratchet: once R reached, stop is moved to breakeven
        if self.breakeven_r > 0 and self._stop_distance and self._stop_distance > 0:
            r_multiple = move * float(entry_price) / self._stop_distance
            if r_multiple >= self.breakeven_r:
                self._breakeven_armed = True
            if self._breakeven_armed and move <= 0:
                self.reason = "breakeven"
                return 0.0, True

        # volatility-aware ATR stop
        if self.atr_stop_mult > 0 and self._entry_atr is not None and self._entry_atr > 0:
            if move <= -self.atr_stop_mult * self._entry_atr / float(entry_price):
                self.reason = "atr_stop"
                return 0.0, True

        if self.stop_loss_pct > 0 and move <= -self.stop_loss_pct / 100.0:
            self.reason = "stop_loss"
            return 0.0, True

        if self.take_profit_pct > 0 and move >= self.take_profit_pct / 100.0:
            self.reason = "take_profit"
            return 0.0, True

        # time-based exit
        if self.time_exit_days > 0 and days_held >= self.time_exit_days:
            self.reason = "time_exit"
            return 0.0, True

        return float(signal), False


def _sign(x: float) -> float:
    if x > 0:
        return 1.0
    if x < 0:
        return -1.0
    return 0.0