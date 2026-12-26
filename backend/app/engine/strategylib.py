"""Persistent Strategy Library (JSON documents).

A library entry is a *named* strategy definition (a single backtest OR a
multi-symbol portfolio configuration) that carries its own performance track
record. Every time you run it you can "record" a snapshot — the metrics and a
downsampled equity curve are appended to the entry's history, letting you see
how the same strategy performed at different points in time.

This gives the desk three capabilities on top of the raw backtester:
  1. Save named strategy configurations (single or portfolio).
  2. Maintain historical performance snapshots per strategy over time.
  3. Compare any subset of saved strategies side-by-side.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from ..core.io_utils import atomic_write_json

DEFAULT_STORE = Path(__file__).resolve().parent.parent.parent / "data_cache" / "strategies"

# One-click strategy presets (#16): import any of these into the library,
# then run / record snapshots from the Library page.
PRESETS: list[dict] = [
    {
        "id": "golden-cross",
        "name": "Golden Cross (long-term trend)",
        "profile": "conservative",
        "description": "Long-only 50/200 SMA trend filter. Few trades, low turnover, classic institutional style.",
        "kind": "single",
        "strategy": "golden_cross",
        "strategy_params": {"fast": 50, "slow": 200, "adx_threshold": 0.0},
        "start": "2010-01-01",
        "suggested_symbols": ["SPY", "QQQ", "XLK"],
    },
    {
        "id": "sma-slow",
        "name": "Slow SMA cross",
        "profile": "conservative",
        "description": "50/200 SMA cross with shorting allowed. Hedged trend riding across regimes.",
        "kind": "single",
        "strategy": "sma_cross",
        "strategy_params": {"fast": 50, "slow": 200, "reversal": False},
        "start": "2010-01-01",
        "suggested_symbols": ["SPY", "QQQ", "GLD"],
    },
    {
        "id": "rsi-reversion",
        "name": "RSI mean reversion",
        "profile": "conservative",
        "description": "Buy oversold / fade overbought on RSI(14). Works best on wide mean-reverting ETFs.",
        "kind": "single",
        "strategy": "rsi",
        "strategy_params": {"period": 14, "overbought": 75.0, "oversold": 25.0, "mode": "mean_reversion"},
        "start": "2010-01-01",
        "suggested_symbols": ["SPY", "EEM", "GLD"],
    },
    {
        "id": "bollinger-bands",
        "name": "Bollinger reversion",
        "profile": "balanced",
        "description": "Fade 2σ Bollinger touches. Classic bands, works when price stays within range.",
        "kind": "single",
        "strategy": "bollinger_reversion",
        "strategy_params": {"period": 20, "num_std": 2.0},
        "start": "2010-01-01",
        "suggested_symbols": ["SPY", "IWM", "TLT"],
    },
    {
        "id": "macd-swings",
        "name": "MACD swings",
        "profile": "balanced",
        "description": "12/26/9 MACD signal-line cross. Balanced momentum with pullback risk.",
        "kind": "single",
        "strategy": "macd",
        "strategy_params": {"fast": 12, "slow": 26, "signal": 9},
        "start": "2010-01-01",
        "suggested_symbols": ["SPY", "QQQ", "AAPL"],
    },
    {
        "id": "supertrend",
        "name": "Supertrend",
        "profile": "aggressive",
        "description": "ATR-based trend flip, 10/3. Fast exits both ways. High churn, long-biased.",
        "kind": "single",
        "strategy": "supertrend",
        "strategy_params": {"period": 10, "multiplier": 3.0},
        "start": "2010-01-01",
        "suggested_symbols": ["SPY", "TSLA", "NVDA"],
    },
    {
        "id": "donchian-breakout",
        "name": "Donchian breakout",
        "profile": "aggressive",
        "description": "20/10 Donchian channel breakout — Turtle-style, momentum capturing.",
        "kind": "single",
        "strategy": "donchian",
        "strategy_params": {"entry": 20, "exit": 10},
        "start": "2010-01-01",
        "suggested_symbols": ["NVDA", "META", "QQQ"],
    },
    {
        "id": "ema-fast",
        "name": "Fast EMA cross",
        "profile": "aggressive",
        "description": "12/26 EMA cross with shorting. Frequent signals, high turnover.",
        "kind": "single",
        "strategy": "ema_cross",
        "strategy_params": {"fast": 12, "slow": 26},
        "start": "2010-01-01",
        "suggested_symbols": ["SPY", "QQQ", "GLD"],
    },
    {
        "id": "core-etfs",
        "name": "Core ETF rotation (portfolio)",
        "profile": "balanced",
        "description": "SMA 20/60 on a monthly-rebalanced SPY/QQQ/GLD/TLT basket with popular weights.",
        "kind": "portfolio",
        "strategy": "sma_cross",
        "strategy_params": {"fast": 20, "slow": 60, "reversal": False},
        "symbols": ["SPY", "QQQ", "GLD", "TLT"],
        "weights": {"SPY": 40, "QQQ": 30, "GLD": 15, "TLT": 15},
        "rebalance": "monthly",
        "start": "2010-01-01",
    },
    {
        "id": "market-neutral",
        "name": "Long/short rotation (aggressive)",
        "profile": "aggressive",
        "description": "Momentum-flavored basket: long tech leaders, short exposure via TLT inverse wing in rotation.",
        "kind": "portfolio",
        "strategy": "ema_cross",
        "strategy_params": {"fast": 12, "slow": 26},
        "symbols": ["QQQ", "XLK", "TLT", "SH"],
        "weights": {"QQQ": 40, "XLK": 30, "TLT": 20, "SH": 10},
        "rebalance": "monthly",
        "start": "2010-01-01",
    },
]


class StrategyLibrary:
    """JSON-backed store of named strategies with performance history."""

    def __init__(self, root: Path = DEFAULT_STORE) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _file(self, sid: str) -> Path:
        return self.root / f"{sid}.json"

    def create(self, definition: dict[str, Any], solver: dict[str, Any] | None = None) -> str:
        """Create a new library entry.

        `definition` holds the named config (symbols, strategy, params, ...).
        If `solver` is given (metrics + optional equity curve) the first
        snapshot is recorded here so the entry starts with a live record.
        """
        sid = str(uuid.uuid4())[:12]
        record = {
            "id": sid,
            "created_at": time.time(),
            "name": definition.get("name", ""),
            "kind": definition.get("kind", "single"),
            "symbol": definition.get("symbol"),
            "symbols": definition.get("symbols", []),
            "strategy": definition.get("strategy", ""),
            "strategy_params": definition.get("strategy_params", {}),
            "weights": definition.get("weights", {}),
            "rebalance": definition.get("rebalance", "monthly"),
            "start": definition.get("start", ""),
            "end": definition.get("end", ""),
            "commission_pct": definition.get("commission_pct", 0.0),
            "slippage_bps": definition.get("slippage_bps", 0.0),
            "history": [],
        }
        if solver:
            record_snapshot = _snapshot(**solver)
            if record_snapshot:
                record["history"].append(record_snapshot)
        atomic_write_json(self._file(sid), record)
        return sid

    def record(self, sid: str, solver: dict[str, Any]) -> bool:
        """Append a performance snapshot to an existing strategy's history."""
        entry = self.load(sid)
        if entry is None:
            return False
        snap = _snapshot(**solver)
        if not snap:
            return False
        entry.setdefault("history", []).append(snap)
        atomic_write_json(self._file(sid), entry)
        return True

    def list(self) -> list[dict]:
        """Summaries only (no full history/equity) for the library grid."""
        out = []
        for path in sorted(self.root.glob("*.json")):
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            hist = d.get("history") or []
            latest = hist[-1] if hist else {}
            out.append(
                {
                    "id": d.get("id", path.stem),
                    "name": d.get("name", ""),
                    "kind": d.get("kind", "single"),
                    "symbol": d.get("symbol"),
                    "symbols": d.get("symbols", []),
                    "strategy": d.get("strategy"),
                    "created_at": d.get("created_at"),
                    "snapshots": len(hist),
                    "latest": latest,
                }
            )
        out.sort(key=lambda r: r.get("created_at") or 0, reverse=True)
        return out

    def load(self, sid: str) -> dict | None:
        path = self._file(sid)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def delete(self, sid: str) -> bool:
        path = self._file(sid)
        if path.exists():
            path.unlink()
            return True
        return False


