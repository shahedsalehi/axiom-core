"""Per-call telemetry for the market-data providers (Yahoo, stooq).

Why this exists
---------------
The connectivity monitor answers *"is the internet there right now?"* by probing a few
fixed URLs. That is not the question an operator asks when a symbol will not backtest.
The real questions are per provider and per call:

* which provider served this symbol, and when did it last succeed?
* was a failure a **rate limit** (429 / "too many requests") or a bad symbol?
* how many rows came back, how long did it take, and which error class was it?
* how often is stooq being used because Yahoo failed?

Yahoo is reached through `yfinance`, which does **not** pass through
`app/data/http_client.py` — so those calls are invisible in the HTTP audit ledger. stooq
does go through the seam, but the ledger records the URL, not the symbol or the fact that
it was a fallback. This module is the missing layer: every data call is appended here with
the fields above, and the aggregates are read by ``GET /api/data/providers``.

Rules
-----
* **Append-only.** Rows are never updated; retention trims the oldest.
* **Fail-soft.** A telemetry write must never fail a fetch, exactly like the audit ledger.
* **Bounded.** A 30-day retention window keeps the table small; a fetch fan-out of a few
  hundred symbols a day is a few thousand rows.
* **One row per attempt**, on both paths: a rate-limited attempt and its retry are two
  rows, which is what makes "we retried 3 times and then fell back" visible.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..core import db
from ..core.redact import redact_text

log = logging.getLogger("axiom.data.telemetry")

#: Rows older than this are pruned opportunistically (once an hour).
KEEP_DAYS = 30
_PRUNE_EVERY_SECONDS = 3600.0
#: How many recent durations the summary samples for p95 (keeps the query bounded).
_P95_SAMPLE = 500

#: Substrings that mean "slow down", checked case-insensitively in the error text.
_RATE_LIMIT_MARKERS = (
    "429",
    "too many requests",
    "rate limit",
    "ratelimit",
    "rate-limited",
    "retry later",
    "please slow down",
)

_lock = threading.Lock()
_ready_targets: set[str] = set()
_last_prune = 0.0
_singleton: "FetchLog | None" = None


def looks_rate_limited(status: int | None, text: str = "") -> bool:
    """True when a response/exception is a provider asking us to back off.

    ``yfinance`` raises a ``YFRateLimitError`` whose message contains the words
    "rate limit"; stooq answers HTTP 429. Both must be distinguishable from a bad
    symbol, because the fixes are opposite (wait versus fix the ticker).
    """
    if status == 429:
        return True
    body = (text or "").lower()
    return any(marker in body for marker in _RATE_LIMIT_MARKERS)


def classify_error(exc: BaseException | str | None) -> str:
    """A short, stable error class for grouping (never the full message)."""
    if exc is None:
        return ""
    name = type(exc).__name__ if isinstance(exc, BaseException) else ""
    text = str(exc or "").lower()
    if name:
        lowered = name.lower()
        if "ratelimit" in lowered or "rate_limit" in lowered:
            return "rate_limit"
        if "timeout" in lowered or "timeout" in text:
            return "timeout"
        if "connection" in lowered:
            return "connection"
        if "json" in lowered:
            return "bad_response"
    if "timeout" in text:
        return "timeout"
    if "no data" in text or "no daily rows" in text or "no usable" in text:
        return "no_data"
    if "non-csv" in text:
        return "bot_check"
    if looks_rate_limited(None, text):
        return "rate_limit"
    return name or "error"


class FetchLog:
    """The append-only record of market-data calls. Safe to call from any thread."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else None

    # ------------------------------------------------------------- plumbing --

    @contextmanager
    def _open(self) -> Iterator[Any]:
        # Key the readiness cache on the *resolved* path, not on "<app>": the test suite
        # points AXIOM_DATABASE_URL at a fresh tmp database per test, and a bool flag
        # would mark the schema ready for one of them and skip it for the next.
        target = db.database_target(self.db_path).describe()
        if target not in _ready_targets:
            with _lock:
                if target not in _ready_targets:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                    _ready_targets.add(target)
        with db.connect(self.db_path) as conn:
            yield conn

    # ---------------------------------------------------------------- writes --

    def record(
        self,
        *,
        provider: str,
        operation: str,
        symbol: str = "",
        ok: bool,
        status: int | None = None,
        rows: int = 0,
        duration_ms: float | None = None,
        error: str = "",
        error_class: str = "",
        rate_limited: bool = False,
    ) -> None:
        """Append one attempt. Never raises: a data call must not fail on telemetry."""
        try:
            _prune_if_due(self)
            with self._open() as conn:
                conn.execute(
                    """
                    INSERT INTO data_fetch_log
                        (seq, ts, provider, operation, symbol, ok, status, rows,
                         duration_ms, error_class, error, rate_limited)
                    VALUES
                        ((SELECT COALESCE(MAX(seq), 0) + 1 FROM data_fetch_log),
                         :ts, :provider, :operation, :symbol, :ok, :status, :rows,
                         :duration_ms, :error_class, :error, :rate_limited)
                    """,
                    {
                        "ts": time.time(),
                        "provider": str(provider or "")[:40],
                        "operation": str(operation or "")[:40],
                        "symbol": str(symbol or "")[:40],
                        "ok": 1 if ok else 0,
                        "status": int(status) if status is not None else None,
                        "rows": int(rows or 0),
                        "duration_ms": float(duration_ms) if duration_ms is not None else None,
                        "error_class": str(error_class or "")[:40],
                        # A provider failure string can contain the request URL and
                        # the URL can contain the key. Scrub at the single writer,
                        # so every caller is covered even if it forgot.
                        "error": redact_text(str(error or ""))[:300],
                        "rate_limited": 1 if rate_limited else 0,
                    },
                )
        except Exception as exc:  # noqa: BLE001 - telemetry must never cost a fetch
            log.debug("could not record data fetch (%s/%s): %s", provider, symbol, exc)

    # ---------------------------------------------------------------- reads --

    def recent(
        self,
        limit: int = 100,
        *,
        provider: str = "",
        symbol: str = "",
        failures_only: bool = False,
    ) -> list[dict]:
        """The newest rows first. Returns ``[]`` rather than raising."""
        clauses = []
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 1000))}
        if provider:
            clauses.append("provider = :provider")
            params["provider"] = provider
        if symbol:
            clauses.append("symbol = :symbol")
            params["symbol"] = symbol
        if failures_only:
            clauses.append("ok = 0")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        try:
            with self._open() as conn:
                rows = conn.execute(
                    f"""
                    SELECT seq, ts, provider, operation, symbol, ok, status, rows,
                           duration_ms, error_class, error, rate_limited
                    FROM data_fetch_log{where}
                    ORDER BY seq DESC
                    LIMIT :limit
                    """,
                    params,
                ).fetchall()
            return [_row_dict(row) for row in rows]
        except Exception as exc:  # noqa: BLE001
            log.debug("could not read data fetch log: %s", exc)
            return []

    def summary(self, hours: float = 24.0) -> dict:
        """Per-provider health over a window, plus a cache-coverage count.

        Percentiles come from at most :data:`_P95_SAMPLE` recent durations per provider,
        so the query stays bounded on a busy instance. ``last_error`` is the newest
        failure, which is usually the one an operator wants to read.
        """
        since = time.time() - max(0.1, float(hours)) * 3600.0
        out: dict[str, Any] = {"since": since, "hours": float(hours), "providers": []}
        try:
            with self._open() as conn:
                providers = [
                    str(row["provider"])
                    for row in conn.execute(
                        "SELECT DISTINCT provider FROM data_fetch_log WHERE ts >= :since",
                        {"since": since},
                    )
                ]
                for provider in providers:
                    agg = conn.execute(
                        """
                        SELECT COUNT(*) AS calls,
                               SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END) AS ok_calls,
                               SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END) AS failed,
                               SUM(CASE WHEN rate_limited = 1 THEN 1 ELSE 0 END) AS rate_limited,
                               SUM(rows) AS rows,
                               AVG(duration_ms) AS avg_ms,
                               MAX(CASE WHEN ok = 1 THEN ts END) AS last_ok,
                               MAX(ts) AS last_call
                        FROM data_fetch_log
                        WHERE provider = :provider AND ts >= :since
                        """,
                        {"provider": provider, "since": since},
                    ).fetchone()
                    durations = [
                        float(row["duration_ms"])
                        for row in conn.execute(
                            """
                            SELECT duration_ms FROM data_fetch_log
                            WHERE provider = :provider AND ts >= :since
                                  AND duration_ms IS NOT NULL
                            ORDER BY seq DESC LIMIT :n
                            """,
                            {"provider": provider, "since": since, "n": _P95_SAMPLE},
                        )
                    ]
                    last_error = conn.execute(
                        """
                        SELECT ts, symbol, error, error_class, status, rate_limited
                        FROM data_fetch_log
                        WHERE provider = :provider AND ok = 0 AND ts >= :since
                        ORDER BY seq DESC LIMIT 1
                        """,
                        {"provider": provider, "since": since},
                    ).fetchone()
                    out["providers"].append(
                        {
                            "provider": provider,
                            "calls": int(agg["calls"] or 0),
                            "ok": int(agg["ok_calls"] or 0),
                            "failed": int(agg["failed"] or 0),
                            "rate_limited": int(agg["rate_limited"] or 0),
                            "rows": int(agg["rows"] or 0),
                            "avg_ms": _round(agg["avg_ms"]),
                            "p95_ms": _percentile(durations, 0.95),
                            "last_ok": agg["last_ok"],
                            "last_call": agg["last_call"],
                            "last_error": _row_dict(last_error) if last_error else None,
                        }
                    )
        except Exception as exc:  # noqa: BLE001
            log.debug("could not summarise data fetch log: %s", exc)
        return out


