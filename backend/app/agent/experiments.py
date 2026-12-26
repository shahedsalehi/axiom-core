"""Experiment queue + persistent results store (features #48).

Every significant backtest result — the research agent's AND the user's — is
recorded so overnight testing (10s–100s of experiments) leaves a browsable,
comparable table. Every call that emits multiple configurations (parameter
sweeps, walk-forward windows, strategy compares) records one experiment per
configuration, so a single overnight session can easily produce hundreds of
rows.

Experiments carry a ``source`` tag — ``"agent"`` (the LLM analyst) vs ``"user"``
(UI backtests) — so the Experiments page and the agent's ``experiments`` tool can
filter to just one or the other.

Storage
-------
Rows live in SQLite via :mod:`app.core.db`, the app's transactional store. This
used to be a single JSON array rewritten in full on every insert; at ~3,900 rows
(97% of the 4,000 cap) that meant re-serialising ~3.2 MB per experiment
recorded, and parsing all of it for every list/filter/sort. Now the metrics are
real indexed columns and filtering happens in SQL.

A legacy ``experiments.json`` is imported once, on first use, into the
application database and recorded in ``legacy_imports`` so it never double
imports. Pass ``db_path`` to get an isolated store (tests); such a store only
imports a legacy file when ``legacy_path`` is given explicitly.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..core import db

log = logging.getLogger("axiom.agent.experiments")

DEFAULT_FILE = Path(__file__).resolve().parent.parent.parent / "data_cache" / "agent" / "experiments.json"

METRIC_TOOLS = {
    "backtest",
    "parameter_sweep",
    "train_test",
    "walk_forward",
    "portfolio_backtest",
    "strategy_compare",
    "options_backtest",
}

# The metric set is owned by the schema so a metric can never be added to a row
# without a matching column (see db.METRIC_COLUMNS).
_METRIC_KEYS = list(db.METRIC_COLUMNS)

# Guards one-time schema/legacy setup: panel runs touch stores from threads.
_INIT_LOCK = threading.Lock()


class ExperimentStore:
    """SQLite-backed experiment log.

    ``db_path`` selects the database. With no argument the store uses the
    application database (``AXIOM_DATABASE_URL``) and imports the legacy
    ``experiments.json`` once.
    """

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        legacy_path: str | Path | None = None,
        cap: int = 4000,
    ) -> None:
        self.db_path = db_path
        self.cap = cap
        if legacy_path is not None:
            self.legacy_path: Path | None = Path(legacy_path)
        else:
            self.legacy_path = DEFAULT_FILE if db_path is None else None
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
        """Import a legacy JSON array once (ledger: ``legacy_imports``)."""
        path = self.legacy_path
        if path is None or not path.exists():
            return 0
        key = f"experiments:{path}"
        if db.legacy_import_done(conn, key):
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a corrupt legacy file must not break startup
            log.warning("legacy experiment file %s is unreadable; skipping import", path)
            return 0
        records = raw if isinstance(raw, list) else []
        rows: list[dict[str, Any]] = []
        # The JSON array is newest-first, so the earliest index gets the highest
        # seq: that reproduces the original ordering for rows sharing a ts.
        total = len(records)
        for index, record in enumerate(records):
            row = _row_to_columns(record)
            if row is not None:
                row["seq"] = total - index
                rows.append(row)
        written = db.insert_many(conn, "experiments", rows)
        db.record_legacy_import(conn, key, written)
        log.info("imported %d experiment(s) from %s into SQLite", written, path)
        return written

    # --------------------------------------------------------------- writes --

    def record(
        self,
        tool: str,
        args: dict,
        result: dict,
        session_id: str = "",
        source: str = "agent",
        ts: float | None = None,
        owner: str = "",
    ) -> list[dict]:
        """Record one-or-many experiments from a tool result. Returns the rows added.

        ``ts`` overrides the timestamp (defaults to now); tests use it to
        backdate a row instead of rewriting the store by hand.
        """
        if tool not in METRIC_TOOLS or not isinstance(result, dict):
            return []
        extracted = _extract(tool, args, result)
        if not extracted:
            return []

        now = time.time() if ts is None else float(ts)
        out: list[dict] = []
        with self._open() as conn:
            columns: list[dict[str, Any]] = []
            for base in extracted:
                row = {
                    "id": str(uuid.uuid4())[:12],
                    "ts": now,
                    "session_id": session_id,
                    "source": source,
                    "tool": tool,
                    "owner_user": str(owner or ""),
                    **base,
                }
                out.append(row)
                columns.append(_row_to_columns(row) or {})
            _insert_with_seq(conn, columns)
            self._prune(conn)
        return out

    def _prune(self, conn: Any) -> None:
        """Keep only the newest ``cap`` rows (mirrors the old list slice)."""
        conn.execute(
            "DELETE FROM experiments WHERE id NOT IN ("
            "SELECT id FROM experiments ORDER BY ts DESC, seq DESC LIMIT :cap)",
            {"cap": int(self.cap)},
        )

    def delete(self, eid: str) -> bool:
        """Delete one experiment by id; True when a row was removed."""
        with self._open() as conn:
            cur = conn.execute("DELETE FROM experiments WHERE id = :id", {"id": eid})
        return cur.rowcount > 0

    def clear(self, source: str | None = None) -> int:
        """Bulk-delete experiments, optionally only one ``source`` (agent/user).

        Returns the number removed."""
        with self._open() as conn:
            if source:
                cur = conn.execute(
                    "DELETE FROM experiments WHERE source = :source", {"source": source}
                )
            else:
                cur = conn.execute("DELETE FROM experiments")
        return cur.rowcount

    # ---------------------------------------------------------------- reads --

    def list(
        self,
        symbol: str | None = None,
        strategy: str | None = None,
        source: str | None = None,
        limit: int = 200,
        from_ts: float | None = None,
        to_ts: float | None = None,
        scope: str | None = None,
    ) -> list[dict]:
        """Newest-first experiments matching the given filters.

        ``scope`` is the memory partition bucket (``owner_user``); ``None`` is an
        unscoped read (admin sweep, background tooling, auth off).
        """
        where: list[str] = []
        params: dict[str, Any] = {}
        if scope is not None:
            from ..core.accounts import owner_where

            clause, extra = owner_where(scope, "owner_user")
            if clause:
                where.append(clause)
                params.update(extra)
        if symbol:
            where.append("UPPER(symbol) = :symbol")
            params["symbol"] = symbol.upper()
        if strategy:
            where.append("strategy = :strategy")
            params["strategy"] = strategy
        if source:
            where.append("source = :source")
            params["source"] = source
        if from_ts is not None:
            where.append("ts >= :from_ts")
            params["from_ts"] = float(from_ts)
        if to_ts is not None:
            where.append("ts <= :to_ts")
            params["to_ts"] = float(to_ts)

        sql = "SELECT * FROM experiments"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ts DESC, seq DESC LIMIT :limit"
        params["limit"] = int(limit)

        with self._open() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_public(row) for row in rows]

    def get(self, eid: str) -> dict | None:
        """Fetch one experiment by id, else None."""
        with self._open() as conn:
            row = conn.execute("SELECT * FROM experiments WHERE id = :id", {"id": eid}).fetchone()
        return _row_to_public(row) if row is not None else None

    def best(
        self,
        metric: str = "sharpe",
        limit: int = 10,
        min_trades: int = 5,
        source: str | None = None,
        from_ts: float | None = None,
        to_ts: float | None = None,
        scope: str | None = None,
    ) -> list[dict]:
        """Top experiments by ``metric`` (descending), newest first on ties.

        ``min_trades`` drops thinly-traded configurations; a row with no
        ``num_trades`` recorded is treated as below the threshold.
        """
        if metric not in db.METRIC_COLUMNS:
            return []  # unknown metric: no row can carry it

        # `metric` is validated against the schema constant above, never taken
        # from user input, so interpolating the column name is safe.
        where = [f"{metric} IS NOT NULL", "num_trades IS NOT NULL", "num_trades >= :min_trades"]
        params: dict[str, Any] = {"min_trades": int(min_trades)}
        if scope is not None:
            from ..core.accounts import owner_where

            clause, extra = owner_where(scope, "owner_user")
            if clause:
                where.append(clause)
                params.update(extra)
        if source:
            where.append("source = :source")
            params["source"] = source
        if from_ts is not None:
            where.append("ts >= :from_ts")
            params["from_ts"] = float(from_ts)
        if to_ts is not None:
            where.append("ts <= :to_ts")
            params["to_ts"] = float(to_ts)
        params["limit"] = int(limit)

        sql = (
            f"SELECT * FROM experiments WHERE {' AND '.join(where)} "
            f"ORDER BY {metric} DESC, ts DESC, seq DESC LIMIT :limit"
        )
        with self._open() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_public(row) for row in rows]

    def stats(self) -> dict[str, Any]:
        """Row counts by tool/symbol/source plus the newest timestamp."""
        with self._open() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS c, MAX(ts) AS last_ts FROM experiments"
            ).fetchone()
            by_tool = {
                row["tool"]: row["c"]
                for row in conn.execute(
                    "SELECT tool, COUNT(*) AS c FROM experiments GROUP BY tool"
                )
            }
            by_symbol = {
                row["symbol"]: row["c"]
                for row in conn.execute(
                    "SELECT symbol, COUNT(*) AS c FROM experiments "
                    "WHERE symbol <> '' GROUP BY symbol"
                )
            }
            by_source = {
                row["source"]: row["c"]
                for row in conn.execute(
                    "SELECT source, COUNT(*) AS c FROM experiments GROUP BY source"
                )
            }
        return {
            "n": total["c"],
            "by_tool": by_tool,
            "by_symbol": by_symbol,
            "by_source": by_source,
            "last_ts": total["last_ts"],
        }


# `seq` breaks ties between rows sharing a timestamp. It is computed *inside*
# the INSERT rather than by a preceding SELECT: a separate SELECT opens a read
# transaction, so two concurrent writers can both read the same MAX(seq) before
# either writes and then collide (and a read-then-write upgrade can also fail
# with "database is locked"). Inline, the read and the write are one atomic
# statement that SQLite serialises on the write lock.
_SEQ_EXPR = "(SELECT COALESCE(MAX(seq), 0) FROM experiments)"


def _insert_with_seq(conn: Any, rows: list[dict[str, Any]]) -> int:
    """Insert experiment rows, assigning ``seq`` atomically. Rows written."""
    if not rows:
        return 0
    columns = [name for name in rows[0] if name != "seq"]
    names = ", ".join(["seq", *columns])
    placeholders = ", ".join([f"{_SEQ_EXPR} + :__row_offset", *(f":{c}" for c in columns)])
    statement = f"INSERT INTO experiments ({names}) VALUES ({placeholders})"
    for offset, row in enumerate(rows, start=1):
        params: dict[str, Any] = {c: row.get(c) for c in columns}
        params["__row_offset"] = offset
        conn.execute(statement, params)
    return len(rows)


def _finite_or_none(value: Any) -> float | None:
    """Coerce to a finite float, else None (JSON-safe metric storage)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return round(number, 6)


