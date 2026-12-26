"""US market session + refresh-cooldown policy for the local cache.

The fetcher uses this to decide when a daily re-download is actually worth it:

* When the market is closed (after hours / weekend / holiday) the daily bar for
  the most recent completed session is already final, so we serve the cache
  instead of hitting Yahoo over and over for data that won't have changed.
* When the market is open, a cooldown still prevents polling loops from
  slamming Yahoo: we refresh at most once per ``LIVE_REFRESH_COOLDOWN`` while
  mid-session (so the intraday closure of the current bar gets picked up), and
  never within ``STALE`` seconds no matter what.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")

# Core US equity session + 13:00 ET early closes.
OPEN = time(9, 30)
CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)

# Absolute minimum spacing between Yahoo daily fetches (polling-loop guard).
# Even if the policy "allows" a refresh, a fetch within this window is skipped.
STALE = 900  # seconds (15 min)
# Mid-session cooldown: allows picking up the closure of the current bar while
# the market is live without hammering Yahoo.
LIVE_REFRESH_COOLDOWN = 300  # seconds (5 min)


def _easter(year: int) -> date:
    """Date of Easter Sunday for `year` (Anonymous Gregorian algorithm)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    day = ((h + l_ - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed(d: date) -> date:
    """NYSE observed-shift rule: weekend holidays move to Friday/Monday."""
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """nth weekday (0=Monday) of a month, e.g. 3rd Monday of January."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Last weekday (0=Monday) of a month, e.g. last Monday of May."""
    last_day = (
        date(year + 1, 1, 1) - timedelta(days=1)
        if month == 12
        else date(year, month + 1, 1) - timedelta(days=1)
    )
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _nyse_holidays(year: int) -> set[date]:
    """Basic NYSE holiday set for `year` (fixed dates + observed shifts +
    floating holidays). Not exhaustive (no special one-offs) but accurate for
    all recurring NYSE market holidays."""
    holidays = {
        _observed(date(year, 1, 1)),    # New Year's Day
        _nth_weekday(year, 1, 0, 3),    # MLK Day (3rd Monday of Jan)
        _nth_weekday(year, 2, 0, 3),    # Presidents' Day (3rd Monday of Feb)
        _easter(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),      # Memorial Day (last Monday of May)
        _observed(date(year, 6, 19)),   # Juneteenth
        _observed(date(year, 7, 4)),    # Independence Day
        _nth_weekday(year, 9, 0, 1),    # Labor Day (1st Monday of Sept)
        _nth_weekday(year, 11, 3, 4),   # Thanksgiving (4th Thursday of Nov)
        _observed(date(year, 12, 25)),  # Christmas
    }
    return holidays


def is_session_date(d: date) -> bool:
    """True when `d` is a weekday that is not an NYSE holiday."""
    if d.weekday() >= 5:
        return False
    return d not in _nyse_holidays(d.year)


def _nyse_early_closes(year: int) -> set[date]:
    """Recurring NYSE 13:00 ET early-close sessions (day before Jul 4, Black Friday, Christmas Eve)."""
    early = {_nth_weekday(year, 11, 3, 4) + timedelta(days=1)}  # Black Friday
    for month, day in ((7, 3), (12, 24)):
        candidate = date(year, month, day)
        if is_session_date(candidate):
            early.add(candidate)
    return early


def session_close_time(d: date) -> time:
    """Scheduled NYSE equity close time (13:00 ET on early closes, else 16:00 ET)."""
    return EARLY_CLOSE if d in _nyse_early_closes(d.year) else CLOSE


def is_market_open(dt: datetime | None = None) -> bool:
    """True if the US cash session is live right now (or at `dt`).

    Holidays and early-close afternoons are treated as closed.
    """
    now = (dt or datetime.now(EASTERN)).astimezone(EASTERN)
    if not is_session_date(now.date()):
        return False
    return OPEN <= now.time() < session_close_time(now.date())


def latest_completed_session_date(now: datetime | None = None) -> date:
    """Most recent session whose daily bar is final.

    If we're currently inside a live session (before scheduled close on a session day)
    the latest *completed* session is yesterday; otherwise today's session
    (when today is one) or the most recent prior session.
    """
    now = (now or datetime.now(EASTERN)).astimezone(EASTERN)
    if is_session_date(now.date()) and now.time() < session_close_time(now.date()):
        d = now.date() - timedelta(days=1)
    else:
        d = now.date()
    while not is_session_date(d):
        d -= timedelta(days=1)
    return d


def should_refresh_daily(
    last_fetch: float | None,
    last_cached_bar_date: date | None,
    now: datetime | None = None,
) -> bool:
    """Decide whether a Yahoo daily fetch is worth making for a symbol.

    Parameters
    ----------
    last_fetch:
        Epoch seconds of the previous successful fetch, or None if the symbol
        was never fetched through the meta store.
    last_cached_bar_date:
        Date of the newest daily bar already in the cache (or None).

    Returns False (serve cache) when:
    * we fetched within the last ``STALE`` seconds (absolute minimum spacing),
    * the market is closed and the cache already holds the latest completed
      session's bar, or
    * the market is open but the last bar is current and we refreshed within
      ``LIVE_REFRESH_COOLDOWN`` seconds.
    """
    now = (now or datetime.now(EASTERN)).astimezone(EASTERN)
    today = now.date()

    # Never re-fetch within the absolute minimum spacing.
    if last_fetch is not None:
        elapsed = now.timestamp() - float(last_fetch)
        if 0 <= elapsed < STALE:
            return False

    latest = latest_completed_session_date(now)
    if last_cached_bar_date is not None and last_cached_bar_date < latest:
        # Cache is missing a final bar we could still get -> fetch once.
        return True

    if is_market_open(now):
        # Mid-session: allow a refresh when the current bar is not yet cached
        # or the LIVE cooldown has elapsed (picks up the closing print of the
        # running bar without hammering).
        if last_cached_bar_date is None or last_cached_bar_date < today:
            return True
        if last_fetch is not None and (now.timestamp() - float(last_fetch)) >= LIVE_REFRESH_COOLDOWN:
            return True
        return False

    # Market closed: the latest completed session's bar is final.
    if last_cached_bar_date is None:
        return True
    return last_cached_bar_date < latest
