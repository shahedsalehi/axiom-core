"""Schedule arithmetic: the one place a cadence becomes a timestamp.

Supported schedules:

``once``      an ISO-8601 instant (``2026-10-21T07:00:00``). Fires once, then disables.
``interval``  ``30s`` / ``15m`` / ``6h`` / ``1d``. Anchored to the previous run, so a
              6-hourly job does not drift because a tick was busy.
``cron``      five fields (``0 7 * * 1-5``), interpreted in the job's IANA timezone.
``market_close`` an offset from a NYSE core close (``week_end+30m``).

Why ``croniter``: five-field cron with DST is exactly the sort of thing that looks like
sixty lines and turns out to be wrong twice a year. It is a small, BSD-licensed, pure-Python
dependency, pinned in ``pyproject.toml``. Interval and one-shot schedules keep working if the
import is ever unavailable — :func:`next_after` falls back with a clear error only for cron.
"""

from __future__ import annotations

import math
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..data.market_hours import EASTERN, is_session_date, session_close_time

try:  # pragma: no cover - exercised by the fallback test
    from croniter import croniter as _croniter
except Exception:  # noqa: BLE001 - a missing optional dep degrades cron only
    _croniter = None

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - Python without tzdata
    ZoneInfo = None  # type: ignore[assignment]

SCHEDULE_KINDS = ("once", "interval", "cron", "market_close")
_CLOSE_RE = re.compile(r"^(session|earlier_sessions|week_end)\+([1-9][0-9]{0,2})m$")
_CLOSE_DAYS = {
    "session": "each trading session",
    "earlier_sessions": "each session before the week's last session",
    "week_end": "the week's last trading session",
}
_INTERVAL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|m|h|d|w)\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86_400, "w": 604_800}
#: A cron expression with more or fewer than five fields is a different (and unsupported)
#: dialect; say so rather than letting croniter guess.
_CRON_FIELDS = 5


class ScheduleError(ValueError):
    """A cadence that cannot be interpreted."""


def parse_interval(text: str) -> float:
    """``'6h'`` -> 21600.0. Also accepts a bare number of seconds, for API convenience."""
    raw = str(text or "").strip()
    match = _INTERVAL_RE.match(raw)
    if match:
        value = float(match.group(1))
        seconds = value * _UNIT_SECONDS[match.group(2).lower()]
        if seconds < 1:
            raise ScheduleError("an interval must be at least 1 second")
        return seconds
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        raise ScheduleError(
            f"cannot read interval {text!r}; use a number plus s/m/h/d/w (e.g. '6h')"
        ) from None
    if seconds < 1:
        raise ScheduleError("an interval must be at least 1 second")
    return seconds


def normalise_interval(text: str) -> str:
    """Store the parsed duration back as a compact string (``21600`` -> ``'6h'``).

    Hours are preferred up to two days, because "every 24h" reads better than "every 1d"
    for a daily brief; beyond that, days and weeks are the useful unit.
    """
    seconds = int(parse_interval(text))
    if seconds % 604_800 == 0 and seconds >= 604_800:
        return f"{seconds // 604_800}w"
    if seconds % 86_400 == 0 and seconds >= 2 * 86_400:
        return f"{seconds // 86_400}d"
    for unit, size in (("h", 3600), ("m", 60)):
        if seconds % size == 0 and seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def validate_cron(expr: str) -> str:
    """Normalise and validate a five-field expression."""
    text = " ".join(str(expr or "").split())
    if len(text.split(" ")) != _CRON_FIELDS:
        raise ScheduleError(
            "a cron expression needs 5 fields (minute hour day-of-month month day-of-week), "
            f"got {len(text.split(' '))}: {expr!r}"
        )
    if _croniter is None:
        raise ScheduleError(
            "cron schedules need the 'croniter' package, which is not installed; "
            "use an interval schedule instead"
        )
    try:
        _croniter(text, datetime.now())
    except Exception as exc:  # noqa: BLE001 - croniter raises several types
        raise ScheduleError(f"invalid cron expression {expr!r}: {exc}") from None
    return text


def parse_once(expr: str) -> float:
    """An ISO-8601 instant (with or without a zone) to epoch seconds."""
    raw = str(expr or "").strip()
    if not raw:
        raise ScheduleError("a one-shot schedule needs a date/time")
    try:
        value = float(raw)
        if value > 10_000_000_000:  # milliseconds
            value /= 1000.0
        return value
    except (TypeError, ValueError):
        pass
    text = raw.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise ScheduleError(
            f"cannot read {raw!r}; use ISO-8601, e.g. 2026-10-21T07:00:00"
        ) from None
    if dt.tzinfo is None:
        dt = dt.astimezone()  # interpret a naive time in the host's local zone
    return dt.timestamp()


