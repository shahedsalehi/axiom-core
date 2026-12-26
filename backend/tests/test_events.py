"""Unit tests for the event calendar + overlap alerts module (feature #23).

Mocks the live sources (yfinance earnings, news scan, cached ex-div projection,
plan store and watchlist store) so no brokerage / network is hit. The endpoint
handler is called directly (FastAPI TestClient needs httpx, which isn't
installed here) with ``app.events.event_payload`` monkeypatched.
"""

from __future__ import annotations

import datetime as _dt

from app import events


def _in_days(n: int) -> str:
    return (_dt.date.today() + _dt.timedelta(days=n)).isoformat()


def test_research_earnings_uses_the_forward_window_and_classifies_missing_results(monkeypatch):
    import pandas as pd

    from app.agent.tools.research import t_earnings_calendar

    _freeze_utc_now(monkeypatch, _dt.date(2026, 12, 3))
    called = []

    class Ticker:
        def __init__(self, symbol):
            self.symbol = symbol
            called.append(symbol)

        def get_earnings_dates(self, limit):
            if self.symbol == "PROVIDERFAIL":
                raise OSError("upstream unavailable")
            if self.symbol != "AAPL":
                return None
            return pd.DataFrame({"EPS Estimate": [3.0, 2.1, 1.2, float("inf")]},
                                index=pd.to_datetime(["2027-01-08", "2026-12-13", "2026-12-01", "2026-12-03"]))

    monkeypatch.setattr("yfinance.Ticker", Ticker)
    result = t_earnings_calendar({"symbols": ["aapl", "SPY", "XRT", "MSFT", "PROVIDERFAIL", "AAPL"], "days": 10})
    assert result["as_of"] == "2026-12-03"
    assert called == ["AAPL", "MSFT", "PROVIDERFAIL"]
    assert result["symbols"] == {"AAPL": [{"date": "2026-12-03", "eps_estimate": None},
                                          {"date": "2026-12-13", "eps_estimate": 2.1}]}
    assert result["status_by_symbol"] == {"AAPL": "scheduled", "SPY": "not_applicable", "XRT": "not_applicable",
                                           "MSFT": "no_reported_dates", "PROVIDERFAIL": "unavailable"}
    assert [row["date"] for row in events._earnings_dates_yf("AAPL", 10)] == ["2026-12-03", "2026-12-13"]


def _freeze_utc_now(monkeypatch, day):
    """Pin events' clock to a fixed UTC date (F18).

    ``events._dt`` is the ``datetime`` module; we swap it for a minimal stand-in
    whose ``datetime.now`` returns the fixed instant, so expectations never
    depend on the machine's local timezone or the live date. ``date`` /
    ``timedelta`` / ``timezone`` delegate to the real module.
    """
    import types

    fixed = _dt.datetime(day.year, day.month, day.day, tzinfo=_dt.timezone.utc)

    def _now(tz=None):
        return fixed if tz is None else fixed.astimezone(tz)

    fake = types.SimpleNamespace(
        datetime=types.SimpleNamespace(now=_now),
        date=_dt.date,
        timedelta=_dt.timedelta,
        timezone=_dt.timezone,
    )
    monkeypatch.setattr(events, "_dt", fake)


def _fake_events() -> list[dict]:
    return [
        {
            "date": _in_days(3),
            "type": "earnings",
            "symbol": "AAPL",
            "name": "AAPL earnings",
            "note": "EPS estimate: 2.10",
            "source": "yfinance earnings calendar",
        },
        {
            "date": _in_days(1),
            "type": "macro",
            "symbol": None,
            "name": "Consumer Price Index (CPI)",
            "note": "Approx mid-month CPI release.",
            "source": "curated macro calendar (approx)",
        },
        {
            "date": _in_days(5),
            "type": "exdiv",
            "symbol": "MSFT",
            "name": "MSFT ex-dividend",
            "note": "Projected — approx.",
            "source": "cached Close/CloseRaw dividend proxy",
        },
    ]


# ---------- build_calendar ----------


