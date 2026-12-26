"""Integration tests for @data_provider plugin hooks in fetcher/news and tiingo_data."""

from __future__ import annotations

import pandas as pd
import pytest

from app.agent import news as news_mod
from app.core import plugin_registry
from app.data import fetcher as fetcher_mod
from app.data.local_cache import LocalCache
from app.ext import loader, verifier


def test_tiingo_data_passes_strict_verifier():
    root = plugin_registry.plugins_root()
    receipt = verifier.verify_plugin(root / "tiingo_data", strict=True, write_receipt=False)
    assert receipt["ok"] is True, f"tiingo_data failed strict verify: {receipt['errors']}"


def test_fetcher_uses_bars_provider_and_falls_back(tmp_path, monkeypatch):
    sample_df = pd.DataFrame(
        {
            "Open": [100.0, 101.0],
            "High": [102.0, 103.0],
            "Low": [99.0, 100.5],
            "Close": [101.5, 102.5],
            "Volume": [1000.0, 1200.0],
            "OpenRaw": [100.0, 101.0],
            "HighRaw": [102.0, 103.0],
            "LowRaw": [99.0, 100.5],
            "CloseRaw": [101.5, 102.5],
        },
        index=pd.to_datetime(["2026-12-18", "2026-12-21"]),
    )

    # 1. Plugin handles MSFT -> Yahoo must NOT be called
    monkeypatch.setattr(
        loader,
        "get_data_providers",
        lambda: {
            "tiingo_bars": {
                "slug": "tiingo_data",
                "name": "tiingo_bars",
                "kind": "bars",
                "handler": lambda symbol, start, end, auto_adjust: sample_df if symbol == "MSFT" else None,
            }
        },
    )
    f = fetcher_mod.DataFetcher(cache=LocalCache(tmp_path))
    yahoo_calls = []

    def fake_yahoo(symbol, start, end, auto_adjust):
        yahoo_calls.append(symbol)
        return sample_df[["Open", "High", "Low", "Close", "Volume"]].copy()

    monkeypatch.setattr(f, "_download_yahoo", fake_yahoo)

    out = f.fetch("MSFT", start="2026-12-01", end="2026-12-22", force=True)
    assert len(out) == 2
    assert yahoo_calls == []
    assert f.cache.get_meta("MSFT").get("source") == "tiingo_bars"

    # 2. Unsupported symbol (^GSPC) returns None -> falls back to Yahoo
    out2 = f.fetch("^GSPC", start="2026-12-01", end="2026-12-22", force=True)
    assert len(out2) == 2
    assert yahoo_calls == ["^GSPC"]

    # 3. Plugin raising an error -> recorded and falls back to Yahoo
    monkeypatch.setattr(
        loader,
        "get_data_providers",
        lambda: {
            "broken_bars": {
                "slug": "broken",
                "name": "broken_bars",
                "kind": "bars",
                "handler": lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")),
            }
        },
    )
    out3 = f.fetch("AAPL", start="2026-12-01", end="2026-12-22", force=True)
    assert len(out3) == 2
    assert yahoo_calls == ["^GSPC", "AAPL"]


def test_quote_row_uses_quotes_provider_and_falls_back(monkeypatch):
    monkeypatch.setattr(
        loader,
        "get_data_providers",
        lambda: {
            "tiingo_quotes": {
                "slug": "tiingo_data",
                "name": "tiingo_quotes",
                "kind": "quotes",
                "handler": lambda symbol: (
                    {"price": 420.5, "previous_close": 425.0, "source": "tiingo_iex"}
                    if symbol == "MSFT"
                    else None
                ),
            }
        },
    )
    row = fetcher_mod._fetch_quote_row("MSFT")
    assert row["price"] == 420.5
    assert row["source"] == "tiingo_iex"
    assert row["change"] == -4.5
    assert row["retrieved_at"].endswith("Z")

    # Fallback check: plugin returns None -> Yahoo path runs
    class _FakeTicker:
        fast_info = {"last_price": 55.0, "previous_close": 50.0, "currency": "USD"}

    monkeypatch.setattr(fetcher_mod.yf, "Ticker", lambda sym: _FakeTicker())
    fallback = fetcher_mod._fetch_quote_row("^GSPC")
    assert fallback["price"] == 55.0


def test_fetch_news_merges_plugin_news_and_ignores_errors(monkeypatch):
    monkeypatch.setattr(news_mod, "_finnhub_key", lambda: "")
    monkeypatch.setattr(news_mod, "_marketaux_news", lambda *a, **kw: [])
    monkeypatch.setattr(news_mod, "_google_news", lambda *a, **kw: [])
    monkeypatch.setattr(news_mod, "_yahoo_news", lambda *a, **kw: [])
    monkeypatch.setattr(news_mod, "_ddg_search", lambda *a, **kw: [])

    monkeypatch.setattr(
        loader,
        "get_data_providers",
        lambda: {
            "tiingo_news": {
                "slug": "tiingo_data",
                "name": "tiingo_news",
                "kind": "news",
                "handler": lambda symbols, query, limit: [
                    {
                        "title": "Microsoft posts cloud beat",
                        "url": "https://example.com/msft-beat",
                        "published_at": "2026-12-23T18:00:00Z",
                        "source": "reuters",
                        "summary": "Azure revenue accelerated.",
                        "symbols": ["MSFT"],
                    }
                ],
            },
            "broken_news": {
                "slug": "broken",
                "name": "broken_news",
                "kind": "news",
                "handler": lambda **kw: (_ for _ in ()).throw(RuntimeError("down")),
            },
        },
    )

    items = news_mod.fetch_news(query="MSFT", symbols=["MSFT"], limit=10)
    assert any(it.get("title") == "Microsoft posts cloud beat" for it in items)
    hit = next(it for it in items if it.get("title") == "Microsoft posts cloud beat")
    assert hit["link"] == "https://example.com/msft-beat"
    assert hit["provider"] == "tiingo_news"
    assert "MSFT" in hit["related"]


def test_plugin_providers_returns_empty_on_loader_error(monkeypatch):
    def boom():
        raise RuntimeError("loader broken")

    monkeypatch.setattr(loader, "get_data_providers", boom)
    assert fetcher_mod._plugin_providers("bars") == []
    assert news_mod._plugin_news(["MSFT"], "MSFT", 5) == []
    assert pytest.approx(1.0) == 1.0
