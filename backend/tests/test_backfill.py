"""Finnhub archive backfill: window clamping, pacing, and fail-soft behaviour.

The backfill is the one operation that can spend hundreds of API calls, so the tests pin the
things that would waste them: requesting dates the free tier cannot serve, hammering the rate
limit, and stopping the whole run because one symbol failed.
"""

from __future__ import annotations

import time

import pytest

from app.data import backfill as bf


class _Resp:
    def __init__(self, payload, status=200, text=""):
        self._payload = payload
        self.status_code = status
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"{self.status_code}", response=self)


@pytest.fixture(autouse=True)
def _reset():
    bf.reset()
    yield
    bf.reset()


def _item(day: str, headline: str) -> dict:
    stamp = int(time.mktime(time.strptime(f"{day} 12:00", "%Y-%m-%d %H:%M")) - time.timezone)
    return {"headline": headline, "summary": "s", "url": f"u-{headline}", "datetime": stamp,
            "related": "SPY", "source": "Reuters"}


def test_the_window_is_clamped_to_one_year():
    start, end = bf._clamp("2019-01-01", "2020-01-01")
    assert end <= time.strftime("%Y-%m-%d")
    assert start >= (time.strftime("%Y-%m-%d", time.localtime(time.time() - 366 * 86400)))


def test_a_year_splits_into_paced_chunks():
    chunks = bf._chunks("2025-01-01", "2025-12-31", 90)
    assert len(chunks) == 5
    assert chunks[0][0] == "2025-01-01"
    assert chunks[-1][1] == "2025-12-31"
    # contiguous, no gaps
    for (_, prev_end), (next_start, _) in zip(chunks, chunks[1:]):
        assert next_start > prev_end


def test_no_finnhub_key_is_an_error_per_chunk_not_a_crash(monkeypatch):
    monkeypatch.setattr(bf, "_key", lambda: "")
    items, error = bf._one_chunk("SPY", "2025-01-01", "2025-03-31")
    assert items == []
    assert "Finnhub key" in error


def test_a_successful_chunk_is_normalised_and_stored(monkeypatch):
    from app.data.documents import document_store

    monkeypatch.setattr(bf, "_key", lambda: "k")
    monkeypatch.setattr(
        bf.http_client, "get",
        lambda *a, **k: _Resp([_item("2025-02-03", "one"), _item("2025-02-04", "two")]),
    )
    out = bf.backfill(["SPY"], "2025-01-01", "2025-03-31", sleep_s=0)
    assert out["calls"] == 1
    assert out["saved"] == 2
    assert out["errors"] == []
    stored = document_store().search(symbol="SPY", as_of="2025-12-31", limit=10)
    assert {row["title"] for row in stored} >= {"one", "two"}
    # Tagged to the symbol because the item is about it (related=SPY).
    assert all(row["symbol"] == "SPY" for row in stored)


def test_a_429_waits_and_retries_once_then_continues(monkeypatch):
    calls = {"n": 0}

    def _get(*a, **k):
        calls["n"] += 1
        return _Resp([], status=429) if calls["n"] == 1 else _Resp([_item("2025-02-03", "after-retry")])

    monkeypatch.setattr(bf, "_key", lambda: "k")
    monkeypatch.setattr(bf.http_client, "get", _get)
    monkeypatch.setattr(bf.time, "sleep", lambda *_: None)
    items, error = bf._one_chunk("SPY", "2025-01-01", "2025-03-31")
    assert error == ""
    assert items and items[0]["title"] == "after-retry"
    assert calls["n"] == 2


def test_one_failing_symbol_does_not_stop_the_run(monkeypatch):
    monkeypatch.setattr(bf, "_key", lambda: "k")

    def _get(*a, **k):
        symbol = k["params"]["symbol"]
        if symbol == "BAD":
            raise RuntimeError("boom")
        return _Resp([_item("2025-02-03", "ok")])

    monkeypatch.setattr(bf.http_client, "get", _get)
    out = bf.backfill(["BAD", "SPY"], "2025-01-01", "2025-02-01", sleep_s=0)
    assert out["calls"] == 2
    assert out["saved"] == 1
    assert any("BAD" in e for e in out["errors"])


def test_a_403_stops_retrying_the_rest_of_that_symbol(monkeypatch):
    """Finnhub's free tier does not serve TSX names; four chunks per symbol is wasted calls."""
    monkeypatch.setattr(bf, "_key", lambda: "k")

    def _get(*a, **k):
        if k["params"]["symbol"] == "RY.TO":
            raise __import__("requests").HTTPError("403 Client Error: Forbidden")
        return _Resp([_item("2025-02-03", "us name")])

    monkeypatch.setattr(bf.http_client, "get", _get)
    out = bf.backfill(["RY.TO", "SPY"], "2025-01-01", "2025-12-31", sleep_s=0)
    # The window is clamped to one year, so SPY needs one 90-day chunk, not five: the point
    # is that RY.TO costs ONE call instead of one per chunk.
    assert out["calls"] == 2
    assert out["unsupported"] == ["RY.TO"]
    assert out["saved"] == 1


