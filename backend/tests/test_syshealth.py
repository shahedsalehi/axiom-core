"""Tests for syshealth module (one-call desk status)."""

import datetime as _dt
import json
import time


from fastapi import FastAPI
from fastapi.testclient import TestClient


def _make_client():
    from app.syshealth import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_uptime_positive():

    client = _make_client()
    r = client.get("/api/system/health")
    assert r.status_code == 200
    body = r.json()
    assert "uptime_seconds" in body
    assert body["uptime_seconds"] > 0
    assert "data" in body
    assert "connectivity" in body
    assert "paper" in body
    assert "scheduler" in body


def test_data_parsing_fixture(tmp_path, monkeypatch):
    import app.syshealth as sh

    # fixture _meta.json with 2 symbols, one fresh, one stale
    today = _dt.date.today().isoformat()
    old = (_dt.date.today() - _dt.timedelta(days=10)).isoformat()
    now = time.time()
    meta = {
        "AAPL": {"last_bar": today, "bar_span": {"start": "2020-01-01", "end": today, "rows": 100}, "last_fetch": now, "source": "yahoo"},
        "OLD": {"last_bar": old, "bar_span": {"start": "2020-01-01", "end": old, "rows": 50}, "last_fetch": now - 3600, "source": "yahoo"},
    }
    p = tmp_path / "_meta.json"
    p.write_text(json.dumps(meta), encoding="utf-8")
    monkeypatch.setattr(sh, "META_PATH", p)

    client = _make_client()
    r = client.get("/api/system/health")
    assert r.status_code == 200
    body = r.json()
    data = body["data"]
    assert data["symbols_cached"] == 2
    assert "AAPL" in data["per_symbol"]
    assert "OLD" in data["per_symbol"]
    assert data["per_symbol"]["AAPL"]["last_bar"] == today
    assert data["per_symbol"]["OLD"]["last_bar"] == old
    assert data["per_symbol"]["AAPL"]["age_hours"] is not None
    # stale_symbols should contain OLD (>72h)
    assert "OLD" in data["stale_symbols"]
    assert "AAPL" not in data["stale_symbols"]


def test_stale_detection_72h_rule(tmp_path, monkeypatch):
    import app.syshealth as sh

    today = _dt.date.today()
    stale_date = (today - _dt.timedelta(days=4)).isoformat()
    fresh_date = (today - _dt.timedelta(days=1)).isoformat()
    now = time.time()
    meta = {
        "FRESH": {"last_bar": fresh_date, "last_fetch": now, "source": "yahoo"},
        "STALE": {"last_bar": stale_date, "last_fetch": now, "source": "yahoo"},
    }
    p = tmp_path / "_meta.json"
    p.write_text(json.dumps(meta), encoding="utf-8")
    monkeypatch.setattr(sh, "META_PATH", p)

    body = sh.api_system_health()
    assert "STALE" in body["data"]["stale_symbols"]
    assert "FRESH" not in body["data"]["stale_symbols"]


def test_missing_files_graceful(tmp_path, monkeypatch):
    import app.syshealth as sh

    # point to nonexistent files
    missing_meta = tmp_path / "no_meta.json"
    missing_paper = tmp_path / "no_paper.json"
    monkeypatch.setattr(sh, "META_PATH", missing_meta)
    monkeypatch.setattr(sh, "PAPER_PATH", missing_paper)

    # also ensure connectivity doesn't 500 — patch get_monitor to raise
    # we test graceful defaults by calling the endpoint
    client = _make_client()
    r = client.get("/api/system/health")
    assert r.status_code == 200
    body = r.json()
    assert body["data"]["symbols_cached"] == 0
    assert body["data"]["stale_symbols"] == []
    assert body["data"]["per_symbol"] == {}
    # paper should report exists False, configured maybe false
    assert "paper" in body
    assert body["paper"]["exists"] is False
    # connectivity should still be present
    assert "connectivity" in body
    # scheduler should still be present
    assert "scheduler" in body
    assert "enabled_schedules" in body["scheduler"]


def test_paper_configured_flag(tmp_path, monkeypatch):
    import app.syshealth as sh

    # paper file with one entry, mtime recent
    paper_file = tmp_path / "paper.json"
    paper_file.write_text(json.dumps({"entries": [{"symbol": "SPY"}]}), encoding="utf-8")
    monkeypatch.setattr(sh, "PAPER_PATH", paper_file)
    # also need meta empty to avoid interference
    meta = tmp_path / "_meta.json"
    meta.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setattr(sh, "META_PATH", meta)

    body = sh.api_system_health()
    assert body["paper"]["exists"] is True
    assert body["paper"]["entries"] == 1
    assert "configured" in body["paper"]
    assert isinstance(body["paper"]["configured"], bool)


def test_scheduler_counts_enabled(tmp_path, monkeypatch):
    """Health now reports the job scheduler, not the legacy per-session schedules."""
    import app.syshealth as sh
    from app.jobs.store import job_store

    jobs = job_store()
    jobs.create(
        {
            "name": "on",
            "schedule_kind": "interval",
            "schedule_expr": "24h",
            "job_kind": "report",
            "payload": {"kind": "morning"},
        }
    )
    jobs.create(
        {
            "name": "off",
            "schedule_kind": "interval",
            "schedule_expr": "24h",
            "job_kind": "report",
            "payload": {"kind": "weekly"},
            "enabled": False,
        }
    )
    # also point meta to empty to avoid noise
    meta = tmp_path / "_meta2.json"
    meta.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setattr(sh, "META_PATH", meta)
    paper = tmp_path / "paper2.json"
    monkeypatch.setattr(sh, "PAPER_PATH", paper)

    body = sh.api_system_health()
    scheduler = body["scheduler"]
    assert scheduler["jobs"] == 2
    assert scheduler["enabled_jobs"] == 1
    # The legacy key survives with the same meaning, so an existing dashboard works.
    assert scheduler["enabled_schedules"] == 1
    assert scheduler["failed_runs"] == 0