def _snapshot(
    metrics: dict[str, Any],
    equity: list[dict] | None = None,
    n_points: int = 300,
    price_source: str = "live",
) -> dict | None:
    """Build an immutable historical snapshot of a strategy run."""
    if not metrics:
        return None
    curve = _downsample(equity, n_points) if equity else []
    return {
        "ts": time.time(),
        "date": time.strftime("%Y-%m-%d"),
        "price_source": price_source,
        "metrics": _clean(metrics),
        "equity": curve,
    }


def _downsample(equity: list[dict] | None, n: int = 300) -> list[dict]:
    if not equity or n <= 0:
        return []
    n = min(n, len(equity))
    idx = np.linspace(0, len(equity) - 1, n).astype(int)
    out = []
    for i in idx:
        p = equity[i]
        out.append(
            {
                "date": p.get("date"),
                "equity": round(float(p.get("equity", 0)), 2),
                "benchmark": (
                    round(float(p["benchmark"]), 2) if p.get("benchmark") is not None else None
                ),
            }
        )
    return out


def _clean(metrics: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in metrics.items():
        if isinstance(v, float):
            if v != v or v in (float("inf"), float("-inf")):
                out[k] = None
            else:
                out[k] = v
        else:
            out[k] = v
    return out


def compare_entries(store: StrategyLibrary, ids: list[str]) -> dict[str, Any]:
    """Side-by-side comparison across saved strategies using their latest
    snapshot, plus aligned equity curves for charting."""
    entries = []
    for sid in ids:
        d = store.load(sid)
        if not d:
            continue
        hist = d.get("history") or []
        latest = hist[-1] if hist else {}
        entries.append(
            {
                "id": d["id"],
                "name": d.get("name", ""),
                "kind": d.get("kind", "single"),
                "symbol": d.get("symbol"),
                "symbols": d.get("symbols", []),
                "strategy": d.get("strategy"),
                "snapshots": len(hist),
                "latest": latest,
                "equity": latest.get("equity", []),
                "as_of": latest.get("date"),
            }
        )
    if not entries:
        raise ValueError("No saved strategies found for the requested ids.")

    columns = ["total_return", "cagr", "sharpe", "sortino", "max_drawdown", "win_rate", "num_trades", "annual_vol"]
    rows = []
    for e in entries:
        m = e["latest"].get("metrics", {}) if e["latest"] else {}
        rows.append({"id": e["id"], "name": e["name"], **{k: m.get(k) for k in columns}})

    # Align equity curves on a common (descending timestamp) axis is left to
    # the client; pass raw per-entry points so each can normalize itself.
    curves = [
        {"id": e["id"], "name": e["name"], "points": e["equity"]}
        for e in entries
    ]
    return {
        "entries": entries,
        "table": rows,
        "columns": columns,
        "curves": curves,
        "as_of": [e["as_of"] for e in entries],
    }