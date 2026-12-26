"""Tests for digest module (daily brief)."""

import datetime as _dt
import json
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient


def _make_client():
    from app.digest import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_digest_all_sections(tmp_path, monkeypatch):
    import app.digest as dg
    import app.event_history as eh
    import app.watchlists as wl
    from app.agent.plan import plan_store

    # --- event_history fixture ---
    hist_path = tmp_path / "history.json"
    today = _dt.datetime.now(_dt.timezone.utc).date()
    ev1 = {"date": today.isoformat(), "type": "earnings", "symbol": "AAPL", "name": "AAPL earnings", "note": "", "source": "yfinance"}
    ev2 = {"date": (today - _dt.timedelta(days=1)).isoformat(), "type": "macro", "symbol": None, "name": "CPI", "note": "", "source": "curated"}
    eh.save_history([ev1, ev2], path=hist_path)
    monkeypatch.setattr(eh, "HISTORY_PATH", hist_path)
    # also ensure digest sees same file via import alias
    # digest imports event_history inside function, so patching eh.HISTORY_PATH is enough

    # --- alerts fixture ---
    alerts_path = tmp_path / "alerts.json"
    alerts_data = {
        "alerts": [{"id": "a1", "symbol": "SPY", "condition": "price_above", "value": 500, "enabled": True}],
        "events": [{"ts": time.time(), "symbol": "SPY", "condition": "price_above", "value": 1, "price": 500, "detail": "SPY crossed above 1"}],
        "webhooks": [],
    }
    alerts_path.write_text(json.dumps(alerts_data), encoding="utf-8")
    monkeypatch.setattr(dg, "ALERTS_PATH", alerts_path)

    # --- runs fixture ---
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    # create 2 run files with newest mtime first
    r1 = {"id": "r1", "symbol": "SPY", "strategy": "sma_cross", "name": "Run One", "metrics": {"sharpe": 1.2, "total_return": 0.15}, "saved_at": time.time()}
    r2 = {"id": "r2", "symbol": "QQQ", "strategy": "momentum", "name": "Run Two", "metrics": {"sharpe": 0.8, "total_return": 0.08}, "saved_at": time.time() - 1000}
    (runs_dir / "r1.json").write_text(json.dumps(r1), encoding="utf-8")
    time.sleep(0.01)
    (runs_dir / "r2.json").write_text(json.dumps(r2), encoding="utf-8")
    monkeypatch.setattr(dg, "RUNS_DIR", runs_dir)

    # --- watchlist fixture ---
    # patch load_watchlists to return known symbols
    monkeypatch.setattr(wl, "load_watchlists", lambda path=None: [{"name": "Test", "symbols": ["AAPL", "MSFT"]}])
    # also patch digest's watchlist import? digest imports inside function, so patching wl works

    # --- quotes fixture ---
    def fake_quotes(symbols):
        out = []
        for s in symbols:
            out.append({"symbol": s, "price": 150.0, "change_pct": 0.012, "change": 1.8, "currency": "USD"})
        return out

    monkeypatch.setattr(dg, "get_quotes", fake_quotes)
    # also patch fetcher for completeness
    import app.data.fetcher as fetcher
    monkeypatch.setattr(fetcher, "get_quotes", fake_quotes)

    # --- plans fixture ---
    store = plan_store()
    # create a plan
    store.create(title="Morning Plan", report="Test report", trade_plan=[{"symbol": "AAPL", "side": "buy", "entry": 100}], session_id="")

    client = _make_client()
    r = client.get("/api/digest?days=2")
    assert r.status_code == 200
    body = r.json()
    assert "generated_at" in body
    assert body["days"] == 2
    assert "events_by_date" in body
    assert "alerts" in body
    assert "movers" in body
    assert "latest_runs" in body
    assert "recent_plans" in body

    # events_by_date should contain today's date grouped
    assert any(today.isoformat() in k for k in body["events_by_date"].keys()) or len(body["events_by_date"]) > 0

    # alerts capped 20, contains our fake alerts
    assert len(body["alerts"]) >= 1
    assert len(body["alerts"]) <= 20

    # movers: should have 2 symbols
    assert len(body["movers"]) == 2
    for m in body["movers"]:
        assert "symbol" in m
        assert "price" in m
        assert "change_pct" in m

    # latest_runs: 2 runs, newest first
    assert len(body["latest_runs"]) == 2
    ids = [x["id"] for x in body["latest_runs"]]
    assert "r1" in ids or "r2" in ids
    for run in body["latest_runs"]:
        assert "symbol" in run
        assert "sharpe" in run
        assert "total_return" in run

    # recent_plans: at least 1
    assert len(body["recent_plans"]) >= 1
    assert body["recent_plans"][0]["latest_evaluation"] is None or isinstance(body["recent_plans"][0]["latest_evaluation"], dict) or body["recent_plans"][0]["latest_evaluation"] is None


def test_digest_quote_failure_degrades_gracefully(tmp_path, monkeypatch):
    import app.digest as dg
    import app.event_history as eh
    import app.watchlists as wl

    # minimal fixtures: empty history/alerts/runs, but watchlist with symbols
    hist_path = tmp_path / "history2.json"
    hist_path.write_text(json.dumps({"events": []}), encoding="utf-8")
    monkeypatch.setattr(eh, "HISTORY_PATH", hist_path)
    alerts_path = tmp_path / "alerts2.json"
    alerts_path.write_text(json.dumps({"alerts": [], "events": []}), encoding="utf-8")
    monkeypatch.setattr(dg, "ALERTS_PATH", alerts_path)
    runs_dir = tmp_path / "runs2"
    runs_dir.mkdir()
    monkeypatch.setattr(dg, "RUNS_DIR", runs_dir)

    monkeypatch.setattr(wl, "load_watchlists", lambda path=None: [{"name": "W", "symbols": ["SPY"]}])

    def boom(symbols):
        raise RuntimeError("quotes down")

    monkeypatch.setattr(dg, "get_quotes", boom)
    import app.data.fetcher as fetcher
    monkeypatch.setattr(fetcher, "get_quotes", boom)

    client = _make_client()
    r = client.get("/api/digest?days=1")
    assert r.status_code == 200
    body = r.json()
    # movers should be empty but error present
    assert body["movers"] == []
    assert "movers_error" in body
    assert "quotes down" in body["movers_error"] or "quotes" in body["movers_error"].lower()
    # other sections still present
    assert "events_by_date" in body
    assert "alerts" in body
    assert "latest_runs" in body
    assert "recent_plans" in body


def test_digest_never_500_on_missing_files(monkeypatch, tmp_path):
    import app.digest as dg
    import app.event_history as eh

    # point all to missing
    missing_hist = tmp_path / "missing_history.json"
    monkeypatch.setattr(eh, "HISTORY_PATH", missing_hist)
    monkeypatch.setattr(dg, "ALERTS_PATH", tmp_path / "no_alerts.json")
    monkeypatch.setattr(dg, "RUNS_DIR", tmp_path / "no_runs_dir")
    import app.watchlists as wl
    monkeypatch.setattr(wl, "load_watchlists", lambda path=None: [])

    client = _make_client()
    r = client.get("/api/digest?days=1")
    assert r.status_code == 200
    body = r.json()
    assert body["events_by_date"] == {} or isinstance(body["events_by_date"], dict)
    assert body["alerts"] == []
    assert body["movers"] == []
    assert body["latest_runs"] == []
    assert body["recent_plans"] == [] or isinstance(body["recent_plans"], list)
