"""Trade journal (feature #44).

Logs real trades (what the user actually did) with setup tags, computes
per-setup / per-instrument / per-symbol stats (win rate, avg R, expectancy,
profit factor), and can push summary insights into the agent knowledge base
so the LLM learns which setups actually work.

Storage
-------
Trades live in SQLite (``trade_journal``) via :mod:`app.core.db`. A trade is
stored whole in the ``doc`` JSON column, with ``id``/``seq``/``ts`` as columns so
listing is ``ORDER BY seq DESC`` (newest first, exactly the old head-insertion
order) without reading anything else. ``stats()`` and ``insights()`` group over
:meth:`TradeJournal.list` in Python, as they always did. A legacy
``data_cache/journal/trades.json`` array is imported once, on first use, and
recorded in ``legacy_imports``; an explicitly isolated store imports nothing.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..core import db

log = logging.getLogger("axiom.agent.journal")

DEFAULT_FILE = Path(__file__).resolve().parent.parent.parent / "data_cache" / "journal" / "trades.json"

# Frozen at import. A test may monkeypatch ``DEFAULT_FILE`` and then pass that
# same path explicitly; comparing an explicit argument against the *live* global
# would make such a store believe it is the default one and write the real
# database.
_LEGACY_FILE = DEFAULT_FILE

_CAP = 500

# Guards the one-time schema + legacy import. Deliberately not a per-store lock:
# callers may hold their own lock around a write that opens a connection.
_INIT_LOCK = threading.Lock()


class TradeJournal:
    def __init__(self, path: Path | None = None, *, db_path: str | Path | None = None) -> None:
        if db_path is not None:
            self.db_path: Path | None = Path(db_path)
        elif path is not None and Path(path) != _LEGACY_FILE:
            # An explicit path isolates the store: the database sits beside it.
            self.db_path = Path(path).parent / "axiom.db"
        else:
            self.db_path = None  # the application database
        is_default = path is None or Path(path) == _LEGACY_FILE
        self.legacy_path: Path | None = _LEGACY_FILE if is_default else None
        # Kept for callers that read it; the store no longer uses a JSON file.
        self.path = Path(path) if path is not None else _LEGACY_FILE
        self._ready = False

    # ------------------------------------------------------------ lifecycle --

    @contextmanager
    def _open(self) -> Iterator[Any]:
        """Yield a connection, running one-time schema + legacy setup first."""
        if not self._ready:
            with _INIT_LOCK:
                if not self._ready:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                        self._import_legacy(conn)
                    self._ready = True
        with db.connect(self.db_path) as conn:
            yield conn

    def _import_legacy(self, conn: Any) -> int:
        """Import the legacy JSON array once (ledger: ``legacy_imports``).

        The array is newest-first, so the earliest index gets the highest ``seq``
        and the original order survives.
        """
        path = self.legacy_path
        if path is None or not path.exists():
            return 0
        key = f"trade_journal:{path}"
        if db.legacy_import_done(conn, key):
            return 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a corrupt legacy file must not break boot
            log.warning("legacy trade journal %s is unreadable; skipping import", path)
            return 0
        records = data if isinstance(data, list) else []
        total = len(records)
        rows: list[dict[str, Any]] = []
        for index, record in enumerate(records):
            if not isinstance(record, dict) or not record.get("id"):
                continue
            rows.append(
                {
                    "id": str(record["id"]),
                    "seq": total - index,
                    "ts": float(record.get("ts") or 0.0),
                    "doc": json.dumps(record, default=str),
                }
            )
        written = db.insert_many(conn, "trade_journal", rows)
        db.record_legacy_import(conn, key, written)
        if written:
            log.info("imported %d journaled trade(s) from %s into SQLite", written, path)
        return written

    # --------------------------------------------------------------- public --

    def add(self, trade: dict) -> dict:
        """Derive P&L / R multiple for one trade and store it (newest first)."""
        entry = float(trade.get("entry") or 0)
        exit_ = float(trade.get("exit") or 0)
        qty = float(trade.get("qty") or 1)
        side = str(trade.get("side") or "long")
        direction = 1.0 if side == "long" else -1.0
        risk = abs(float(trade.get("risk") or 0)) or None
        pnl = direction * (exit_ - entry) * qty
        r_multiple = None
        if risk and risk > 0:
            r_multiple = round(pnl / risk, 3)
        item = {
            "id": str(uuid.uuid4())[:12],
            "ts": time.time(),
            "date": str(trade.get("date") or time.strftime("%Y-%m-%d")),
            "symbol": str(trade.get("symbol") or "").upper(),
            "instrument": str(trade.get("instrument") or "stock"),
            "side": side,
            "entry": entry,
            "exit": exit_,
            "qty": qty,
            "strike": trade.get("strike"),
            "expiry": trade.get("expiry"),
            "risk": risk,
            "pnl": round(pnl, 2),
            "r_multiple": r_multiple,
            "setup": str(trade.get("setup") or ""),
            "notes": str(trade.get("notes") or "")[:500],
        }
        with self._open() as conn:
            conn.execute(
                "INSERT INTO trade_journal (id, seq, ts, doc) VALUES "
                "(:id, (SELECT COALESCE(MAX(seq), 0) FROM trade_journal) + 1, :ts, :doc)",
                {"id": item["id"], "ts": item["ts"], "doc": json.dumps(item, default=str)},
            )
            # Keep only the newest ``_CAP`` rows (mirrors the old list slice).
            conn.execute(
                "DELETE FROM trade_journal WHERE id NOT IN ("
                "SELECT id FROM trade_journal ORDER BY seq DESC LIMIT :cap)",
                {"cap": _CAP},
            )
        return item

    def list(self) -> list[dict]:
        """Journaled trades, newest first."""
        with self._open() as conn:
            rows = conn.execute("SELECT * FROM trade_journal ORDER BY seq DESC").fetchall()
        return [_to_public(row) for row in rows]

    def delete(self, tid: str) -> bool:
        """Delete one trade; True when a row was removed."""
        with self._open() as conn:
            cur = conn.execute("DELETE FROM trade_journal WHERE id = :id", {"id": tid})
        return cur.rowcount > 0

    def stats(self) -> dict[str, Any]:
        trades = self.list()
        if not trades:
            return {"n": 0}

        def _group(key: str):
            groups: dict[str, list[float]] = defaultdict(list)
            for t in trades:
                k = str(t.get(key) or "—")
                if t.get("pnl") is not None:
                    groups[k].append(t["pnl"])
            out = []
            for k, pls in groups.items():
                wins = [p for p in pls if p > 0]
                losses = [p for p in pls if p < 0]
                gross_win = sum(wins)
                gross_loss = abs(sum(losses)) or 0.0
                out.append(
                    {
                        "group": k,
                        "n": len(pls),
                        "win_rate": round(len(wins) / len(pls), 4) if pls else None,
                        "net": round(sum(pls), 2),
                        "avg_pnl": round(sum(pls) / len(pls), 2),
                        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss else None,
                        "avg_win": round(gross_win / len(wins), 2) if wins else None,
                        "avg_loss": round(gross_loss / len(losses), 2) if losses else None,
                    }
                )
            out.sort(key=lambda r: r["net"], reverse=True)
            return out

        pls = [t["pnl"] for t in trades if t.get("pnl") is not None]
        wins = [p for p in pls if p > 0]
        losses = [p for p in pls if p < 0]
        r_multiples = [t["r_multiple"] for t in trades if t.get("r_multiple") is not None]
        gross_win = sum(wins)
        gross_loss = abs(sum(losses)) or 0.0
        avg_loss = gross_loss / len(losses) if losses else None
        expectancy = None
        if pls:
            expectancy = sum(pls) / len(pls)
        return {
            "n": len(trades),
            "net_pnl": round(sum(pls), 2),
            "win_rate": round(len(wins) / len(pls), 4) if pls else None,
            "profit_factor": round(gross_win / gross_loss, 3) if gross_loss else None,
            "avg_pnl": round(sum(pls) / len(pls), 2) if pls else None,
            "avg_r": round(sum(r_multiples) / len(r_multiples), 3) if r_multiples else None,
            "expectancy_per_trade": round(expectancy, 2) if expectancy is not None else None,
            "best": round(max(pls), 2) if pls else None,
            "worst": round(min(pls), 2) if pls else None,
            "avg_loss": round(avg_loss, 2) if avg_loss else None,
            "by_setup": _group("setup"),
            "by_instrument": _group("instrument"),
            "by_symbol": _group("symbol"),
        }

    def insights(self) -> list[str]:
        """Short knowledge-base insights derived from actual results (#44)."""
        s = self.stats()
        if s["n"] < 3:
            return []
        out = []
        for row in s.get("by_setup", [])[:3]:
            if row["n"] >= 3 and row["profit_factor"] is not None:
                verdict = "profitable" if row["net"] > 0 else "losing"
                out.append(
                    f"Setup '{row['group']}': {row['n']} trades, win rate {row['win_rate']*100:.0f}%, "
                    f"profit factor {row['profit_factor']:.2f} ({verdict})."
                )
        if s.get("avg_r") is not None:
            out.append(f"Overall average R per trade: {s['avg_r']:.2f} across {s['n']} journaled trades.")
        return out[:4]


def _json_or(text: Any, fallback: Any) -> Any:
    """Parse a JSON column, falling back when it is absent or corrupt."""
    if not isinstance(text, str) or not text:
        return fallback
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return fallback


def _to_public(row: Any) -> dict[str, Any]:
    """Rebuild a trade from its row (the record is stored whole, order intact)."""
    data = _json_or(row["doc"], {})
    if not isinstance(data, dict):
        data = {}
    out = dict(data)
    # The columns win over anything stale in the blob.
    out["id"] = row["id"]
    out["ts"] = row["ts"]
    # Partition bucket, so callers (RAG) can filter without a second query.
    try:
        out["owner_user"] = row["owner_user"]
    except (KeyError, IndexError):
        out.setdefault("owner_user", "")
    return out


_journal: TradeJournal | None = None


def trade_journal() -> TradeJournal:
    global _journal
    if _journal is None:
        _journal = TradeJournal()
    return _journal
