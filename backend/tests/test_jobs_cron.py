"""Schedule arithmetic: the part that is wrong twice a year if you hand-roll it.

Interval maths must not drift (a 6-hourly job that keeps starting a minute later each
cycle is a slow drift into the middle of the trading day), cron must be five fields in a
timezone, and one-shot must be one-shot.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

from app.jobs import cron
from app.jobs.cron import ScheduleError


def test_interval_parsing_accepts_units_and_seconds():
    assert cron.parse_interval("90s") == 90
    assert cron.parse_interval("15m") == 900
    assert cron.parse_interval("6h") == 21_600
    assert cron.parse_interval("1d") == 86_400
    assert cron.parse_interval("2w") == 1_209_600
    assert cron.parse_interval("3600") == 3600


@pytest.mark.parametrize("bad", ["", "soon", "-5m", "0h", "6 hours"])
def test_interval_parsing_rejects_nonsense(bad):
    with pytest.raises(ScheduleError):
        cron.parse_interval(bad)


def test_intervals_are_normalised_for_display():
    assert cron.normalise_interval("3600") == "1h"
    assert cron.normalise_interval("21600") == "6h"
    assert cron.normalise_interval("86400") == "24h"   # a daily brief reads better as 24h
    assert cron.normalise_interval("172800") == "2d"
    assert cron.normalise_interval("604800") == "1w"
    assert cron.normalise_interval("90") == "90s"


def test_cron_requires_five_fields():
    with pytest.raises(ScheduleError, match="5 fields"):
        cron.validate_cron("0 7 * *")
    with pytest.raises(ScheduleError, match="5 fields"):
        cron.validate_cron("0 0 7 * * 1-5")
    assert cron.validate_cron("  0   7  *  *  1-5 ") == "0 7 * * 1-5"


def test_cron_rejects_an_impossible_expression():
    with pytest.raises(ScheduleError):
        cron.validate_cron("99 99 * * *")


def test_interval_next_is_anchored_to_the_last_run_not_to_now():
    """A busy tick must not push a 6-hourly job later every cycle."""
    now = 1_800_000_000.0
    last = now - 5 * 3600
    nxt = cron.next_after("interval", "6h", last_run=last, now=now)
    assert nxt == last + 6 * 3600  # exactly one hour from now, not six


def test_a_job_that_never_ran_starts_one_interval_from_now():
    now = 1_800_000_000.0
    assert cron.next_after("interval", "6h", now=now) == now + 6 * 3600


def test_a_badly_overdue_interval_returns_the_next_future_slot_not_every_missed_one():
    now = 1_800_000_000.0
    last = now - 24 * 3600
    nxt = cron.next_after("interval", "6h", last_run=last, now=now)
    assert nxt > now
    assert nxt - now <= 6 * 3600


def test_cron_next_is_strictly_in_the_future_and_matches_the_expression():
    now = time.time()
    nxt = cron.next_after("cron", "0 7 * * *", "America/New_York", now=now)
    assert nxt > now
    local = datetime.fromtimestamp(nxt, tz=timezone.utc)
    # 07:00 New York is 11:00 or 12:00 UTC depending on DST.
    assert local.hour in (11, 12)
    assert local.minute == 0


def test_cron_weekdays_skips_the_weekend():
    # Friday 2026-10-23 20:00 UTC — the next weekday 07:00 New York is Monday.
    now = datetime(2026, 10, 23, 20, 0, tzinfo=timezone.utc).timestamp()
    nxt = cron.next_after("cron", "0 7 * * 1-5", "America/New_York", now=now)
    day = datetime.fromtimestamp(nxt, tz=timezone.utc).astimezone(
        timezone.utc
    )
    assert day.weekday() == 0, day  # Monday


def test_cron_across_the_spring_dst_gap_stays_monotonic():
    """2026-03-08 02:00 America/New_York does not exist. Whatever croniter picks, it
    must be after the input and must not loop."""
    start = datetime(2026, 3, 7, 12, 0, tzinfo=timezone.utc).timestamp()
    first = cron.next_after("cron", "30 2 * * *", "America/New_York", now=start)
    second = cron.next_after("cron", "30 2 * * *", "America/New_York", now=first)
    assert first > start
    assert second > first
    assert second - first < 3 * 86_400


def test_cron_across_the_autumn_fold_advances():
    """01:30 happens twice on 2026-11-01; two consecutive nexts must still differ."""
    start = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc).timestamp()
    first = cron.next_after("cron", "30 1 * * *", "America/New_York", now=start)
    second = cron.next_after("cron", "30 1 * * *", "America/New_York", now=first)
    assert first > start
    assert second > first


def test_an_unknown_timezone_is_refused_by_name():
    with pytest.raises(ScheduleError, match="unknown timezone"):
        cron.validate("cron", "0 7 * * *", "Mars/Olympus")


def test_once_accepts_iso_and_epoch_and_normalises_to_utc():
    epoch = cron.parse_once("2026-10-21T07:00:00+00:00")
    assert epoch == cron.parse_once("2026-10-21T07:00:00Z")
    assert cron.parse_once(str(epoch)) == pytest.approx(epoch, abs=1)
    assert cron.validate("once", "2026-10-21T07:00:00+00:00").startswith("2026-10-21T07:00")


def test_a_naive_once_is_read_in_the_host_zone():
    naive = cron.parse_once("2026-10-21T07:00:00")
    local = datetime.fromtimestamp(naive)
    assert (local.hour, local.minute) == (7, 0)


def test_validate_rejects_an_unknown_schedule_kind():
    with pytest.raises(ScheduleError, match="schedule_kind"):
        cron.validate("whenever", "6h")


def test_describe_is_human_readable():
    assert cron.describe("interval", "6h") == "every 6h"
    assert "cron" in cron.describe("cron", "0 7 * * 1-5", "Europe/London")
    assert cron.describe("once", "2026-10-21T07:00:00+00:00").startswith("once at")


@pytest.mark.parametrize(("slot", "start", "expected"), [
    ("week_end+30m", "2026-04-01T20:30:00Z", "2026-04-02T20:30:00Z"),  # Good Friday
    ("earlier_sessions+30m", "2026-04-01T20:30:00Z", "2026-04-06T20:30:00Z"),
    ("week_end+30m", "2026-11-25T21:30:00Z", "2026-11-27T18:30:00Z"),  # Black Friday
    ("week_end+30m", "2026-12-23T21:30:00Z", "2026-12-24T18:30:00Z"),  # Christmas Eve
    ("session+30m", "2026-03-06T21:30:00Z", "2026-03-09T20:30:00Z"),  # DST
])
def test_market_close_slots_follow_the_exchange_calendar(slot, start, expected):
    assert cron.next_after("market_close", slot, now=cron.parse_once(start)) == cron.parse_once(expected)


def test_market_close_schedule_requires_a_valid_delay_and_exchange_timezone():
    assert cron.validate("market_close", " week_end+30m ") == "week_end+30m"
    with pytest.raises(ScheduleError, match="delay"):
        cron.validate("market_close", "week_end+181m")
    with pytest.raises(ScheduleError, match="America/New_York"):
        cron.validate("market_close", "week_end+30m", "UTC")


def test_iso_handles_zero_and_garbage():
    assert cron.iso(0) == ""
    assert cron.iso(None) == ""
    assert cron.iso("not a number") == ""
    assert cron.iso(1_800_000_000).startswith("20")
