"""Technical indicator functions built on pandas/numpy.

All functions take a pandas Series of prices (Close) and return a Series
of the indicator on the same index. Missing/warm-up values are NaN.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(period, min_periods=period).mean()


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    out = 100 - (100 / (1 + rs))
    # A window with no losses is RSI 100, not NaN: returning NaN made the
    # overbought signal fire as "flat" on exactly the strongest uptrends, and
    # leaked NaN into the screener's JSON. A perfectly flat window is 50.
    both_zero = (avg_gain == 0) & (avg_loss == 0)
    out = out.mask((avg_loss == 0) & (avg_gain > 0), 100.0)
    out = out.mask((avg_gain == 0) & (avg_loss > 0), 0.0)
    return out.mask(both_zero, 50.0)


def macd(
    series: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[pd.Series, pd.Series, pd.Series]:
    fast_line = ema(series, fast)
    slow_line = ema(series, slow)
    macd_line = fast_line - slow_line
    signal_line = macd_line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    histogram = macd_line - signal_line
    return macd_line, signal_line, histogram


def bollinger(
    series: pd.Series, period: int = 20, num_std: float = 2.0
) -> tuple[pd.Series, pd.Series, pd.Series]:
    mid = sma(series, period)
    std = series.rolling(period, min_periods=period).std(ddof=0)
    upper = mid + num_std * std
    lower = mid - num_std * std
    return upper, mid, lower


def donchian(series: pd.Series, period: int = 20) -> tuple[pd.Series, pd.Series]:
    upper = series.rolling(period, min_periods=period).max().shift(1)
    lower = series.rolling(period, min_periods=period).min().shift(1)
    return upper, lower


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["High"], df["Low"], df["Close"]
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def stochastic(
    df: pd.DataFrame, k: int = 14, d: int = 3
) -> tuple[pd.Series, pd.Series]:
    low_min = df["Low"].rolling(k, min_periods=k).min()
    high_max = df["High"].rolling(k, min_periods=k).max()
    k_line = 100 * (df["Close"] - low_min) / (high_max - low_min).replace(0, np.nan)
    d_line = k_line.rolling(d, min_periods=d).mean()
    return k_line, d_line


def momentum(series: pd.Series, period: int = 12) -> pd.Series:
    return series.pct_change(period)


def price_pct(series: pd.Series, period: int = 1) -> pd.Series:
    return series.pct_change(period)


def rolling_volatility(series: pd.Series, period: int = 20) -> pd.Series:
    return series.pct_change().rolling(period, min_periods=period).std() * np.sqrt(252)


def roc(series: pd.Series, period: int = 12) -> pd.Series:
    return (series / series.shift(period) - 1.0) * 100.0


def williams_r(df: pd.DataFrame, period: int = 14) -> pd.Series:
    hn = df["High"].rolling(period, min_periods=period).max()
    ln = df["Low"].rolling(period, min_periods=period).min()
    return -100 * (hn - df["Close"]) / (hn - ln).replace(0, np.nan)


def cci(df: pd.DataFrame, period: int = 20) -> pd.Series:
    tp = (df["High"] + df["Low"] + df["Close"]) / 3
    sma_tp = tp.rolling(period, min_periods=period).mean()
    mean_dev = tp.rolling(period, min_periods=period).apply(
        lambda x: np.abs(x - x.mean()).mean(), raw=True
    )
    # A perfectly flat window has zero mean deviation. Dividing by it returned +-inf,
    # which `_val` hides but `_pct_rank` does not (it only drops NaN), so an infinite
    # CCI read as a real 0th percentile. NaN is the honest answer for an undefined value.
    return (tp - sma_tp) / (0.015 * mean_dev).replace(0, np.nan)


def true_range(df: pd.DataFrame) -> pd.Series:
    high, low = df["High"], df["Low"]
    prev_close = df["Close"].shift(1)
    return pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)


def zscore(series: pd.Series, period: int = 20) -> pd.Series:
    mean = series.rolling(period, min_periods=period).mean()
    std = series.rolling(period, min_periods=period).std(ddof=0)
    return (series - mean) / std.replace(0, np.nan)


def supertrend(
    df: pd.DataFrame, period: int = 10, multiplier: float = 3.0
) -> tuple[pd.Series, pd.Series]:
    """Return (superTrendLine, direction: +1 up, -1 down)."""
    atr_series = atr(df, period)
    hl2 = (df["High"] + df["Low"]) / 2
    upper_band = hl2 + multiplier * atr_series
    lower_band = hl2 - multiplier * atr_series

    final_upper = upper_band.copy()
    final_lower = lower_band.copy()
    supertrend_series = pd.Series(index=df.index, dtype=float)
    direction = pd.Series(index=df.index, dtype=float)

    final_upper.iloc[0] = upper_band.iloc[0]
    final_lower.iloc[0] = lower_band.iloc[0]
    supertrend_series.iloc[0] = final_upper.iloc[0]
    direction.iloc[0] = 1.0

    for i in range(1, len(df.index)):
        prev_close = df["Close"].iloc[i - 1]
        prev_upper = final_upper.iloc[i - 1]
        prev_lower = final_lower.iloc[i - 1]
        cu = upper_band.iloc[i] if upper_band.iloc[i] < prev_upper or prev_close > prev_upper else prev_upper
        cl = lower_band.iloc[i] if lower_band.iloc[i] > prev_lower or prev_close < prev_lower else prev_lower
        final_upper.iloc[i] = cu
        final_lower.iloc[i] = cl
        if prev_close <= prev_upper:
            direction.iloc[i] = -1.0
        else:
            direction.iloc[i] = 1.0
        supertrend_series.iloc[i] = final_lower.iloc[i] if direction.iloc[i] == 1.0 else final_upper.iloc[i]

    supertrend_series = supertrend_series.ffill()
    return supertrend_series, direction


def chande_momentum(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    ups = delta.clip(lower=0.0).rolling(period).sum()
    downs = -delta.clip(upper=0.0).rolling(period).sum()
    return 100 * (ups - downs) / (ups + downs).replace(0, np.nan)


def keltner(
    df: pd.DataFrame, period: int = 20, multiplier: float = 2.0
) -> tuple[pd.Series, pd.Series, pd.Series]:
    mid = ema(df["Close"], period)
    band = multiplier * atr(df, period)
    return mid + band, mid, mid - band
# --------------------------------------------------------------------------- #
# Trend strength, participation and regime (the set the technical analyst needs)
# --------------------------------------------------------------------------- #


def directional_movement(
    df: pd.DataFrame, period: int = 14
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Return (adx, +DI, -DI). ADX is smoothed before it is published (Wilder)."""
    up = df["High"].diff()
    down = -df["Low"].diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)
    tr = true_range(df)
    atr_s = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    plus_di = 100 * plus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr_s
    minus_di = 100 * minus_dm.ewm(alpha=1 / period, adjust=False, min_periods=period).mean() / atr_s
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    adx_s = dx.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    return adx_s, plus_di, minus_di