def test_calendar_returns_expected_schema(monkeypatch):
    monkeypatch.setattr(events, "_earnings_events", lambda days, symbols: _fake_events()[:1])
    monkeypatch.setattr(events, "_macro_events", lambda days: _fake_events()[1:2])
    monkeypatch.setattr(events, "_exdiv_events", lambda days: _fake_events()[2:])

    cal = events.build_calendar(days=30)
    assert "events" in cal and "generated_at" in cal and "window_days" in cal
    assert cal["window_days"] == 30
    assert len(cal["events"]) == 3
    for ev in cal["events"]:
        assert set(ev) >= {"date", "type", "symbol", "name", "note", "source"}
        assert ev["type"] in ("earnings", "macro", "exdiv")
    # sorted ascending by date
    dates = [ev["date"] for ev in cal["events"]]
    assert dates == sorted(dates)
    assert cal["note"] == ""


def test_calendar_sorts_and_dedupes(monkeypatch):
    dup = _fake_events()[0]
    monkeypatch.setattr(events, "_earnings_events", lambda days, symbols: [dup, dict(dup)])
    monkeypatch.setattr(events, "_macro_events", lambda days: [])
    monkeypatch.setattr(events, "_exdiv_events", lambda days: [])

    cal = events.build_calendar(days=14)
    assert len(cal["events"]) == 1  # duplicate removed


def test_macro_calendar_stays_in_window(monkeypatch):
    # F18: freeze the clock at a fixed UTC date so the window check never
    # depends on the machine's local timezone (events uses UTC dates).
    _freeze_utc_now(monkeypatch, _dt.date(2026, 8, 18))
    evs = events._macro_events(days=30)
    assert len(evs) > 0
    today = _dt.date(2026, 8, 18)
    for ev in evs:
        assert ev["type"] == "macro"
        assert ev["symbol"] is None
        assert today <= _dt.date.fromisoformat(ev["date"]) <= today + _dt.timedelta(days=30)


# ---------- compute_overlaps ----------


def test_compute_overlaps_finds_plan_and_watchlist_overlap():
    ev = _fake_events()[0]  # AAPL earnings
    plans = [
        {"id": "p1", "title": "Tech momentum", "symbols": ["AAPL", "NVDA"]},
        {"id": "p2", "title": "Energy value", "symbols": ["XLE"]},
    ]
    watchlists = [{"name": "My Watchlist", "symbols": ["MSFT", "AAPL"]}]

    res = events.compute_overlaps(
        days=30, events=[ev], plans=plans, watchlists=watchlists
    )
    assert len(res["alerts"]) == 1
    alert = res["alerts"][0]
    assert alert["event"]["symbol"] == "AAPL"
    assert alert["plans"] == [{"id": "p1", "title": "Tech momentum"}]
    assert alert["watchlists"] == [{"name": "My Watchlist", "symbol": "AAPL"}]
    assert "AAPL" in alert["message"]
    assert "Tech momentum" in alert["message"]
    assert "My Watchlist" in alert["message"]


def test_compute_overlaps_ignores_non_matching_symbols():
    ev = _fake_events()[2]  # MSFT exdiv
    plans = [{"id": "p1", "title": "Energy", "symbols": ["XLE"]}]
    res = events.compute_overlaps(days=30, events=[ev], plans=plans, watchlists=[])
    assert res["alerts"] == []


def test_compute_overlaps_empty_sources_graceful():
    res = events.compute_overlaps(days=30, events=[], plans=[], watchlists=[])
    assert res["alerts"] == []
    assert res["window_days"] == 30
    assert "generated_at" in res


def test_is_open_status_gate():
    assert events._is_open({}) is True            # no status -> treated open
    assert events._is_open({"status": "active"}) is True
    assert events._is_open({"status": "in-progress"}) is True
    assert events._is_open({"status": "closed"}) is False
    assert events._is_open({"status": "EXECUTED"}) is False


# ---------- empty / broken sources never 500 ----------


def test_empty_sources_return_empty_calendar_gracefully(monkeypatch):
    def boom(days, symbols):
        raise RuntimeError("earnings down")

    monkeypatch.setattr(events, "_earnings_events", boom)
    monkeypatch.setattr(events, "_macro_events", lambda days: [])
    monkeypatch.setattr(events, "_exdiv_events", lambda days: [])

    cal = events.build_calendar(days=30)
    assert cal["events"] == []
    assert cal["window_days"] == 30
    assert cal["note"]


