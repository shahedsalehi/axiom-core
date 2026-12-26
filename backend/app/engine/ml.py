"""Walk-forward ML signal model (FEATURE_IDEAS #11, numpy-only).

Trains a logistic-regression classifier on engineered technical features and
emits positions in {-1, 0, 1} through the standard ``generate_signals``
contract, so it plugs into every strategy slot (backtest, portfolio, sweep...).

No-look-ahead guarantee: the model is RE-FIT on a rolling window of PAST data
only; each prediction uses features known at that bar and a target computed
from FORWARD returns that the fit never sees. During the warm-up window the
signal is flat (0).

This is intentionally a lightweight linear baseline — the point is a real
walk-forward ML signal with zero external dependencies, not a state-of-the-art
gradient booster (drop in sklearn's GBM later with the same interface).
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from . import indicators as ta

FEATURE_NAMES = [
    "mom_1", "mom_5", "mom_20", "mom_60", "rsi_14", "vol_20",
    "vol_ratio", "dist_200", "dist_high", "vol_vol_ratio",
]


def _features(df: pd.DataFrame) -> pd.DataFrame:
    close = df["Close"]
    vol = df.get("Volume", pd.Series(1.0, index=df.index))
    out = pd.DataFrame(index=df.index)
    out["mom_1"] = close.pct_change(1)
    out["mom_5"] = close.pct_change(5)
    out["mom_20"] = close.pct_change(20)
    out["mom_60"] = close.pct_change(60)
    out["rsi_14"] = ta.rsi(close, 14)
    v20 = close.pct_change().rolling(20).std()
    out["vol_20"] = v20
    out["vol_ratio"] = v20 / close.pct_change().rolling(60).std()
    out["dist_200"] = close / close.rolling(200).mean() - 1.0
    out["dist_high"] = close / close.rolling(252).max() - 1.0
    out["vol_vol_ratio"] = vol.rolling(5).mean() / vol.rolling(60).mean()
    return out


def _logistic_fit(X: np.ndarray, y: np.ndarray, epochs: int = 80, lr: float = 0.01, l2: float = 0.001) -> np.ndarray:
    """L2-regularized logistic regression via gradient descent (numpy)."""
    Xb = np.column_stack([np.ones(len(X)), X])
    w = np.zeros(Xb.shape[1])
    for _ in range(epochs):
        z = Xb @ w
        p = 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))
        grad = Xb.T @ (p - y) / len(y) + l2 * np.r_[0.0, w[1:]]
        w -= lr * grad
    return w


def _logistic_predict(X: np.ndarray, w: np.ndarray) -> np.ndarray:
    Xb = np.column_stack([np.ones(len(X)), X])
    z = Xb @ w
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def ml_signal_series(
    df: pd.DataFrame,
    train_window: int = 250,
    refit_every: int = 20,
    forward_days: int = 5,
    long_threshold: float = 0.55,
    short_threshold: float = 0.45,
    epochs: int = 80,
    lr: float = 0.01,
    l2: float = 0.001,
    rng_seed: int = 0,
) -> pd.Series:
    """Walk-forward logistic signal. Returns positions in {-1, 0, 1}."""
    if df is None or len(df) < train_window + 40:
        raise ValueError(f"Need at least {train_window + 40} bars for the ML signal.")
    feats = _features(df)
    close = df["Close"]
    target = (close.pct_change(forward_days).shift(-forward_days) > 0).astype(int)

    X = feats.to_numpy()
    y = target.to_numpy()
    n = len(df)
    pos = np.zeros(n)

    end = train_window
    while end < n - forward_days:
        train_start = max(0, end - train_window)
        # Labels look ``forward_days`` ahead, so the last forward_days rows of the
        # window are not yet observable at ``end``. Training on them leaked the
        # future into the one strategy that promises no look-ahead.
        label_end = max(train_start, end - forward_days)
        Xtr = X[train_start:label_end]
        ytr = y[train_start:label_end]
        valid = (~np.isnan(Xtr).any(axis=1)) & (~np.isnan(ytr))
        if valid.sum() >= 60:
            mu = np.nanmean(Xtr[valid], axis=0)
            sd = np.nanstd(Xtr[valid], axis=0) + 1e-9
            Xs = (Xtr[valid] - mu) / sd
            w = _logistic_fit(Xs, ytr[valid].astype(float), epochs=epochs, lr=lr, l2=l2)
            pred_end = min(end + refit_every, n - forward_days)
            Xpred = X[end:pred_end]
            Xp = (Xpred - mu) / sd
            prob = _logistic_predict(Xp, w)
            seg = np.where(prob >= long_threshold, 1.0, np.where(prob <= short_threshold, -1.0, 0.0))
            # don't act on rows with any NaN feature (still warming up)
            seg = np.where(np.isnan(Xpred).any(axis=1), 0.0, seg)
            pos[end:pred_end] = seg
        end += refit_every

    return pd.Series(pos, index=df.index)


def feature_importance(series: pd.Series, _dummy: Any = None) -> list[dict]:
    """Feature names for reporting (weights depend on the last fitted window)."""
    return [{"feature": f} for f in FEATURE_NAMES]