def choppiness(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """0-100: high means range-bound/sideways, low means a directional trend."""
    tr = true_range(df)
    tr_sum = tr.rolling(period, min_periods=period).sum()
    hi = df["High"].rolling(period, min_periods=period).max()
    lo = df["Low"].rolling(period, min_periods=period).min()
    rng = (hi - lo).replace(0, np.nan)
    return 100 * np.log10(tr_sum / rng) / np.log10(period)


def obv(df: pd.DataFrame) -> pd.Series:
    direction = np.sign(df["Close"].diff().fillna(0.0))
    return (direction * df["Volume"].fillna(0.0)).cumsum()


def mfi(df: pd.DataFrame, period: int = 14) -> pd.Series:
    tp = (df["High"] + df["Low"] + df["Close"]) / 3
    flow = tp * df["Volume"].fillna(0.0)
    up = flow.where(tp > tp.shift(1), 0.0).rolling(period, min_periods=period).sum()
    down = flow.where(tp < tp.shift(1), 0.0).rolling(period, min_periods=period).sum()
    ratio = up / down.replace(0, np.nan)
    return 100 - (100 / (1 + ratio))


def vwap(df: pd.DataFrame, period: int = 20) -> pd.Series:
    """Rolling volume-weighted average price (not session VWAP; daily bars)."""
    tp = (df["High"] + df["Low"] + df["Close"]) / 3
    vol = df["Volume"].fillna(0.0)
    return (tp * vol).rolling(period, min_periods=period).sum() / vol.rolling(
        period, min_periods=period
    ).sum().replace(0, np.nan)


def aroon(df: pd.DataFrame, period: int = 25) -> tuple[pd.Series, pd.Series]:
    up = df["High"].rolling(period + 1, min_periods=period + 1).apply(
        lambda x: 100.0 * float(np.argmax(x)) / period, raw=True
    )
    down = df["Low"].rolling(period + 1, min_periods=period + 1).apply(
        lambda x: 100.0 * float(np.argmin(x)) / period, raw=True
    )
    return up, down


def trix(series: pd.Series, period: int = 15) -> pd.Series:
    triple = ema(ema(ema(series, period), period), period)
    return triple.pct_change() * 100.0


def ulcer_index(series: pd.Series, period: int = 14) -> pd.Series:
    roll_max = series.rolling(period, min_periods=period).max()
    drawdown = 100 * (series - roll_max) / roll_max.replace(0, np.nan)
    return np.sqrt((drawdown**2).rolling(period, min_periods=period).mean())


def stoch_rsi(
    series: pd.Series, period: int = 14, k: int = 3, d: int = 3
) -> tuple[pd.Series, pd.Series]:
    rsi_s = rsi(series, period)
    lo = rsi_s.rolling(period, min_periods=period).min()
    hi = rsi_s.rolling(period, min_periods=period).max()
    raw = 100 * (rsi_s - lo) / (hi - lo).replace(0, np.nan)
    k_line = raw.rolling(k, min_periods=k).mean()
    return k_line, k_line.rolling(d, min_periods=d).mean()


def ppo(
    series: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[pd.Series, pd.Series, pd.Series]:
    fast_line = ema(series, fast)
    slow_line = ema(series, slow)
    ppo_line = 100 * (fast_line - slow_line) / slow_line.replace(0, np.nan)
    signal_line = ppo_line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return ppo_line, signal_line, ppo_line - signal_line


def tsi(series: pd.Series, long: int = 25, short: int = 13) -> pd.Series:
    delta = series.diff()
    smooth = ema(ema(delta, long), short)
    smooth_abs = ema(ema(delta.abs(), long), short)
    return 100 * smooth / smooth_abs.replace(0, np.nan)


def chaikin_money_flow(df: pd.DataFrame, period: int = 20) -> pd.Series:
    hl = (df["High"] - df["Low"]).replace(0, np.nan)
    mfm = ((df["Close"] - df["Low"]) - (df["High"] - df["Close"])) / hl
    mfv = mfm.fillna(0.0) * df["Volume"].fillna(0.0)
    return mfv.rolling(period, min_periods=period).sum() / df["Volume"].rolling(
        period, min_periods=period
    ).sum().replace(0, np.nan)


def force_index(df: pd.DataFrame, period: int = 13) -> pd.Series:
    raw = df["Close"].diff() * df["Volume"].fillna(0.0)
    return ema(raw.fillna(0.0), period)


def linreg_slope(series: pd.Series, period: int = 20) -> pd.Series:
    """Normalized slope: percent change per bar over the window."""
    x = np.arange(period, dtype=float)
    x_centered = x - x.mean()
    denom = float((x_centered**2).sum())

    def _slope(window: np.ndarray) -> float:
        y = window - window.mean()
        return float((x_centered * y).sum() / denom)

    slope = series.rolling(period, min_periods=period).apply(_slope, raw=True)
    return 100 * slope / series.rolling(period, min_periods=period).mean().replace(0, np.nan)


def percentile_rank(series: pd.Series, period: int = 252) -> pd.Series:
    """Where the latest value sits in its own trailing window, 0-100."""
    return series.rolling(period, min_periods=max(20, period // 4)).apply(
        lambda window: 100.0 * float((window <= window[-1]).mean()), raw=True
    )


def natr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    return 100 * atr(df, period) / df["Close"].replace(0, np.nan)


def coppock(series: pd.Series, long: int = 14, short: int = 11, wma: int = 10) -> pd.Series:
    total = roc(series, long) + roc(series, short)
    weights = np.arange(1, wma + 1, dtype=float)
    return total.rolling(wma, min_periods=wma).apply(
        lambda window: float(np.dot(window, weights) / weights.sum()), raw=True
    )


def mass_index(df: pd.DataFrame, period: int = 25) -> pd.Series:
    rng = (df["High"] - df["Low"]).replace(0, np.nan)
    single = ema(rng, 9) / ema(ema(rng, 9), 9)
    return single.rolling(period, min_periods=period).sum()


def fisher_transform(df: pd.DataFrame, period: int = 10) -> pd.Series:
    hl2 = (df["High"] + df["Low"]) / 2
    hi = hl2.rolling(period, min_periods=period).max()
    lo = hl2.rolling(period, min_periods=period).min()
    position = 2 * ((hl2 - lo) / (hi - lo).replace(0, np.nan) - 0.5)
    smoothed = position.ewm(span=5, adjust=False).mean()
    # The transform is only defined on the OPEN interval (-1, 1). A window in which every
    # bar makes a new low drives `position` (and its smoothed average) to exactly -1, so
    # the old `log((1 + s) / (1 - s))` took log(0) and returned -inf with a numpy
    # divide-by-zero warning; a relentless rally does the same to the denominator, only
    # the `replace(0, np.nan)` caught that side. Both sides are clamped the way Ehlers'
    # reference implementation does, so the series is finite everywhere it is defined.
    # This mattered beyond the warning: `_pct_rank` drops NaN but not -inf, so an
    # infinite Fisher value used to read as a genuine 0th percentile.
    limit = 1.0 - 1e-6
    clipped = smoothed.clip(-limit, limit)
    return 0.5 * np.log((1 + clipped) / (1 - clipped))


def dpo(series: pd.Series, period: int = 20) -> pd.Series:
    shift = period // 2 + 1
    return series - series.shift(shift).rolling(period, min_periods=period).mean()


def vortex(df: pd.DataFrame, period: int = 14) -> tuple[pd.Series, pd.Series]:
    vm_plus = (df["High"] - df["Low"].shift(1)).abs()
    vm_minus = (df["Low"] - df["High"].shift(1)).abs()
    tr_sum = true_range(df).rolling(period, min_periods=period).sum().replace(0, np.nan)
    return (
        vm_plus.rolling(period, min_periods=period).sum() / tr_sum,
        vm_minus.rolling(period, min_periods=period).sum() / tr_sum,
    )


def elder_ray(df: pd.DataFrame, period: int = 13) -> tuple[pd.Series, pd.Series]:
    bull = df["High"] - ema(df["Close"], period)
    bear = df["Low"] - ema(df["Close"], period)
    return bull, bear