def test_event_payload_combines_calendar_and_alerts(monkeypatch, tmp_path):
    monkeypatch.setattr(events, "_earnings_events", lambda days, symbols: _fake_events())
    monkeypatch.setattr(events, "_macro_events", lambda days: [])
    monkeypatch.setattr(events, "_exdiv_events", lambda days: [])
    monkeypatch.setattr(events, "_load_open_plans", lambda: [{"id": "p1", "title": "Tech", "symbols": ["AAPL"]}])
    monkeypatch.setattr(events, "_load_watchlists", lambda: [])
    # isolate history file so test does not leak to real data_cache
    import app.event_history as eh

    monkeypatch.setattr(eh, "HISTORY_PATH", tmp_path / "history.json")

    payload = events.event_payload(days=30)
    assert set(payload) >= {"events", "alerts", "generated_at", "window_days", "note"}
    assert "past_days" in payload and payload["past_days"] == 90
    assert len(payload["events"]) >= 1
    assert len(payload["alerts"]) == 1  # AAPL earnings matches open plan p1


# ---------- endpoint ----------


def _app_main():
    import app.main as main

    return main


def test_endpoint_returns_combined_payload(monkeypatch):
    import app.events as events_mod

    payload = {
        "events": _fake_events(),
        "alerts": [
            {
                "event": _fake_events()[0],
                "plans": [{"id": "p1", "title": "Tech"}],
                "watchlists": [],
                "message": "AAPL earnings overlaps an open plan",
            }
        ],
        "generated_at": "2026-01-01T00:00:00+00:00",
        "window_days": 30,
        "note": "",
    }
    monkeypatch.setattr(events_mod, "event_payload", lambda days=30, paper=None, past_days=90, **kw: payload)

    main = _app_main()
    body = main.api_events(days=30)
    assert set(body) == {"events", "alerts", "generated_at", "window_days", "note"}
    assert body["events"] == payload["events"]
    assert len(body["alerts"]) == 1
    assert body["window_days"] == 30


def test_endpoint_graceful_fallback_never_500(monkeypatch):
    import app.events as events_mod

    def boom(days=30, paper=None, past_days=90, **kw):
        raise RuntimeError("events service down")

    monkeypatch.setattr(events_mod, "event_payload", boom)

    main = _app_main()
    body = main.api_events(days=30)
    assert body["events"] == []
    assert body["alerts"] == []
    assert "unavailable" in body["note"]
    assert "generated_at" in body


# ---------- event_history persistence ----------


def test_merge_dedupes_and_prefers_incoming():
    import app.event_history as eh

    existing = [
        {"date": "2026-08-10", "type": "earnings", "symbol": "AAPL", "name": "AAPL earnings", "note": "old", "source": "yfinance"},
        {"date": "2026-08-11", "type": "macro", "symbol": "", "name": "CPI", "note": "", "source": "curated"},
    ]
    incoming = [
        {"date": "2026-08-10", "type": "earnings", "symbol": "AAPL", "name": "AAPL earnings", "note": "new", "source": "yfinance"},
        {"date": "2026-08-12", "type": "exdiv", "symbol": "MSFT", "name": "MSFT ex-dividend", "note": "", "source": "proxy"},
    ]
    merged = eh.merge_events(existing, incoming)
    # dedupe: AAPL key appears in both -> incoming wins (note == "new")
    assert len(merged) == 3
    aapl = [e for e in merged if e.get("symbol") == "AAPL"][0]
    assert aapl["note"] == "new"
    # all distinct keys kept
    assert any(e["name"] == "CPI" for e in merged)
    assert any(e["name"] == "MSFT ex-dividend" for e in merged)
    # sorted ascending
    dates = [e["date"] for e in merged]
    assert dates == sorted(dates)


