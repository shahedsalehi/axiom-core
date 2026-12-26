"""Strategy builder tests (Feature #1): parser, validator, and the /api/strategy
parse endpoint. The TestClient test is guarded on httpx (not installed here);
an endpoint test that calls the handler directly always runs (repo convention)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app.strategy_builder import build_rules, parse_strategy, validate


# ---------- parse_strategy ----------


def test_parse_rsi_threshold():
    r = parse_strategy("buy SPY when RSI(14) < 30, sell when RSI > 70")
    assert r["ok"] is True
    spec = r["spec"]
    assert len(spec["entry"]) == 1
    e = spec["entry"][0]
    assert e["type"] == "indicator"
    assert e["indicator"] == "rsi"
    assert e["period"] == 14
    assert e["operator"] == "<"
    assert e["value"] == 30.0
    assert len(spec["exit"]) == 1
    x = spec["exit"][0]
    assert x["indicator"] == "rsi"
    assert x["operator"] == ">"
    assert x["value"] == 70.0


def test_parse_sma_close():
    r = parse_strategy("buy when price above the 200-day SMA")
    assert r["ok"] is True
    c = r["spec"]["entry"][0]
    assert c["type"] == "price_vs_ma"
    assert c["indicator"] == "sma"
    assert c["period"] == 200
    assert c["operator"] == ">"


def test_parse_and_grouping():
    r = parse_strategy("buy when RSI(14) < 30 and price above SMA(200)")
    assert r["ok"] is True
    entry = r["spec"]["entry"]
    assert len(entry) == 2
    kinds = {c["type"] for c in entry}
    assert kinds == {"indicator", "price_vs_ma"}


def test_parse_or_grouping():
    r = parse_strategy("buy when RSI(14) < 30 or price below SMA(100)")
    assert r["ok"] is True
    assert len(r["spec"]["entry"]) == 2


def test_parse_target_stop():
    r = parse_strategy("buy when RSI(14) < 30, target 5%, stop 3%")
    assert r["ok"] is True
    spec = r["spec"]
    assert spec["target"]["pct"] == pytest.approx(0.05)
    assert spec["stop"]["pct"] == pytest.approx(0.03)


def test_parse_ma_cross():
    r = parse_strategy("buy when SMA(20) crosses above SMA(50), sell when SMA(20) below SMA(50)")
    assert r["ok"] is True
    e = r["spec"]["entry"][0]
    assert e["type"] == "ma_cross"
    assert e["fast"] == "sma"
    assert e["fast_period"] == 20
    assert e["slow"] == "sma"
    assert e["slow_period"] == 50


def test_parse_unparseable_returns_ok_false():
    r = parse_strategy("totally unrelated gibberish sentence here")
    assert r["ok"] is False
    assert r["error"]


def test_parse_empty_returns_ok_false():
    r = parse_strategy("")
    assert r["ok"] is False


# ---------- validate ----------


def test_validate_missing_exit_still_ok():
    v = validate({"entry": [{"type": "indicator", "indicator": "rsi", "operator": "<", "value": 30}], "exit": []})
    assert v["ok"] is True
    assert any("No exit" in w for w in v["warnings"])


def test_validate_empty_not_ok():
    v = validate({"entry": [], "exit": []})
    assert v["ok"] is False


def test_validate_non_mapping_not_ok():
    v = validate("not a dict")
    assert v["ok"] is False


# ---------- build_rules -> engine shape ----------


def test_build_rules_engine_shape():
    from app.engine.engine import BacktestConfig, run_backtest
    from app.engine.strategies import get_strategy

    r = parse_strategy("buy when RSI(14) < 30 and price above SMA(200), target 5%, stop 3%")
    assert r["ok"] is True
    rules = build_rules(r["spec"])
    assert rules["strategy"] == "builder_rules"
    assert isinstance(rules["strategy_params"]["entry"], list)
    assert rules["strategy_params"]["exit"] == []
    assert rules["risk_params"]["stop_loss_pct"] == pytest.approx(0.03)
    assert rules["risk_params"]["take_profit_pct"] == pytest.approx(0.05)

    cls = get_strategy(rules["strategy"])
    assert cls is not None

    rng = np.random.default_rng(7)
    idx = pd.bdate_range("2020-01-01", periods=400)
    close = 100.0 * np.cumprod(1 + rng.normal(0.0005, 0.01, 400))
    df = pd.DataFrame(
        {
            "Open": close * (1 + rng.normal(0, 0.002, 400)),
            "High": close * (1 + rng.normal(0.002, 0.003, 400)),
            "Low": close * (1 - rng.normal(0.002, 0.003, 400)),
            "Close": close,
            "Volume": rng.integers(1_000_000, 5_000_000, 400),
        },
        index=idx,
    )
    cfg = BacktestConfig(
        symbol="TEST",
        strategy=rules["strategy"],
        strategy_params=rules["strategy_params"],
        risk_params=rules["risk_params"],
        start="2020-01-01",
        end="2021-08-01",
    )
    res = run_backtest(df, cfg)
    assert res.metrics["final_equity"] > 0
    assert "total_return" in res.metrics


# ---------- endpoint (handler called directly + TestClient when httpx present) ----------


@pytest.fixture
def app_main(monkeypatch):
    import app.main as main

    # Ensure no network: stub get_data to return synthetic bars.
    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2020-01-01", periods=300)
    close = 100.0 * np.cumprod(1 + rng.normal(0.0004, 0.01, 300))
    df = pd.DataFrame(
        {
            "Open": close * (1 + rng.normal(0, 0.002, 300)),
            "High": close * (1 + rng.normal(0.002, 0.003, 300)),
            "Low": close * (1 - rng.normal(0.002, 0.003, 300)),
            "Close": close,
            "Volume": rng.integers(1_000_000, 5_000_000, 300),
        },
        index=idx,
    )

    monkeypatch.setattr("app.main.get_data", lambda *a, **k: df)
    return main


def test_endpoint_parse_direct(app_main):
    body = app_main.api_strategy_parse({"text": "buy when RSI(14) < 30, sell when RSI > 70"})
    assert body["ok"] is True
    assert body["error"] is None
    assert body["spec"]["entry"][0]["indicator"] == "rsi"
    assert isinstance(body["spec"]["entry"], list)


def test_endpoint_parse_unparseable_direct(app_main):
    body = app_main.api_strategy_parse({"text": "no rules here whatsoever"})
    assert body["ok"] is False
    assert body["error"]


def test_endpoint_run_direct(app_main):
    body = app_main.api_strategy_run(
        {"text": "buy when RSI(14) < 30 and price above SMA(200), target 5%, stop 3%"}
    )
    assert body["ok"] is True
    assert body["error"] is None
    res = body["result"]
    assert res is not None
    assert "total_return" in res["metrics"]
    assert isinstance(res["equity_curve"], list)
    assert res["trades"] is not None
    # target/stop mapped to risk params
    assert body["rules"]["risk_params"]["stop_loss_pct"] == pytest.approx(0.03)


def test_endpoint_parse_via_testclient(app_main):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    client = TestClient(app_main.app)
    resp = client.post("/api/strategy/parse", json={"text": "buy when RSI(14) < 30"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["spec"]["entry"][0]["indicator"] == "rsi"