def _row_dict(row: Any) -> dict:
    d = dict(row)
    for key in ("ok", "rate_limited"):
        if key in d:
            d[key] = bool(d[key])
    return d


def _round(value: Any) -> float | None:
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return None


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return round(ordered[index], 1)


def _prune_if_due(store: FetchLog) -> None:
    global _last_prune
    now = time.time()
    if now - _last_prune < _PRUNE_EVERY_SECONDS:
        return
    with _lock:
        if now - _last_prune < _PRUNE_EVERY_SECONDS:
            return
    try:
        cutoff = now - KEEP_DAYS * 86400.0
        with store._open() as conn:  # noqa: SLF001 - the prune is part of this module
            conn.execute("DELETE FROM data_fetch_log WHERE ts < :cutoff", {"cutoff": cutoff})
        # Only advance the clock after a successful prune: advancing first meant a
        # locked database suppressed the next attempt for another hour.
        with _lock:
            _last_prune = now
    except Exception as exc:  # noqa: BLE001
        log.debug("could not prune data fetch log: %s", exc)


def fetch_log() -> FetchLog:
    """The process-wide log, resolved against the application database at call time."""
    global _singleton
    if _singleton is None:
        with _lock:
            if _singleton is None:
                _singleton = FetchLog()
    return _singleton


def reset() -> None:
    """Drop the singleton and the schema cache (tests, and a database switch)."""
    global _singleton, _last_prune
    with _lock:
        _singleton = None
        _last_prune = 0.0
        _ready_targets.clear()


__all__ = [
    "KEEP_DAYS",
    "FetchLog",
    "classify_error",
    "fetch_log",
    "looks_rate_limited",
    "reset",
]
