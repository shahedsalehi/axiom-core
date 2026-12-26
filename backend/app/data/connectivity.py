"""Active market-data connectivity monitor for the Axiom Trading Desk.

Probes the Yahoo Finance chart/quote endpoints and the Stooq CSV fallback with
individual timing and status, classifies overall reachability, and keeps both
an in-memory ring buffer and an append-only JSONL event log under
``backend/data_cache/connectivity/log.jsonl``.

State model:
  * ``ok``       - at least one Yahoo *chart* endpoint returned HTTP 200.
  * ``degraded`` - every Yahoo chart endpoint failed, but Stooq responded.
  * ``down``     - every endpoint failed (or nothing answered in time).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from pathlib import Path

from . import http_client

log = logging.getLogger("axiom.connectivity")

USER_AGENT = {"User-Agent": "Mozilla/5.0"}
TIMEOUT = 6.0
RING_SIZE = 50

DEFAULT_LOG_DIR = (
    Path(__file__).resolve().parent.parent.parent / "data_cache" / "connectivity"
)

ENDPOINTS: dict[str, dict] = {
    "query1": {
        "url": "https://query1.finance.yahoo.com/v8/finance/chart/SPY?range=1d&interval=1d",
        "kind": "yahoo",
    },
    "query2": {
        "url": "https://query2.finance.yahoo.com/v8/finance/chart/SPY?range=1d&interval=1d",
        "kind": "yahoo",
    },
    "quote": {
        "url": "https://query1.finance.yahoo.com/v7/finance/quote?symbols=SPY",
        "kind": "yahoo",
        # 401/429 here is information, not a hard failure
        "info": True,
    },
    "stooq": {
        "url": "https://stooq.com/q/d/l/?s=spy.us&i=d",
        "kind": "stooq",
    },
}

_CHART_ENDPOINTS = ("query1", "query2")


class ConnectivityMonitor:
    """Actively probes market-data endpoints and keeps status + event log."""

    def __init__(self, log_dir: Path = DEFAULT_LOG_DIR, timeout: float = TIMEOUT) -> None:
        self.log_dir = Path(log_dir)
        self.timeout = timeout
        self._lock = threading.Lock()
        self._ring: deque[dict] = deque(maxlen=RING_SIZE)
        self._last_check: float | None = None
        self._last_success: float | None = None
        self._consecutive_failures = 0
        self._state = "unknown"
        self._reachable = False
        self._latency_ms: float | None = None
        self._latency_min: float | None = None
        self._endpoints: dict = {}
        self._recovered = False
        self._probing = False
        self._load_tail()

    # ------------------------------------------------------------------ probing

    def _probe(self, url: str, show_body: bool = False) -> dict:
        """GET one URL; return {status, latency_ms, body}. Never raises.

        ``body`` carries the first 40 chars of the response where that is
        useful: non-200 responses (error text, 401/429 blobs) or the Stooq
        CSV header (proves a real download came back).
        """
        started = time.time()
        try:
            r = http_client.get(url, timeout=self.timeout, headers=USER_AGENT)
            ms = round((time.time() - started) * 1000.0, 1)
            preview = None
            if r.status_code != 200:
                preview = (r.text or "")[:40]
            elif show_body:
                preview = (r.text or "")[:40]
            return {"status": r.status_code, "latency_ms": ms, "body": preview}
        except Exception as exc:  # noqa: BLE001 - a probe must never raise
            ms = round((time.time() - started) * 1000.0, 1)
            return {"status": None, "latency_ms": ms, "body": str(exc)[:40]}

    @staticmethod
    def _summary(results: dict[str, dict]) -> str:
        """Compact one-line summary like 'query1=200(151ms) stooq=200(90ms)'."""
        parts = []
        for name, res in results.items():
            code = res["status"] if res["status"] is not None else "err"
            parts.append(f"{name}={code}({res['latency_ms']:.0f}ms)")
        return " ".join(parts)

    def ping_all(self) -> dict:
        """Probe every endpoint with individual timing/status and refresh
        state. Returns ``status()`` so it can be used directly as a result."""
        results: dict[str, dict] = {}
        for name, cfg in ENDPOINTS.items():
            results[name] = self._probe(cfg["url"], show_body=cfg.get("info") or name == "stooq")
            results[name]["kind"] = cfg["kind"]
            results[name]["info"] = bool(cfg.get("info", False))

        yahoo_chart_ok = any(results[n]["status"] == 200 for n in _CHART_ENDPOINTS)
        stooq_ok = results["stooq"]["status"] == 200
        if yahoo_chart_ok:
            state, reachable = "ok", True
        elif stooq_ok:
            state, reachable = "degraded", False
        else:
            state, reachable = "down", False

        latencies = [r["latency_ms"] for r in results.values() if r["status"] is not None]
        mean = round(sum(latencies) / len(latencies), 1) if latencies else None
        mn = round(min(latencies), 1) if latencies else None

        now = time.time()
        summary = self._summary(results)
        with self._lock:
            prev = self._state
            self._state = state
            self._reachable = reachable
            self._last_check = now
            self._latency_ms = mean
            self._latency_min = mn
            self._endpoints = {n: dict(r) for n, r in results.items()}

            recovered = False
            if reachable:
                self._last_success = now
                self._consecutive_failures = 0
                recovered = prev in ("down", "degraded")
                self._recovered = recovered
            else:
                self._consecutive_failures += 1
                self._recovered = False

            self._ring.append(
                {"ts": now, "event": "probe", "state": state, "detail": summary, "latency_ms": mean}
            )
            self._append_event(
                {"ts": now, "event": "probe", "state": state, "detail": summary, "latency_ms": mean}
            )

            if recovered:
                self._ring.append(
                    {"ts": now, "event": "recovered", "state": state, "detail": summary, "latency_ms": mean}
                )
                self._append_event(
                    {"ts": now, "event": "recovered", "state": state, "detail": summary, "latency_ms": mean}
                )
            elif prev == "ok" and state in ("down", "degraded"):
                self._ring.append(
                    {"ts": now, "event": "fetch_fail", "state": state, "detail": summary, "latency_ms": mean}
                )
                self._append_event(
                    {"ts": now, "event": "fetch_fail", "state": state, "detail": summary, "latency_ms": mean}
                )

        return self.status()

    # ------------------------------------------------------------------ access

    def throttle(self, interval: float = 30.0) -> dict:
        """Re-probe at most once every ``interval`` seconds; otherwise return
        the cached status. Cheap enough to call on every health request."""
        now = time.time()
        with self._lock:
            if self._last_check is not None and (now - self._last_check) < interval:
                return self._status_locked()
            if self._probing:
                return self._status_locked()
            self._probing = True
        try:
            self.ping_all()
        finally:
            with self._lock:
                self._probing = False
        return self.status()

    def status(self) -> dict:
        """Current monitor status. All values are JSON-safe."""
        with self._lock:
            return self._status_locked()

    def recent_events(self, n: int = 20) -> list[dict]:
        """Last ``n`` events, newest first, from the in-memory ring."""
        with self._lock:
            return [dict(e) for e in list(self._ring)[-n:][::-1]]

    def record_event(self, event: str, detail: str | None = None, latency_ms: float | None = None) -> None:
        """Log an external connectivity event (e.g. a fetch failure elsewhere).

        Exposed for future wiring so other modules can report into the same
        ring buffer + JSONL log without duplicating the file handling.
        """
        ev = {
            "ts": time.time(),
            "event": event,
            "state": self._state,
            "detail": detail,
            "latency_ms": latency_ms,
        }
        with self._lock:
            self._ring.append(ev)
            self._append_event(ev)

    # ------------------------------------------------------------------ storage

    def _append_event(self, ev: dict) -> None:
        """Append one JSON object to log.jsonl, repairing a truncated tail
        line first so the new event stays a clean, parseable line."""
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            path = self.log_dir / "log.jsonl"
            if path.exists():
                try:
                    size = path.stat().st_size
                    if size:
                        with path.open("rb") as fh:
                            fh.seek(size - 1)
                            if fh.read(1) != b"\n":
                                with path.open("ab") as afh:
                                    afh.write(b"\n")
                except OSError:
                    pass
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.warning("Could not append connectivity event: %s", exc)

    def _load_tail(self) -> None:
        """Seed the ring buffer with the most recent on-disk events, tolerating
        a truncated/corrupt tail line (append-only JSONL can be cut mid-write)."""
        path = self.log_dir / "log.jsonl"
        if not path.exists():
            return
        try:
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > 65536:
                    fh.seek(size - 65536)
                tail = fh.read().decode("utf-8", errors="replace")
        except OSError:
            return
        events = []
        for line in tail.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
        with self._lock:
            for ev in events[-RING_SIZE:]:
                self._ring.append(ev)

    def _status_locked(self) -> dict:
        return {
            "reachable": self._reachable,
            "state": self._state,
            "latency_ms": self._latency_ms,
            "latency": {"min": self._latency_min, "mean": self._latency_ms},
            "last_check": self._last_check,
            "last_success": self._last_success,
            "consecutive_failures": self._consecutive_failures,
            "endpoints": {n: dict(d) for n, d in self._endpoints.items()},
            "recovered": self._recovered,
        }


_monitor: ConnectivityMonitor | None = None
_monitor_guard = threading.Lock()


def get_monitor() -> ConnectivityMonitor:
    """Return the process-wide ConnectivityMonitor singleton (lazy init)."""
    global _monitor
    if _monitor is None:
        with _monitor_guard:
            if _monitor is None:
                _monitor = ConnectivityMonitor()
    return _monitor
