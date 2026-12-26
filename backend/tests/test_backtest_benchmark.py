"""The daily backtest must use and identify the comparison the caller requested."""

import pandas as pd
import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def desk(monkeypatch):
    from app import main

    dates = pd.bdate_range("2024-01-02", periods=6)
    closes = [100, 102, 104, 106, 108, 110]
    equity = pd.DataFrame({column: closes for column in ("Open", "High", "Low", "Close")}, index=dates)
    equity["Volume"] = 1000
    comparison = pd.DataFrame(
        {"Close": [999, 200, 196, 192, 188, 184, 180]},
        index=dates.insert(0, dates[0] - pd.Timedelta(days=1)).tz_localize("America/New_York"),
    )
    invalid_close = comparison.copy()
    invalid_close.iloc[3, 0] = 0
    frames = {
        "TEST": equity,
        "BADOPEN": equity.assign(Open=equity["Open"].where(equity.index != dates[2])),
        "BADCLOSE": equity.assign(Close=equity["Close"].where(equity.index != dates[2])),
        "INDEX": comparison,
        "GAPPED": comparison.drop(comparison.index[3]),
        "INVALID": invalid_close,
        "DUPLICATE": pd.concat([comparison, comparison.iloc[[3]]]),
    }
    calls = []

    def get_data(symbol, start, end, auto_fetch):
        calls.append(symbol)
        return frames[symbol]

    monkeypatch.setattr(main, "get_data", get_data)
    monkeypatch.setattr(main, "_record_user_experiment", lambda *args: None)
    return TestClient(main.app), calls


def backtest(client, **fields):
    return client.post("/api/backtest", json={
        "symbol": "TEST",
        "strategy": "buy_and_hold",
        "initial_capital": 1000,
        **fields,
    })


def test_named_benchmark_drives_the_curve_and_relative_metrics(desk):
    client, calls = desk
    response = backtest(client, benchmark=" index ")
    assert response.status_code == 200, response.text
    result = response.json()
    assert calls == ["TEST", "INDEX"]
    assert result["benchmark_symbol"] == "INDEX"
    assert result["data_coverage"]["benchmark"]["first_session"] == "2024-01-02"
    assert result["data_coverage"]["benchmark"]["bars"] == 6
    assert [row["benchmark"] for row in result["equity_curve"]] == [1000, 980, 960, 940, 920, 900]
    assert result["yearly"][0]["benchmark"] == pytest.approx(-0.1)
    assert result["metrics"]["ann_benchmark_return"] < 0


@pytest.mark.parametrize("fields", [{}, {"benchmark": " test "}])
def test_same_symbol_benchmark_reuses_traded_bars(desk, fields):
    client, calls = desk
    response = backtest(client, **fields)
    assert response.status_code == 200, response.text
    assert calls == ["TEST"]
    assert response.json()["benchmark_symbol"] == "TEST"
    assert response.json()["equity_curve"][-1]["benchmark"] == 1100


@pytest.mark.parametrize(
    ("ticker", "detail"),
    [
        ("GAPPED", "Benchmark GAPPED has no valid close for 2024-01-04."),
        ("INVALID", "Benchmark INVALID has no valid close for 2024-01-04."),
        ("DUPLICATE", "Benchmark DUPLICATE contains duplicate session dates."),
    ],
)
def test_invalid_benchmark_series_fails_without_fill_or_fallback(desk, ticker, detail):
    client, _ = desk
    response = backtest(client, benchmark=ticker)
    assert response.status_code == 400
    assert response.json()["detail"] == detail


def test_invalid_benchmark_ticker_never_reaches_data_provider(desk):
    client, calls = desk
    response = backtest(client, benchmark="invalid ticker")
    assert response.status_code == 400
    assert calls == []


@pytest.mark.parametrize(
    ("symbol", "execution", "column"),
    [("BADOPEN", "next_open", "open"), ("BADCLOSE", "close", "close"),
     ("BADCLOSE", "next_open", "close")],
)
def test_invalid_strategy_price_returns_a_date_specific_error(desk, symbol, execution, column):
    client, _ = desk
    response = backtest(client, symbol=symbol, execution=execution)
    assert response.status_code == 400
    assert response.json()["detail"] == f"{symbol} has no valid {column} price at 2024-01-04 00:00:00."


def test_close_mode_can_use_a_bar_without_an_open(desk):
    client, _ = desk
    response = backtest(client, symbol="BADOPEN", execution="close")
    assert response.status_code == 200, response.text


def test_walk_forward_refit_api_applies_training_fraction(monkeypatch):
    from app import main

    dates = pd.bdate_range("2024-01-02", periods=241)
    closes = range(100, 100 + len(dates))
    frame = pd.DataFrame({column: closes for column in ("Open", "High", "Low", "Close")}, index=dates)
    frame["Volume"] = 1000
    monkeypatch.setattr(main, "get_data", lambda *args, **kwargs: frame)
    monkeypatch.setattr(main, "_record_user_experiment", lambda *args: None)
    client = TestClient(main.app)
    for fraction in (0.3, 0.6):
        response = client.post("/api/backtest/walkforward-refit", json={
            "symbol": "TEST", "strategy": "sma_cross", "strategy_params": {"slow": 12},
            "param_key": "fast", "values": [4, 8], "train_frac": fraction,
        })
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["train_frac"] == fraction
        assert data["windows"][0]["test_start"] == str(dates[int(len(dates) * fraction)].date())
