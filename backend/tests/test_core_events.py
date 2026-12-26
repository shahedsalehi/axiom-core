"""Tests for the core event bus (app.core.events, task W1-A).

Pure in-memory pub/sub tests plus one journal test that redirects the replay
log into ``tmp_path`` via the ``AXIOM_EVENT_LOG`` env var (monkeypatched), so
nothing is written to the real ``data_cache`` tree.
"""

from __future__ import annotations

import json
import logging

import pytest

from app.core.events import EventBus


def test_subscription_and_payload_delivery() -> None:
    bus = EventBus()
    seen: list[dict] = []

    def handler(payload: dict) -> str:
        seen.append(payload)
        return "ok"

    unsub = bus.subscribe("trade.filled", handler)
    assert callable(unsub)

    results = bus.publish("trade.filled", {"symbol": "AAPL", "qty": 10})
    assert results == ["ok"]
    assert seen == [{"symbol": "AAPL", "qty": 10}]

    # Unrelated events are not delivered.
    assert bus.publish("other.event", {"x": 1}) == []
    assert len(seen) == 1
    unsub()


def test_once_semantics() -> None:
    bus = EventBus()
    calls: list[dict] = []

    def echo(payload: dict) -> dict:
        calls.append(payload)
        return payload

    bus.subscribe("tick", echo, once=True)

    first = bus.publish("tick", {"n": 1})
    second = bus.publish("tick", {"n": 2})
    assert first == [{"n": 1}]
    assert second == []
    assert [c["n"] for c in calls] == [1]


def test_unsubscribe() -> None:
    bus = EventBus()
    calls: list[dict] = []
    unsub = bus.subscribe("tick", calls.append)
    bus.publish("tick", {"n": 1})
    unsub()
    unsub()  # idempotent
    bus.publish("tick", {"n": 2})
    assert [c["n"] for c in calls] == [1]


def test_exception_isolation(caplog: pytest.LogCaptureFixture) -> None:
    bus = EventBus()

    def bad(payload: dict) -> None:
        raise RuntimeError("boom")

    order: list[str] = []

    def good(payload: dict) -> str:
        order.append("good")
        return "fine"

    bus.subscribe("tick", bad)
    bus.subscribe("tick", good)
    with caplog.at_level(logging.ERROR, logger="axiom.core.events"):
        results = bus.publish("tick", {"n": 1})

    assert results == [None, "fine"]  # failed slot is a sentinel, good ran anyway
    assert order == ["good"]
    assert any("Event handler failed" in rec.message for rec in caplog.records)


def test_wildcard() -> None:
    bus = EventBus()
    all_events: list[dict] = []
    exact_hits: list[dict] = []
    bus.subscribe("*", all_events.append)
    bus.subscribe("price.update", exact_hits.append)

    bus.publish("price.update", {"px": 100.0})
    bus.publish("risk.breach", {"lvl": 2})
    assert all_events == [{"px": 100.0}, {"lvl": 2}]
    assert exact_hits == [{"px": 100.0}]


def test_clear() -> None:
    bus = EventBus()
    hits: list[dict] = []
    bus.subscribe("a", hits.append)
    bus.subscribe("*", hits.append)
    bus.clear()
    assert bus.publish("a", {"x": 1}) == []
    assert hits == []


def test_journal_gets_a_line(tmp_path, monkeypatch) -> None:
    log_path = tmp_path / "nested" / "dir" / "bus_log.jsonl"
    monkeypatch.setenv("AXIOM_EVENT_LOG", str(log_path))

    bus = EventBus()
    results = bus.publish("trade.filled", {"symbol": "MSFT"})
    assert results == []  # no subscribers; journal still written

    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert set(record) == {"ts", "event", "payload"}
    assert record["event"] == "trade.filled"
    assert record["payload"] == {"symbol": "MSFT"}
    assert "T" in record["ts"]  # iso8601 timestamp