def test_merge_trims_old_events(monkeypatch):
    import app.event_history as eh
    # pin history clock to fixed date so trim is deterministic
    import types

    fixed = _dt.datetime(2026, 8, 18, tzinfo=_dt.timezone.utc)

    def _now(tz=None):
        return fixed if tz is None else fixed.astimezone(tz)

    fake = types.SimpleNamespace(
        datetime=types.SimpleNamespace(now=_now),
        date=_dt.date,
        timedelta=_dt.timedelta,
        timezone=_dt.timezone,
    )
    monkeypatch.setattr(eh, "_dt", fake)
    # also freeze events._dt so both modules agree if needed
    monkeypatch.setattr(events, "_dt", fake)

    today = _dt.date(2026, 8, 18)
    old_date = (today - _dt.timedelta(days=400)).isoformat()  # >365 -> dropped
    recent_date = (today - _dt.timedelta(days=10)).isoformat()  # <=365 -> kept
    edge_date = (today - _dt.timedelta(days=365)).isoformat()  # exactly 365 -> kept
    future_date = (today + _dt.timedelta(days=5)).isoformat()

    existing = [
        {"date": old_date, "type": "earnings", "symbol": "OLD", "name": "OLD earnings", "note": "", "source": "yfinance"},
        {"date": recent_date, "type": "earnings", "symbol": "RECENT", "name": "RECENT earnings", "note": "", "source": "yfinance"},
    ]
    incoming = [
        {"date": edge_date, "type": "macro", "symbol": "", "name": "Edge", "note": "", "source": "curated"},
        {"date": future_date, "type": "exdiv", "symbol": "FUTR", "name": "FUTR ex-dividend", "note": "", "source": "proxy"},
    ]
    merged = eh.merge_events(existing, incoming)
    dates = {e["date"] for e in merged}
    assert old_date not in dates
    assert recent_date in dates
    assert edge_date in dates
    assert future_date in dates


def test_save_load_roundtrip(tmp_path):
    import app.event_history as eh

    p = tmp_path / "history.json"
    evs = [
        {"date": _in_days(3), "type": "earnings", "symbol": "AAPL", "name": "AAPL earnings", "note": "", "source": "yfinance"},
        {"date": _in_days(5), "type": "exdiv", "symbol": "MSFT", "name": "MSFT ex-dividend", "note": "", "source": "proxy"},
    ]
    assert eh.save_history(evs, path=p) is True
    loaded = eh.load_history(path=p)
    assert loaded == evs

    # corrupt file -> []
    p.write_text("not json", encoding="utf-8")
    assert eh.load_history(path=p) == []

    # missing file -> []
    missing = tmp_path / "missing.json"
    assert eh.load_history(path=missing) == []

    # wrong top-level shape -> []
    p.write_text('{"oops": 123}', encoding="utf-8")
    assert eh.load_history(path=p) == []
    p.write_text('{"events": "not a list"}', encoding="utf-8")
    assert eh.load_history(path=p) == []


def test_event_payload_includes_past_events(monkeypatch, tmp_path):
    import app.event_history as eh

    # isolate history file
    hist_path = tmp_path / "history.json"
    monkeypatch.setattr(eh, "HISTORY_PATH", hist_path)
    monkeypatch.setattr(events.event_history, "HISTORY_PATH", hist_path)

    today = _dt.datetime.now(_dt.timezone.utc).date()
    past_date = (today - _dt.timedelta(days=10)).isoformat()
    future_date = (today + _dt.timedelta(days=5)).isoformat()

    past_event = {"date": past_date, "type": "earnings", "symbol": "PAST", "name": "PAST earnings", "note": "past", "source": "yfinance"}
    future_event = {"date": future_date, "type": "earnings", "symbol": "FUTR", "name": "FUTR earnings", "note": "future", "source": "yfinance"}

    # seed store with past event
    assert eh.save_history([past_event], path=hist_path) is True

    # build_calendar returns only the future event
    monkeypatch.setattr(events, "build_calendar", lambda days=30, paper=None, symbols=None: {"events": [future_event], "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(), "window_days": days, "note": ""})
    # ensure overlaps: PAST plan should NOT trigger alert for past event
    monkeypatch.setattr(events, "_load_open_plans", lambda: [{"id": "p1", "title": "Past plan", "symbols": ["PAST"]}])
    monkeypatch.setattr(events, "_load_watchlists", lambda: [])

    payload = events.event_payload(days=30, past_days=90)
    assert payload["past_days"] == 90
    # both past and future events returned (within window)
    dates = {e["date"] for e in payload["events"]}
    assert past_date in dates
    assert future_date in dates
    # sorted ascending
    assert [e["date"] for e in payload["events"]] == sorted([e["date"] for e in payload["events"]])
    # alerts still computed only from forward events -> PAST should not generate alert
    assert payload["alerts"] == []
    # also verify that past_days filtering works: with past_days=0, past event disappears
    payload2 = events.event_payload(days=30, past_days=0)
    dates2 = {e["date"] for e in payload2["events"]}
    assert past_date not in dates2
    assert future_date in dates2
