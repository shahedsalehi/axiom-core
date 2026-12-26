"""Paper trading book (feature #67).

Tracks what a strategy WOULD have done in real time, filling every signal
change at the close and marking the book against live quotes — then compares
the paper result with the strategy's own backtest curve. This is the
"does reality match the backtest?" instrument: signals -> fills -> P&L.

Model per tracked strategy:
  - each sync re-runs the backtest on cached data through the last close and
    reads the engine's final intended position (shares).
  - if that differs from the paper book's held qty, a fill happens at the last
    close (cash -= delta * price), so the book mirrors the strategy's decisions
    without any look-ahead beyond the last completed bar.
  - the held shares are then marked against the LIVE quote for today's paper
    P&L; the gap to the backtest's theoretical equity is reported as drift.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import date
from pathlib import Path


from ..core.io_utils import atomic_write_json
from .fetcher import get_quotes
from .local_cache import LocalCache
from ..engine.engine import BacktestConfig, run_backtest

log = logging.getLogger("axiom.paper")

DEFAULT_FILE = Path(__file__).resolve().parent.parent.parent / "data_cache" / "paper.json"


def _next_avg_cost(qty: float, avg: float, new_qty: float, price: float) -> float:
    """Average cost after a fill, using average-cost accounting.

    - opening from flat, or flipping sign: the new leg starts at ``price``;
    - scaling in: blend only the ADDED shares;
    - reducing: the average cost of the remaining shares does not change.
    Blending on every change (the old formula) could drive a cost basis to zero.
    """
    qty = float(qty or 0.0)
    new_qty = float(new_qty or 0.0)
    if abs(new_qty) <= 1e-9:
        return 0.0
    if abs(qty) <= 1e-9 or qty * new_qty < 0:
        return float(price)
    if abs(new_qty) > abs(qty):
        added = abs(new_qty) - abs(qty)
        return (float(avg) * abs(qty) + added * float(price)) / abs(new_qty)
    return float(avg)


def _unrealized_pnl(qty: float, avg: float, mark: float) -> float:
    """Signed mark-to-market P&L: ``(mark - avg) * qty`` works for shorts too."""
    qty = float(qty or 0.0)
    if abs(qty) <= 1e-9:
        return 0.0
    return (float(mark) - float(avg)) * qty


class PaperBook:
    def __init__(self, path: Path = DEFAULT_FILE, cache: LocalCache | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.cache = cache or LocalCache()
        self._lock = threading.Lock()

    def _load(self) -> dict:
        if not self.path.exists():
            return {"entries": []}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {"entries": []}

    def _save(self, data: dict) -> None:
        atomic_write_json(self.path, data, indent=2)

    def list(self) -> list[dict]:
        return self._load()["entries"]

    def track(
        self,
        symbol: str,
        strategy: str,
        strategy_params: dict | None = None,
        start: str = "2015-01-01",
        initial_capital: float = 100_000.0,
    ) -> dict:
        entry = {
            "id": str(uuid.uuid4())[:10],
            "symbol": symbol.upper(),
            "strategy": strategy,
            "strategy_params": strategy_params or {},
            "start": start,
            "initial_capital": float(initial_capital),
            "created_at": time.time(),
            "cash": float(initial_capital),
            "qty": 0.0,
            "avg_cost": 0.0,
            "last_close": None,
            "backtest_equity": None,
            "last_sync_at": None,
            "error": None,
        }
        with self._lock:
            data = self._load()
            data["entries"].insert(0, entry)
            self._save(data)
        self.sync_one(entry["id"])
        return self.get(entry["id"])

    def untrack(self, pid: str) -> bool:
        with self._lock:
            data = self._load()
            kept = [e for e in data["entries"] if e.get("id") != pid]
            if len(kept) == len(data["entries"]):
                return False
            data["entries"] = kept
            self._save(data)
        return True

    def get(self, pid: str) -> dict | None:
        for e in self.list():
            if e.get("id") == pid:
                return e
        return None

    def sync_one(self, pid: str) -> dict:
        entry = self.get(pid)
        if entry is None:
            return {"error": "not found"}
        try:
            df = self.cache.load(entry["symbol"], start=entry["start"], end=date.today().isoformat())
            if df is None or len(df) < 5:
                entry["error"] = "not enough cached data"
            else:
                cfg = BacktestConfig(
                    symbol=entry["symbol"],
                    strategy=entry["strategy"],
                    strategy_params=dict(entry.get("strategy_params") or {}),
                    start=entry["start"],
                    end=str(df.index[-1].date()),
                    initial_capital=entry["initial_capital"],
                )
                res = run_backtest(df, cfg)
                pos = res.equity_curve
                new_qty = float(pos["position"].iloc[-1])
                last_close = float(df["Close"].iloc[-1])
                backtest_equity = float(pos["equity"].iloc[-1])

                if entry.get("last_sync_at") is None:
                    # First sync: seed the book AT the backtest's current state
                    # (position + cash) so drift measures only the live-mark gap
                    # going forward, not the strategy's historical P&L.
                    entry["cash"] = backtest_equity - new_qty * last_close
                    entry["avg_cost"] = last_close if abs(new_qty) > 1e-9 else 0.0
                else:
                    # fill any signal change at the last close
                    qty = float(entry.get("qty", 0.0))
                    delta = new_qty - qty
                    if abs(delta) > 1e-9 and last_close and last_close > 0:
                        entry["cash"] = float(entry.get("cash", entry["initial_capital"])) - delta * last_close
                        entry["avg_cost"] = _next_avg_cost(
                            qty, float(entry.get("avg_cost", 0.0)), new_qty, last_close
                        )
                entry["qty"] = new_qty
                entry["last_close"] = last_close
                entry["backtest_equity"] = backtest_equity

                # mark against live quote
                try:
                    q = get_quotes([entry["symbol"]])
                    live = None
                    if q and q[0].get("price") is not None:
                        live = float(q[0]["price"])
                except Exception:  # noqa: BLE001
                    live = None
                entry["live_price"] = live
                mark = live if live else last_close
                mv = float(entry["qty"]) * mark
                equity = float(entry["cash"]) + mv
                entry["paper_equity"] = round(equity, 2)
                # Signed quantity: a short's unrealized P&L is (mark - avg) * qty,
                # which is negative when the price rises. The old long-only formula
                # reported a short's losses as gains.
                entry["unrealized_pnl"] = round(
                    _unrealized_pnl(float(entry["qty"]), float(entry["avg_cost"]), mark), 2
                )
                entry["drift_vs_backtest"] = round(equity - backtest_equity, 2)
                entry["backtest_return_pct"] = round(backtest_equity / entry["initial_capital"] - 1.0, 4)
                entry["paper_return_pct"] = round(equity / entry["initial_capital"] - 1.0, 4)
                entry["error"] = None
        except Exception as exc:  # noqa: BLE001
            log.exception("paper sync failed for %s", pid)
            entry["error"] = str(exc)
        entry["last_sync_at"] = time.time()
        with self._lock:
            data = self._load()
            for i, e in enumerate(data["entries"]):
                if e.get("id") == pid:
                    data["entries"][i] = entry
            self._save(data)
        return entry

    def sync_all(self) -> dict:
        out = []
        for e in self.list():
            out.append(self.sync_one(e["id"]))
        return {"entries": out}


_paper: PaperBook | None = None


def paper_book() -> PaperBook:
    global _paper
    if _paper is None:
        _paper = PaperBook()
    return _paper
