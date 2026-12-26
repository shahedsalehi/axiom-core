"""T4.3 observability — health depth + metrics + bucketing + JSON log opt-in."""

from __future__ import annotations

import platform
import re
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app, _bucket_path, _request_counts, _counts_lock


@pytest.fixture(autouse=True)
def _clear_counts():
    with _counts_lock:
        _request_counts.clear()
    yield
    with _counts_lock:
        _request_counts.clear()


def test_health_keeps_existing_fields():
    c = TestClient(app)
    r = c.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    # existing contract byte-compatible
    assert body["status"] == "ok"
    assert isinstance(body["time"], (int, float))
    assert "yahoo" in body and isinstance(body["yahoo"], dict)
    assert "cached_symbols" in body and isinstance(body["cached_symbols"], int)


def test_health_new_fields_present_and_types():
    c = TestClient(app)
    body = c.get("/api/health").json()
    # modules
    assert "modules" in body
    assert isinstance(body["modules"]["count"], int)
    assert isinstance(body["modules"]["names"], list)
    assert body["modules"]["count"] == len(body["modules"]["names"])
    # plugins
    assert "plugins" in body
    assert isinstance(body["plugins"]["loaded"], list)
    assert isinstance(body["plugins"]["tiers"], dict)
    assert isinstance(body["plugins"]["count"], int)
    assert body["plugins"]["count"] == len(body["plugins"]["loaded"])
    # uptime + python_version
    assert "uptime_seconds" in body
    assert isinstance(body["uptime_seconds"], (int, float))
    assert body["uptime_seconds"] >= 0
    assert body["python_version"] == platform.python_version()
    assert re.match(r"^\d+\.\d+\.\d+", body["python_version"])


def test_health_modules_matches_registry():
    from app.main import _module_registry

    expected = sorted(m.name for m in _module_registry.list())
    body = TestClient(app).get("/api/health").json()
    assert sorted(body["modules"]["names"]) == expected
    assert body["modules"]["count"] == len(expected)


def test_health_plugins_tiers_shape():
    body = TestClient(app).get("/api/health").json()
    for slug in body["plugins"]["loaded"]:
        assert slug in body["plugins"]["tiers"]
        assert body["plugins"]["tiers"][slug] in ("core", "optional")


def test_health_uptime_increases():
    b1 = TestClient(app).get("/api/health").json()["uptime_seconds"]
    time.sleep(0.02)
    b2 = TestClient(app).get("/api/health").json()["uptime_seconds"]
    assert b2 >= b1


def test_metrics_prometheus_format():
    c = TestClient(app)
    # hit a couple endpoints so counters are non-empty
    c.get("/api/health")
    c.get("/api/health")
    r = c.get("/api/metrics")
    assert r.status_code == 200
    assert "text/plain" in r.headers["content-type"]
    text = r.text
    # help/type lines present
    assert "axiom_uptime_seconds" in text
    assert "axiom_module_count" in text
    assert "axiom_plugin_loaded_total" in text
    assert "axiom_request_total" in text
    assert "# HELP axiom_uptime_seconds" in text
    assert "# TYPE axiom_uptime_seconds gauge" in text
    assert "# HELP axiom_module_count" in text
    assert "# TYPE axiom_request_total counter" in text
    # values are numeric
    assert re.search(r"axiom_uptime_seconds \d+(\.\d+)?", text)
    assert re.search(r"axiom_module_count \d+", text)
    # request total has labels
    assert re.search(r'axiom_request_total\{method="GET",path="/api/health"\} \d+', text)


def test_metrics_plugin_lines_when_loaded():
    text = TestClient(app).get("/api/metrics").text
    # plugin lines are optional when no plugins loaded, but when present they must have slug+tier
    for line in text.splitlines():
        if line.startswith("axiom_plugin_loaded_total{"):
            assert re.match(r'axiom_plugin_loaded_total\{slug="[^"]+",tier="(core|optional)"\} 1', line)


def test_metrics_module_count_matches_health():
    c = TestClient(app)
    health = c.get("/api/health").json()
    metrics = c.get("/api/metrics").text
    m = re.search(r"axiom_module_count (\d+)", metrics)
    assert m is not None
    assert int(m.group(1)) == health["modules"]["count"]


def test_middleware_buckets_to_two_segments():
    # direct helper
    assert _bucket_path("/api/health") == "/api/health"
    assert _bucket_path("/api/health?x=1") == "/api/health"
    assert _bucket_path("/api/runs/abc123") == "/api/runs"
    assert _bucket_path("/api/data/SPY") == "/api/data"
    assert _bucket_path("/api/agent/sessions/xyz") == "/api/agent"
    assert _bucket_path("/api/backtest/sweep") == "/api/backtest"
    assert _bucket_path("/other/path/here") == "/other"


def test_middleware_counts_bucketed_paths():
    c = TestClient(app)
    # two different symbols must bucket to same /api/data label
    c.get("/api/health")
    c.get("/api/health")
    # use a known endpoint that exists even without data: /api/universe
    c.get("/api/universe")
    # hit data endpoints that will 404 but still counted
    c.get("/api/data/SPY")
    c.get("/api/data/AAPL")
    text = c.get("/api/metrics").text
    # extract request totals
    def cnt(path):
        m = re.search(r'axiom_request_total\{method="GET",path="' + re.escape(path) + r'"\} (\d+)', text)
        return int(m.group(1)) if m else 0

    # health was hit at least 2 times (plus the metrics request itself is GET /api/metrics)
    assert cnt("/api/health") >= 2
    # data bucket aggregates both symbols
    assert cnt("/api/data") >= 2
    # universe hit
    assert cnt("/api/universe") >= 1


def test_metrics_uptime_matches_health_uptime_reasonably():
    c = TestClient(app)
    h = c.get("/api/health").json()["uptime_seconds"]
    txt = c.get("/api/metrics").text
    m = re.search(r"axiom_uptime_seconds (\d+(?:\.\d+)?)", txt)
    assert m is not None
    mu = float(m.group(1))
    # within a couple seconds
    assert abs(mu - h) < 5.0


def test_json_log_formatter_exists_and_gated():
    # formatter class is only installed when env var set; the gate now lives in
    # app.core.config (central settings) and main.py consumes it via get_settings()
    import pathlib

    app = pathlib.Path(__file__).resolve().parents[1] / "app"
    src = (app / "main.py").read_text(encoding="utf-8")
    assert "_JsonFormatter" in src
    assert "get_settings().log_json" in src
    cfg = (app / "core" / "config.py").read_text(encoding="utf-8")
    assert "AXIOM_LOG_JSON" in cfg
    assert 'os.getenv(ENV_LOG_JSON) == "1"' in cfg
