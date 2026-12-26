"""In-process synchronous event bus (task W1-A).

A tiny pub/sub hub for decoupling components: anything can ``subscribe`` to an
event type (a plain string) and anything can ``publish`` one. Handlers run
synchronously on the publishing thread, in subscription order; handler
exceptions are logged and isolated so one bad handler never prevents the
others from running (its result slot becomes ``None``).

Deliberately minimal extras:
    - ``subscribe(event_type, handler, once=False)`` returns an idempotent
      unsubscribe callable.
    - Subscribing to the wildcard ``"*"`` receives every event.
    - Every publish appends one JSON replay line
      ``{"ts": iso8601, "event": ..., "payload": ...}`` to the file named by
      env var ``AXIOM_EVENT_LOG`` (default ``<repo>/data_cache/events/
      bus_log.jsonl``). Journal writes are best-effort: they never break
      publishing.

Usage:
    from app.core.events import bus
    off = bus.subscribe("trade.filled", lambda p: print(p["symbol"]))
    bus.publish("trade.filled", {"symbol": "AAPL"})
    off()
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.config import load_settings

log = logging.getLogger("axiom.core.events")

WILDCARD = "*"
DEFAULT_LOG_PATH = Path(__file__).resolve().parents[3] / "data_cache" / "events" / "bus_log.jsonl"

Handler = Callable[[dict[str, Any]], Any]
Unsubscribe = Callable[[], None]


def _journal_path() -> Path:
    """Resolve the replay-journal file path (env var wins over the default)."""
    # Fresh settings snapshot so AXIOM_EVENT_LOG overrides apply immediately.
    return Path(load_settings().event_log or DEFAULT_LOG_PATH)


@dataclass
class _Subscription:
    """Internal bookkeeping for one registered handler."""

    handler: Handler
    once: bool = False


class EventBus:
    """Synchronous in-process pub/sub with wildcard support and a replay journal."""

    def __init__(self) -> None:
        self._subs: dict[str, list[_Subscription]] = {}
        self._lock = threading.Lock()
        self._journal_lock = threading.Lock()

    def subscribe(self, event_type: str, handler: Handler, *, once: bool = False) -> Unsubscribe:
        """Register ``handler`` for ``event_type``; returns an unsubscribe callable."""
        sub = _Subscription(handler=handler, once=once)
        with self._lock:
            self._subs.setdefault(event_type, []).append(sub)

        def unsubscribe() -> None:
            with self._lock:
                remaining = [s for s in self._subs.get(event_type, []) if s is not sub]
                if remaining:
                    self._subs[event_type] = remaining
                else:
                    self._subs.pop(event_type, None)

        return unsubscribe

    def publish(self, event_type: str, payload: dict[str, Any]) -> list[Any]:
        """Dispatch ``payload`` to exact + wildcard handlers; returns their results.

        Results appear in dispatch order (exact subscribers first, then
        wildcard subscribers). A handler that raises yields a ``None`` entry
        instead of aborting the loop.
        """
        with self._lock:
            exact = list(self._subs.get(event_type, ()))
            wildcard = [] if event_type == WILDCARD else list(self._subs.get(WILDCARD, ()))
            batch = exact + wildcard
            fired_once = {id(s): s for s in batch if s.once}
            if fired_once:
                once_ids = set(fired_once)
                for etype, subs in list(self._subs.items()):
                    remaining = [s for s in subs if id(s) not in once_ids]
                    if remaining:
                        self._subs[etype] = remaining
                    else:
                        del self._subs[etype]

        self._append_journal(event_type, payload)

        results: list[Any] = []
        for sub in batch:
            try:
                results.append(sub.handler(payload))
            except Exception:  # noqa: BLE001
                log.exception("Event handler failed for '%s'", event_type)
                results.append(None)
        return results

    def clear(self) -> None:
        """Drop every subscription (wildcard included); the journal is kept."""
        with self._lock:
            self._subs.clear()

    def _append_journal(self, event_type: str, payload: dict[str, Any]) -> None:
        """Best-effort one-line JSON replay entry; never raises."""
        try:
            path = _journal_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": event_type,
                "payload": payload,
            }
            line = json.dumps(record, ensure_ascii=False, default=str)
            with self._journal_lock, path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:  # noqa: BLE001
            log.exception("Failed to append event journal line for '%s'", event_type)


bus = EventBus()
