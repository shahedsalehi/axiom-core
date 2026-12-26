"""Persistent event-history store for the calendar (feature #23 extension).

Accumulates every event the calendar has ever returned so users can look back
at recent events after they leave the forward window. Storage: a single JSON
file under backend/data_cache/ (gitignored), atomically written.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
from pathlib import Path

log = logging.getLogger("axiom.events")

HISTORY_PATH = Path(__file__).resolve().parent.parent / "data_cache" / "event_history.json"

MAX_HISTORY_DAYS = 365
MAX_HISTORY_EVENTS = 2000


def event_key(ev: dict) -> tuple:
    return (str(ev.get("date", "")), str(ev.get("type", "")), str(ev.get("symbol") or ""), str(ev.get("name", "")))


def load_history(path: Path | None = None) -> list[dict]:
    target = Path(path) if path is not None else HISTORY_PATH
    if not target.exists():
        return []
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            log.warning("events: history file wrong shape (not dict): %s", target)
            return []
        evs = data.get("events")
        if not isinstance(evs, list):
            log.warning("events: history file wrong shape (events not list): %s", target)
            return []
        # Return only dict entries, ensure native types
        return [e for e in evs if isinstance(e, dict)]
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        log.warning("events: history load failed (%s): %s", target, exc)
        return []
    except Exception as exc:  # noqa: BLE001
        log.warning("events: history load failed (%s): %s", target, exc)
        return []


def merge_events(existing: list[dict], incoming: list[dict]) -> list[dict]:
    by_key: dict[tuple, dict] = {}
    for ev in existing or []:
        if not isinstance(ev, dict):
            continue
        try:
            k = event_key(ev)
        except Exception:  # noqa: BLE001
            continue
        by_key[k] = ev
    for ev in incoming or []:
        if not isinstance(ev, dict):
            continue
        try:
            k = event_key(ev)
        except Exception:  # noqa: BLE001
            continue
        by_key[k] = ev  # incoming wins

    merged = list(by_key.values())

    # Trim: drop events older than MAX_HISTORY_DAYS
    try:
        today = _dt.datetime.now(_dt.timezone.utc).date()
    except Exception:  # noqa: BLE001
        today = _dt.date.today()
    cutoff = today - _dt.timedelta(days=MAX_HISTORY_DAYS)
    trimmed: list[dict] = []
    for ev in merged:
        ds = str(ev.get("date") or "")
        try:
            d = _dt.date.fromisoformat(ds)
        except (TypeError, ValueError):
            # keep events with unparsable dates (cannot determine age)
            trimmed.append(ev)
            continue
        if d >= cutoff:
            trimmed.append(ev)

    # Cap total entries at MAX_HISTORY_EVENTS keeping NEWEST dates first
    if len(trimmed) > MAX_HISTORY_EVENTS:
        # Sort descending by date to find newest
        def _sort_key_desc(e: dict):
            return (e.get("date", ""), e.get("type", ""), e.get("symbol") or "")

        trimmed.sort(key=_sort_key_desc, reverse=True)
        trimmed = trimmed[:MAX_HISTORY_EVENTS]

    # Return sorted ascending by (date, type, symbol)
    trimmed.sort(key=lambda e: (e.get("date", ""), e.get("type", ""), e.get("symbol") or ""))
    return trimmed


def save_history(events: list[dict], path: Path | None = None) -> bool:
    target = Path(path) if path is not None else HISTORY_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {"events": events, "updated_at": _dt.datetime.now(_dt.timezone.utc).isoformat()}
        # JSON-safe serialization: handle dates already iso strings; ensure native types
        data = json.dumps(payload, ensure_ascii=False, indent=2)
        tmp = target.with_suffix(".tmp")
        # Write to tmp file then atomically replace
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except Exception:  # noqa: BLE001
                pass
        os.replace(tmp, target)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("events: history save failed (%s): %s", target, exc)
        return False


def record_and_merge(incoming: list[dict], path: Path | None = None) -> list[dict]:
    existing = load_history(path)
    merged = merge_events(existing, incoming or [])
    # Always attempt to save; even if save fails we still return merged
    try:
        save_history(merged, path)
    except Exception as exc:  # noqa: BLE001
        log.warning("events: history record_and_merge save failed: %s", exc)
    return merged