def _json_or(text: Any, fallback: Any) -> Any:
    """Parse a JSON column, falling back when it is absent or corrupt."""
    if not isinstance(text, str) or not text:
        return fallback
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return fallback


def _row_to_columns(record: Any) -> dict[str, Any] | None:
    """Map a public/legacy experiment record onto database columns."""
    if not isinstance(record, dict):
        return None
    eid = str(record.get("id") or "").strip()
    if not eid:
        return None
    metrics = record.get("metrics") if isinstance(record.get("metrics"), dict) else {}
    columns: dict[str, Any] = {
        "id": eid,
        "seq": int(record.get("seq") or 0),
        "ts": float(record.get("ts") or 0.0),
        "session_id": str(record.get("session_id") or ""),
        "source": str(record.get("source") or "agent"),
        "tool": str(record.get("tool") or ""),
        "symbol": str(record.get("symbol") or ""),
        "strategy": str(record.get("strategy") or ""),
        "strategy_params": json.dumps(record.get("strategy_params") or {}, default=str),
        "args": json.dumps(record.get("args") or {}, default=str),
        # The v8 partition bucket. It is a fixed column list, so an omitted key is
        # silently dropped from the INSERT (and on UPDATE moves the row to legacy).
        "owner_user": str(record.get("owner_user") or ""),
    }
    for name in db.METRIC_COLUMNS:
        columns[name] = _finite_or_none((metrics or {}).get(name))
    return columns