def test_a_403_falls_back_to_yahoo_and_tags_only_real_matches(monkeypatch):
    """Yahoo cannot be date-ranged, so it covers the present forward - and only real matches."""
    monkeypatch.setattr(bf, "_one_chunk", lambda *a, **k: ([], "403 Client Error: Forbidden"))
    monkeypatch.setattr(
        bf,
        "_yahoo_items",
        lambda symbol, limit=30: (
            [
                {"title": "RY.TO beats estimates", "summary": "", "date": "2026-10-20 09:00",
                 "link": "u1", "provider": "yahoo", "related": "RY.TO"},
                {"title": "Bank earnings season wraps", "summary": "", "date": "2026-10-20 10:00",
                 "link": "u2", "provider": "yahoo", "related": ""},
            ],
            "",
        ),
    )
    out = bf.backfill(["RY.TO"], "2025-10-01", "2026-10-01", sleep_s=0)
    assert out["calls"] == 1
    assert out["unsupported"] == ["RY.TO"]
    assert out["fallback"] == ["RY.TO"]
    assert out["fallback_saved"] == 2

    from app.data.documents import document_store

    tagged = document_store().search(symbol="RY.TO", limit=10)
    titles = {row["title"]: row["symbol"] for row in tagged}
    assert titles["RY.TO beats estimates"] == "RY.TO"
    assert titles["Bank earnings season wraps"] == ""  # shared, not mis-tagged


def test_the_fallback_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(bf, "_one_chunk", lambda *a, **k: ([], "403 Client Error: Forbidden"))
    called = {"n": 0}

    def _yahoo(*a, **k):
        called["n"] += 1
        return [], ""

    monkeypatch.setattr(bf, "_yahoo_items", _yahoo)
    out = bf.backfill(["RY.TO"], "2025-10-01", "2026-10-01", sleep_s=0, yahoo_fallback=False)
    assert out["fallback"] == []
    assert out["fallback_saved"] == 0
    assert called["n"] == 0


def _rss(*items: tuple[str, str]) -> str:
    body = "".join(
        f"<item><title>{title}</title><link>u-{title}</link>"
        f"<pubDate>{when}</pubDate><description>d</description>"
        f"<source>Reuters</source></item>"
        for title, when in items
    )
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{body}</channel></rss>'


def test_rss_items_are_dated_and_scoped_to_the_symbol(monkeypatch):
    calls = []

    def _get(url, **kwargs):
        calls.append(kwargs.get("params", {}))
        return _Resp({}, text=_rss(("RBC beats estimates", "Tue, 20 Oct 2026 09:00:00 +0000")))

    monkeypatch.setattr(bf.http_client, "get", _get)
    items, error = bf._yahoo_items("RY.TO")
    assert error == ""
    assert len(items) == 1
    assert items[0]["date"] == "2026-10-20 09:00"
    assert items[0]["related"] == "RY.TO"  # the feed was queried FOR the symbol
    assert items[0]["provider"] == "yahoo-rss"
    assert calls[0]["s"] == "RY.TO"


def test_the_fallback_falls_through_to_google_news(monkeypatch):
    def _get(url, **kwargs):
        if "yahoo" in url:
            return _Resp({}, text=_rss())
        return _Resp({}, text=_rss(("Shopify rallies", "Tue, 20 Oct 2026 10:00:00 +0000")))

    monkeypatch.setattr(bf.http_client, "get", _get)
    items, error = bf._yahoo_items("SHOP.TO")
    assert error == ""
    assert items[0]["provider"] == "google-news"


def test_an_undated_rss_item_is_kept_but_cannot_be_archived(monkeypatch):
    def _get(url, **kwargs):
        return _Resp({}, text=_rss(("no date", "")))

    monkeypatch.setattr(bf.http_client, "get", _get)
    items, error = bf._yahoo_items("RY.TO")
    assert error == ""
    assert items[0]["date"] == ""
    from app.data.documents import document_store

    assert document_store().save(items, symbol="RY.TO") == 0


def test_yahoo_failure_is_recorded_and_does_not_stop_the_run(monkeypatch):
    monkeypatch.setattr(bf, "_one_chunk", lambda *a, **k: ([], "403 Client Error: Forbidden"))
    monkeypatch.setattr(bf, "_yahoo_items", lambda symbol, limit=30: ([], "network down"))
    out = bf.backfill(["RY.TO", "SPY"], "2025-10-01", "2026-10-01", sleep_s=0)
    assert any("yahoo fallback" in e for e in out["errors"])


def test_start_backfill_reports_progress_and_finishes(monkeypatch):
    def _fake(symbols, start, end, **kw):
        return {"calls": 3, "saved": 7, "errors": [], "symbols_done": len(symbols)}

    monkeypatch.setattr(bf, "backfill", _fake)
    state = bf.start_backfill(["SPY"], "2025-01-01", "2025-02-01")
    assert state["running"] is True
    for _ in range(50):
        if not bf.status()["running"]:
            break
        time.sleep(0.02)
    final = bf.status()
    assert final["running"] is False
    assert final["saved"] == 7
    assert final["finished_at"]


def test_a_second_start_returns_the_running_state(monkeypatch):
    def _slow(symbols, start, end, **kw):
        time.sleep(0.2)
        return {"calls": 1, "saved": 0, "errors": [], "symbols_done": 1}

    monkeypatch.setattr(bf, "backfill", _slow)
    bf.start_backfill(["SPY"], "2025-01-01", "2025-02-01")
    again = bf.start_backfill(["QQQ"], "2025-01-01", "2025-02-01")
    assert again["running"] is True


# ------------------------------------------------------------------- surfaces


def test_the_tool_reports_state_with_no_symbols():
    from app.agent.tools import invoke_tool

    out = invoke_tool("backfill_news_archive", {})
    assert out["ok"] is True
    assert "no symbols given" in out["note"]


def test_the_endpoint_refuses_without_symbols():
    from fastapi.testclient import TestClient

    from app.main import app

    resp = TestClient(app).post("/api/data/documents/backfill", json={"start": "2025-01-01", "end": "2025-02-01"})
    assert resp.status_code == 400


def test_the_status_endpoint_always_answers():
    from fastapi.testclient import TestClient

    from app.main import app

    body = TestClient(app).get("/api/data/documents/backfill").json()
    assert body["ok"] is True
    assert "running" in body
