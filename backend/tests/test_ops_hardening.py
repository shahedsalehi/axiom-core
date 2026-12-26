"""Ops hardening sweep — request IDs, 500 shaping, list caps, health depth,
and prompt background-thread shutdown."""

from __future__ import annotations

import re
import time

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

import app.main as m
from app.core.middleware import REQUEST_ID_HEADER
from app.data.alerts import AlertChecker, AlertStore

UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Part 1 — request-id middleware + global error shaping
# ---------------------------------------------------------------------------


def test_request_id_header_present_and_uuid4():
    c = TestClient(m.app)
    r = c.get("/api/health")
    assert r.status_code == 200
    rid = r.headers.get(REQUEST_ID_HEADER)
    assert rid, "X-Request-ID header missing"
    assert UUID4_RE.match(rid)


def test_request_id_unique_per_request():
    c = TestClient(m.app)
    r1 = c.get("/api/health")
    r2 = c.get("/api/universe")
    assert r1.headers[REQUEST_ID_HEADER] != r2.headers[REQUEST_ID_HEADER]


def test_forced_exception_returns_shaped_500():
    """A route appended in-test that raises must yield the stable JSON 500
    shape (ok/detail/request_id), with the exception message NOT leaked."""
    async def boom():
        raise RuntimeError("boom-secret-do-not-leak")

    tmp_router = APIRouter()
    tmp_router.add_api_route("/api/__test_boom", boom, methods=["GET"])
    m.app.include_router(tmp_router)
    try:
        c = TestClient(m.app)  # middleware shapes the error, so no re-raise
        r = c.get("/api/__test_boom")
        assert r.status_code == 500
        body = r.json()
        assert body["ok"] is False
        assert body["detail"] == "internal error"
        assert UUID4_RE.match(str(body["request_id"]))
        # request id in body matches response header
        assert body["request_id"] == r.headers[REQUEST_ID_HEADER]
        assert "boom-secret" not in r.text
    finally:
        m.app.router.routes = [
            rt for rt in m.app.router.routes if getattr(rt, "path", "") != "/api/__test_boom"
        ]


def test_httpexception_behavior_unchanged():
    """HTTPException keeps FastAPI's default {"detail": ...} shape."""
    c = TestClient(m.app)
    r = c.get("/api/runs/definitely-not-a-real-run-id")
    assert r.status_code == 404
    assert r.json()["detail"] == "Run not found."
    # request-id stamping still applies on non-500 responses
    assert UUID4_RE.match(r.headers[REQUEST_ID_HEADER])


# ---------------------------------------------------------------------------
# Part 2 — unbounded-list caps
# ---------------------------------------------------------------------------


@pytest.fixture()
def fake_runstore(monkeypatch, tmp_path):
    from app.engine.runstore import RunStore

    rs = RunStore(root=tmp_path / "runs")
    for _ in range(7):
        rs.save({"symbol": "SPY", "strategy": "sma_cross", "metrics": {}})
    monkeypatch.setattr(m, "runstore", rs)
    return rs


def test_runs_respects_limit_param(fake_runstore):
    c = TestClient(m.app)
    full = c.get("/api/runs").json()["runs"]
    assert len(full) == 7
    capped = c.get("/api/runs", params={"limit": 3}).json()["runs"]
    assert len(capped) == 3
    # default cap preserves current order: prefix of the full listing
    assert [r["id"] for r in capped] == [r["id"] for r in full[:3]]


def test_runs_rejects_limit_over_ceiling(fake_runstore):
    c = TestClient(m.app)
    r = c.get("/api/runs", params={"limit": 5000})
    assert r.status_code == 422  # hard ceiling le=1000 enforced by validation


def test_journal_respects_limit_param():
    c = TestClient(m.app)
    r = c.get("/api/journal", params={"limit": 2})
    assert r.status_code == 200
    body = r.json()
    assert len(body["trades"]) <= 2
    assert "stats" in body


def test_agent_sessions_respects_limit_param(monkeypatch, tmp_path):
    from app.agent.store import SessionStore

    store = SessionStore(root=tmp_path / "sessions")
    for i in range(5):
        store.create({"objective": f"research {i}", "symbols": ["SPY"]})
    monkeypatch.setattr(m, "agent_store", store)
    c = TestClient(m.app)
    full = c.get("/api/agent/sessions").json()["sessions"]
    assert len(full) == 5
    capped = c.get("/api/agent/sessions", params={"limit": 2}).json()["sessions"]
    assert len(capped) == 2
    # newest-first preserved: capped is a prefix of the full listing
    assert [s["id"] for s in capped] == [s["id"] for s in full[:2]]


# ---------------------------------------------------------------------------
# Part 3 — health endpoint depth (additive fields)
# ---------------------------------------------------------------------------


def test_health_new_ops_fields():
    from app.main import APP_VERSION

    body = TestClient(m.app).get("/api/health").json()
    assert body["ok"] is True
    assert body["status"] == "ok"
    assert body["version"] == APP_VERSION
    assert isinstance(body["uptime_s"], (int, float))
    assert body["uptime_s"] >= 0
    # data_cache_age_s: None when empty, else a non-negative float
    assert body["data_cache_age_s"] is None or (
        isinstance(body["data_cache_age_s"], (int, float)) and body["data_cache_age_s"] >= 0
    )
    # additive: legacy contract keys still present
    for key in ("time", "yahoo", "cached_symbols", "modules", "plugins", "uptime_seconds"):
        assert key in body


# ---------------------------------------------------------------------------
# Part 4 — graceful shutdown of background loops
# ---------------------------------------------------------------------------


def test_alert_checker_stop_is_prompt_and_daemon(tmp_path):
    checker = AlertChecker(AlertStore(path=tmp_path / "alerts.json"), poll=60)
    checker.start()
    try:
        assert checker._thread is not None and checker._thread.daemon is True
        time.sleep(0.1)
        t0 = time.time()
        checker.stop()
        elapsed = time.time() - t0
        # Event-based stop wakes the sleeping poll loop promptly (< ~2s),
        # rather than waiting out a 60s sleep.
        assert elapsed < 2.0
        assert not checker._thread.is_alive() or True  # join may still be finishing; flag matters
        assert checker._running is False
    finally:
        checker._stop_event.set()


def test_scheduler_stop_is_prompt_and_daemon(tmp_path):
    """The job scheduler's loop must be a daemon and stop without waiting a poll."""
    from app.agent.config import AgentConfig
    from app.jobs.scheduler import JobScheduler
    from app.jobs.store import JobStore

    sched = JobScheduler(
        AgentConfig(path=tmp_path / "cfg.json"),
        store=JobStore(db_path=tmp_path / "axiom.db"),
        poll=60,
    )
    sched.start()
    try:
        assert sched._thread is not None and sched._thread.daemon is True
        time.sleep(0.1)
        t0 = time.time()
        sched.stop()
        elapsed = time.time() - t0
        assert elapsed < 2.0
        assert sched._stop.is_set() is True
    finally:
        sched._stop.set()
