"""The bounded, redacted log ring behind `GET /api/system/logs`.

The ring exists so a background run's traceback is readable tomorrow. The three
properties that make it safe to expose are tested here: it is bounded, it is redacted,
and it can be switched off.
"""

from __future__ import annotations

import logging

import pytest

from app.core import logbuffer


@pytest.fixture(autouse=True)
def _clean_ring():
    """Fresh ring per test, and a root level that lets INFO through.

    The app calls ``logging.basicConfig(level=INFO)``; pytest leaves the root at
    WARNING. ``install()`` deliberately does not lower a global level (a diagnostics
    helper that silently changes logging is a surprise), so the test does it.
    """
    root = logging.getLogger()
    previous = root.level
    root.setLevel(logging.DEBUG)
    logbuffer.uninstall()
    logbuffer.clear()
    yield
    logbuffer.uninstall()
    logbuffer.clear()
    root.setLevel(previous)


def _log(level: int, message: str, name: str = "axiom.test") -> None:
    logging.getLogger(name).log(level, message)


def test_installed_handler_captures_and_uninstall_stops_it():
    handler = logbuffer.install()
    assert handler is not None
    _log(logging.WARNING, "hello ring")
    assert [e["message"] for e in logbuffer.entries()] == ["hello ring"]

    logbuffer.uninstall()
    _log(logging.WARNING, "after uninstall")
    assert [e["message"] for e in logbuffer.entries()] == ["hello ring"]


def test_install_is_idempotent():
    first = logbuffer.install()
    second = logbuffer.install()
    assert first is second
    _log(logging.INFO, "once")
    assert len(logbuffer.entries()) == 1


def test_level_filter_is_a_minimum():
    logbuffer.install()
    _log(logging.DEBUG, "d")
    _log(logging.INFO, "i")
    _log(logging.WARNING, "w")
    _log(logging.ERROR, "e")
    assert [e["message"] for e in logbuffer.entries(level="warning")] == ["w", "e"]
    assert [e["message"] for e in logbuffer.entries(level="DEBUG")] == ["i", "w", "e"]
    assert [e["message"] for e in logbuffer.entries(level="error")] == ["e"]


def test_logger_prefix_and_substring_filters():
    logbuffer.install()
    logging.getLogger("axiom.agent.runner").warning("brief failed: timeout")
    logging.getLogger("axiom.econ").warning("calibration refreshed")
    assert len(logbuffer.entries(logger="axiom.agent")) == 1
    assert len(logbuffer.entries(q="TIMEOUT")) == 1
    assert logbuffer.entries(q="nothing-matches") == []


def test_entries_are_newest_last_and_n_is_a_tail():
    logbuffer.install()
    for i in range(10):
        _log(logging.INFO, f"line {i}")
    tail = logbuffer.entries(3)
    assert [e["message"] for e in tail] == ["line 7", "line 8", "line 9"]


def test_the_ring_is_bounded():
    logbuffer.install(capacity=5)
    for i in range(20):
        _log(logging.INFO, f"line {i}")
    assert logbuffer.size() == 5
    assert [e["message"] for e in logbuffer.entries(10)] == [f"line {i}" for i in range(15, 20)]


@pytest.mark.parametrize(
    "secret",
    [
        "provider said: sk-abcdefghijklmnopqrstuvwxyz012345",
        "GET https://api.example.com/x?api_key=supersecretvalue HTTP/1.1",
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
    ],
)
def test_messages_are_redacted_before_they_are_buffered(secret):
    """The endpoint publishes whatever is buffered, so scrubbing must happen on write."""
    logbuffer.install()
    _log(logging.ERROR, secret)
    message = logbuffer.entries()[0]["message"]
    assert "supersecretvalue" not in message
    assert "abcdefghijklmnopqrstuvwxyz012345" not in message
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in message


def test_tracebacks_are_captured():
    logbuffer.install()
    try:
        raise ValueError("boom in a background job")
    except ValueError:
        logging.getLogger("axiom.agent.scheduler").exception("scheduled run failed")
    entry = logbuffer.entries()[0]
    assert "scheduled run failed" in entry["message"]
    assert "ValueError: boom in a background job" in entry["exc"]


def test_long_messages_keep_head_and_tail():
    logbuffer.install()
    payload = "A" * 5000 + "MIDDLE" + "B" * 5000
    _log(logging.INFO, payload)
    message = logbuffer.entries()[0]["message"]
    assert len(message) <= logbuffer.MAX_MESSAGE_CHARS
    assert message.startswith("A")
    assert message.endswith("B")
    assert "truncated" in message


def test_disabled_by_environment(monkeypatch):
    monkeypatch.setenv(logbuffer.ENV_FLAG, "0")
    assert logbuffer.enabled() is False
    assert logbuffer.install() is None
    _log(logging.ERROR, "not captured")
    assert logbuffer.entries() == []


def test_stats_report_the_shape_the_endpoint_publishes():
    logbuffer.install()
    _log(logging.INFO, "x")
    stats = logbuffer.stats()
    assert stats["enabled"] is True
    assert stats["installed"] is True
    assert stats["count"] == 1
    assert stats["capacity"] == logbuffer.DEFAULT_CAPACITY
    assert stats["last_ts"] > 0


def test_no_level_means_everything():
    logbuffer.install()
    _log(logging.INFO, "i")
    # A DEBUG record never reaches the ring because the handler itself is at INFO —
    # which is the app's level. Asking for "everything" means "everything buffered".
    _log(logging.DEBUG, "d")
    assert logbuffer.level_number(None) == 0
    assert logbuffer.level_number("banana") == 0
    assert logbuffer.level_number("ERROR") == logging.ERROR
    assert [e["message"] for e in logbuffer.entries(level="")] == ["i"]
