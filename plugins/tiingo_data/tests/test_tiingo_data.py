from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from tiingo_data import TiingoDataPlugin, _tiingo_symbol


@dataclass
class _FakeResp:
    status_code: int
    payload: Any

    def json(self) -> Any:
        return self.payload


class _FakeHTTP:
    def __init__(self, routes: dict[str, _FakeResp]):
        self.routes = routes
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResp:
        self.calls.append((url, kwargs))
        for prefix, resp in self.routes.items():
            if prefix in url:
                return resp
        return _FakeResp(404, [])


class _FakeCtx:
    def __init__(self, config: dict[str, Any] | None = None, http: _FakeHTTP | None = None):
        self.config = dict(config or {})
        self.http = http or _FakeHTTP({})


def test_symbol_normalization():
    assert _tiingo_symbol("msft") == "MSFT"
    assert _tiingo_symbol("BRK.B") == "BRK-B"
    assert _tiingo_symbol("BF.B") == "BF-B"
    assert _tiingo_symbol("^GSPC") is None
    assert _tiingo_symbol("BTC-USD") is None
    assert _tiingo_symbol("RY.TO") is None
    assert _tiingo_symbol("ES=F") is None


def test_unconfigured_returns_none(monkeypatch):
    monkeypatch.delenv("TIINGO_API_KEY", raising=False)
    plug = TiingoDataPlugin()
    plug.setup(_FakeCtx(config={}))

    assert plug.fetch_bars("MSFT") is None
    assert plug.fetch_quote("MSFT") is None
    assert plug.fetch_news_items(["MSFT"]) is None

    res = plug.cmd_quote(plug.ctx, {"symbol": "MSFT"})
    assert res["ok"] is False
    assert res["configured"] is False


def test_fetch_bars_parses_adjusted_and_raw():
    http = _FakeHTTP(
        {
            "/tiingo/daily/BRK-B/prices": _FakeResp(
                200,
                [
                    {
                        "date": "2026-12-21T00:00:00+00:00",
                        "open": 450.0,
                        "high": 455.0,
                        "low": 448.0,
                        "close": 454.0,
                        "volume": 1000000,
                        "adjOpen": 450.0,
                        "adjHigh": 455.0,
                        "adjLow": 448.0,
                        "adjClose": 454.0,
                        "adjVolume": 1000000,
                    }
                ],
            )
        }
    )
    plug = TiingoDataPlugin()
    plug.setup(_FakeCtx(config={"api_key": "tok_test"}, http=http))

    df = plug.fetch_bars("BRK.B", start="2026-12-01", end="2026-12-22", auto_adjust=True)
    assert isinstance(df, pd.DataFrame)
    assert not df.empty
    assert df.index.tz is None
    assert list(df.columns) == [
        "Open",
        "High",
        "Low",
        "Close",
        "Volume",
        "OpenRaw",
        "HighRaw",
        "LowRaw",
        "CloseRaw",
    ]
    assert df.iloc[0]["Close"] == 454.0
    assert df.iloc[0]["CloseRaw"] == 454.0
    # Token sent via Authorization header, never query string
    _url, kw = http.calls[0]
    assert kw["headers"]["Authorization"] == "Token tok_test"


def test_fetch_quote_and_cmd_quote():
    http = _FakeHTTP(
        {
            "/iex/MSFT": _FakeResp(
                200,
                [
                    {
                        "ticker": "MSFT",
                        "tngoLast": 420.5,
                        "prevClose": 425.0,
                        "open": 424.0,
                        "high": 426.0,
                        "low": 419.0,
                        "volume": 123456,
                    }
                ],
            )
        }
    )
    plug = TiingoDataPlugin()
    plug.setup(_FakeCtx(config={"api_key": "tok_test", "use_iex_quotes": True}, http=http))

    q = plug.fetch_quote("MSFT")
    assert q is not None
    assert q["price"] == 420.5
    assert q["change"] == -4.5
    assert q["change_pct"] == round(420.5 / 425.0 - 1.0, 5)
    assert q["source"] == "tiingo_iex"

    cmd = plug.cmd_quote(plug.ctx, {"symbol": "MSFT"})
    assert cmd["ok"] is True
    assert cmd["quote"]["price"] == 420.5


def test_ui_spec_valid():
    plug = TiingoDataPlugin()
    plug.setup(_FakeCtx(config={}))
    spec = plug.ui_spec(plug.ctx)
    assert spec["title"] == "Tiingo Market Data"
    assert len(spec["blocks"]) == 2
