"""A bounded in-memory log ring, readable over HTTP.

Why this exists: a background research run that crashes writes its traceback to
stderr, and nothing else. In a terminal that scrolls away; in a container nobody reads
it; over the API it does not exist at all. So "why did the 07:00 brief fail?" had no
answer beyond a one-line session event — which is precisely the question the agent is
supposed to be able to answer (P3 ``diagnose_run``).

Design constraints, each of which is a decision:

**Bounded.** ``deque(maxlen=N)``, default 2000 lines (~1 MB at typical widths). An
unbounded buffer is a slow leak that only shows up after a week of uptime.

**Never in the write path.** The handler appends and returns. Any formatting failure is
swallowed by ``handleError``; logging must not be able to break a run.

**Redacted.** Log lines are the one place a provider error body arrives verbatim, and a
provider that echoes an API key in an error message would otherwise publish it to
``GET /api/system/logs``. Every message and traceback goes through
``redact.redact_text`` (the same module the audit ledger uses).

**Opt-out.** ``AXIOM_LOG_RING=0`` skips installation entirely, for a deployment that
would rather ship logs to a collector.

**Not a replacement for a real log sink.** This is a debugging aid for a single-process
self-hosted app, which is exactly what Axiom is.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from typing import Any

from .redact import redact_text

ENV_FLAG = "AXIOM_LOG_RING"
DEFAULT_CAPACITY = 2000
#: Longest single message kept. A traceback is kept whole up to this; past it the head
#: and tail survive, because that is where the exception type and the code frame are.
MAX_MESSAGE_CHARS = 8000

_LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40, "critical": 50}

_ring: deque[dict[str, Any]] = deque(maxlen=DEFAULT_CAPACITY)
_lock = threading.Lock()
_handler: logging.Handler | None = None


def enabled() -> bool:
    """Whether the ring is enabled (default yes). Read at call time, never cached."""
    raw = (os.environ.get(ENV_FLAG) or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def level_number(level: str | int | None) -> int:
    """Parse ``debug|info|warning|error|critical`` (or a number); 0 = everything."""
    if level is None or level == "":
        return 0
    if isinstance(level, int):
        return max(0, level)
    text = str(level).strip().lower()
    if text in _LEVELS:
        return _LEVELS[text]
    try:
        return max(0, int(text))
    except ValueError:
        return 0


def _trim(text: str) -> str:
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    head = MAX_MESSAGE_CHARS * 2 // 3
    tail = MAX_MESSAGE_CHARS - head - len("…[truncated]…")
    return text[:head] + "…[truncated]…" + text[-tail:]


class RingHandler(logging.Handler):
    """Append records to the module ring, redacted and bounded."""

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102 - Handler API
        try:
            message = record.getMessage()
            exc = ""
            if record.exc_info and record.exc_info[0] is not None:
                # `formatException` lives on the Formatter, not on the Handler.
                formatter = self.formatter or logging.Formatter()
                exc = formatter.formatException(record.exc_info)
            entry = {
                "ts": float(record.created or time.time()),
                "level": record.levelname.lower(),
                "levelno": int(record.levelno),
                "logger": record.name,
                "message": _trim(redact_text(message)),
                "exc": _trim(redact_text(exc)),
            }
            with _lock:
                _ring.append(entry)
        except Exception:  # noqa: BLE001 - a logging handler must never raise
            self.handleError(record)


def install(capacity: int = DEFAULT_CAPACITY, level: int = logging.INFO) -> RingHandler | None:
    """Attach the handler to the root logger once. Returns it, or None if disabled."""
    global _handler
    if not enabled():
        return None
    with _lock:
        if _handler is not None:
            return _handler
        if _ring.maxlen != capacity:
            _ring.__init__(maxlen=capacity)  # type: ignore[misc] - deque(maxlen=)
        handler = RingHandler()
        handler.setLevel(level)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logging.getLogger().addHandler(handler)
        _handler = handler
        return handler


def install_if_enabled() -> RingHandler | None:
    """Convenience for ``main``: install at the app's configured level."""
    return install() if enabled() else None


def uninstall() -> None:
    """Detach the handler (tests). The buffered lines are kept until :func:`clear`."""
    global _handler
    with _lock:
        if _handler is not None:
            try:
                logging.getLogger().removeHandler(_handler)
            except Exception:  # noqa: BLE001
                pass
            _handler = None


def clear() -> None:
    with _lock:
        _ring.clear()


def size() -> int:
    with _lock:
        return len(_ring)


def entries(
    n: int = 200,
    *,
    level: str | int | None = None,
    logger: str = "",
    q: str = "",
) -> list[dict[str, Any]]:
    """Newest-last slice of the ring, filtered.

    ``n`` is clamped to the ring's capacity. ``level`` is a minimum (``warning`` means
    warning and worse). ``logger`` is a prefix match (``axiom.agent`` catches its
    children). ``q`` is a case-insensitive substring over message and traceback.
    """
    try:
        want = int(n)
    except (TypeError, ValueError):
        want = 200
    want = max(1, min(want, DEFAULT_CAPACITY))
    minimum = level_number(level)
    prefix = str(logger or "").strip()
    needle = str(q or "").strip().lower()

    with _lock:
        snapshot = list(_ring)

    out: list[dict[str, Any]] = []
    for entry in snapshot:
        if entry["levelno"] < minimum:
            continue
        if prefix and not str(entry["logger"]).startswith(prefix):
            continue
        if needle and needle not in (entry["message"] + "\n" + entry["exc"]).lower():
            continue
        out.append(entry)
    return out[-want:]


def stats() -> dict[str, Any]:
    """Cheap status for ``/api/system/health`` and the UI."""
    with _lock:
        count = len(_ring)
        capacity = _ring.maxlen or 0
        last = _ring[-1]["ts"] if _ring else 0.0
    return {
        "enabled": enabled(),
        "installed": _handler is not None,
        "count": count,
        "capacity": capacity,
        "last_ts": last,
    }


__all__ = [
    "DEFAULT_CAPACITY",
    "ENV_FLAG",
    "MAX_MESSAGE_CHARS",
    "RingHandler",
    "clear",
    "enabled",
    "entries",
    "install",
    "install_if_enabled",
    "level_number",
    "size",
    "stats",
    "uninstall",
]