def validate(schedule_kind: str, expr: str, tz: str = "") -> str:
    """Validate a schedule and return the normalised expression."""
    kind = str(schedule_kind or "").strip().lower()
    if kind not in SCHEDULE_KINDS:
        raise ScheduleError(f"schedule_kind must be one of {', '.join(SCHEDULE_KINDS)}")
    if kind == "interval":
        return normalise_interval(expr)
    if kind == "cron":
        _zone(tz)  # raises on an unknown zone before we store it
        return validate_cron(expr)
    if kind == "market_close":
        if tz and tz != EASTERN.key:
            raise ScheduleError(f"market_close uses the NYSE timezone {EASTERN.key}")
        days, minutes = _close_schedule(expr)
        return f"{days}+{minutes}m"
    # one-shot: store the ISO form so the row is readable
    epoch = parse_once(expr)
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _zone(tz: str):
    """The tzinfo for ``tz``: ``None`` means the host's local zone."""
    name = str(tz or "").strip()
    if not name:
        return None
    if ZoneInfo is None:
        raise ScheduleError("timezone support is unavailable in this Python build")
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - ZoneInfo raises KeyError/ValueError
        raise ScheduleError(f"unknown timezone {name!r}; use an IANA name like Europe/London") from None


def _close_schedule(expr: str) -> tuple[str, int]:
    match = _CLOSE_RE.fullmatch(str(expr or "").strip().lower())
    if not match or int(match[2]) > 180:
        raise ScheduleError("use session+30m, earlier_sessions+30m, or week_end+30m with a delay of 1–180 minutes")
    return match[1], int(match[2])


def _next_market_close(expr: str, now: float) -> float:
    days, minutes = _close_schedule(expr)
    day = datetime.fromtimestamp(now, EASTERN).date()
    while True:
        if is_session_date(day):
            due = datetime.combine(day, session_close_time(day), EASTERN) + timedelta(minutes=minutes)
            if due.timestamp() > now:
                week_end = not any(is_session_date(day + timedelta(days=offset)) for offset in range(1, 5 - day.weekday()))
                if days == "session" or week_end == (days == "week_end"):
                    return due.timestamp()
        day += timedelta(days=1)


def next_after(
    schedule_kind: str,
    expr: str,
    tz: str = "",
    *,
    last_run: float = 0.0,
    now: float | None = None,
) -> float:
    """The next epoch second this cadence should fire after ``now``.

    ``last_run`` anchors an interval so it does not drift; a job that has never run starts
    one interval from *now* (nobody wants "every 6h" to fire immediately on creation).
    """
    now = float(now if now is not None else time.time())
    kind = str(schedule_kind or "").strip().lower()
    if kind == "once":
        return parse_once(expr)
    if kind == "interval":
        step = parse_interval(expr)
        anchor = float(last_run or 0.0)
        if anchor <= 0:
            return now + step
        if anchor + step > now:
            return anchor + step
        # Missed windows: the NEXT one strictly in the future, not one per missed step.
        steps = math.floor((now - anchor) / step) + 1
        return anchor + steps * step
    if kind == "cron":
        if _croniter is None:
            raise ScheduleError("cron schedules need the 'croniter' package")
        text = validate_cron(expr)
        zone = _zone(tz)
        if zone is None:
            base = datetime.fromtimestamp(now)  # naive local, matching the host clock
            nxt = _croniter(text, base).get_next(datetime)
            return nxt.timestamp()
        base = datetime.fromtimestamp(now, tz=zone)
        nxt = _croniter(text, base).get_next(datetime)
        return nxt.timestamp()
    if kind == "market_close":
        return _next_market_close(validate(kind, expr, tz), now)
    raise ScheduleError(f"unknown schedule kind {schedule_kind!r}")


def describe(schedule_kind: str, expr: str, tz: str = "") -> str:
    """A short human description for the Jobs page and the API."""
    kind = str(schedule_kind or "").lower()
    if kind == "interval":
        return f"every {expr}"
    if kind == "cron":
        where = f" ({tz})" if tz else ""
        return f"cron {expr}{where}"
    if kind == "market_close":
        days, minutes = _close_schedule(expr)
        return f"{minutes} min after NYSE close on {_CLOSE_DAYS[days]}"
    return f"once at {expr}"


def iso(ts: Any) -> str:
    """Epoch seconds to an ISO string (UTC), or ``""`` for a falsy value."""
    try:
        value = float(ts or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


__all__ = [
    "SCHEDULE_KINDS",
    "ScheduleError",
    "describe",
    "iso",
    "next_after",
    "normalise_interval",
    "parse_interval",
    "parse_once",
    "validate",
    "validate_cron",
]