def _row_to_public(row: Any) -> dict[str, Any]:
    """Rebuild the public record shape from a database row."""
    metrics = {name: row[name] for name in db.METRIC_COLUMNS if row[name] is not None}
    return {
        "id": row["id"],
        "ts": row["ts"],
        "session_id": row["session_id"],
        "source": row["source"],
        "tool": row["tool"],
        "symbol": row["symbol"],
        "strategy": row["strategy"],
        "strategy_params": _json_or(row["strategy_params"], {}),
        "args": _json_or(row["args"], {}),
        "metrics": metrics,
        "owner_user": row["owner_user"],
    }


def _base_row(args: dict, result: dict, metrics: dict, params_override: dict | None = None) -> dict:
    sym = str(args.get("symbol") or "").upper() or (result.get("symbol") or "").upper()
    if not sym:
        sym = ",".join(args.get("symbols") or []).upper()
    return {
        "symbol": sym,
        "strategy": args.get("strategy") or result.get("strategy") or "",
        "strategy_params": params_override if params_override is not None else (args.get("strategy_params") or {}),
        "args": args,
        "metrics": _clean_metrics(metrics),
    }


def _extract(tool: str, args: dict, result: dict) -> list[dict]:
    """Extract one-or-many experiments from a tool result."""
    if tool in ("backtest", "portfolio_backtest", "options_backtest"):
        metrics = result.get("metrics") if isinstance(result.get("metrics"), dict) else None
        return [_base_row(args, result, metrics)] if metrics else []

    if tool == "parameter_sweep":
        # one experiment per swept value -> many rows from a single call
        table = result.get("table") or []
        param_key = result.get("param")
        rows = []
        for r in table:
            if not isinstance(r, dict):
                continue
            metrics = {k: r.get(k) for k in _METRIC_KEYS}
            if not any(v is not None for v in metrics.values()):
                continue
            params = dict(args.get("strategy_params") or {})
            if param_key and r.get(param_key) is not None:
                params[param_key] = r[param_key]
            rows.append(_base_row(args, result, metrics, params))
        return rows

    if tool == "walk_forward":
        rows = []
        for w in (result.get("windows") or []):
            m = w.get("metric") if isinstance(w.get("metric"), dict) else None
            if not m:
                continue
            base = _base_row(args, result, m)
            base["args"] = {**args, "window_start": w.get("start"), "window_end": w.get("end")}
            rows.append(base)
        return rows

    if tool == "train_test":
        metrics = result.get("test_metrics") if isinstance(result.get("test_metrics"), dict) else None
        if not metrics:
            return []
        params = dict(args.get("strategy_params") or {})
        if result.get("param_key") and result.get("best_value") is not None:
            params[result["param_key"]] = result["best_value"]
        return [_base_row(args, result, metrics, params)]

    if tool == "strategy_compare":
        rows = []
        for r in (result.get("rows") or []):
            if not isinstance(r, dict):
                continue
            metrics = {k: r.get(k) for k in _METRIC_KEYS}
            if not any(v is not None for v in metrics.values()):
                continue
            base = _base_row(
                {**args, "symbol": r.get("symbol"), "strategy": r.get("strategy")},
                result,
                metrics,
            )
            rows.append(base)
        return rows

    return []


def _clean_metrics(metrics: dict) -> dict[str, Any]:
    out = {}
    for k, v in metrics.items():
        if k not in _METRIC_KEYS:
            continue
        cleaned = _finite_or_none(v)
        if cleaned is not None:
            out[k] = cleaned
    return out


_experiments: ExperimentStore | None = None


def experiment_store() -> ExperimentStore:
    global _experiments
    if _experiments is None:
        _experiments = ExperimentStore()
    return _experiments
