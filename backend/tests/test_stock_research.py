"""Stock/event research: news breadth, gap event studies and the one-symbol brief.

These exist because the 2026-10-29 GOOGL question exposed two silent failures: the news tool
returned the general tape for a symbol query, and the model stopped before running a single
backtest. The tests below pin the deterministic parts; the report prompt itself is exercised by
the report-tool contract tests.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from app import analytics
from app.agent import news as news_mod


# ------------------------------------------------------------------ news breadth


def test_news_query_is_the_symbol_not_the_default_tape():
    assert "GOOGL" in news_mod._news_query("stock market", ["GOOGL"])
    assert "GOOGL" in news_mod._news_query("", ["GOOGL"])
    assert "earnings" in news_mod._news_query("Alphabet earnings", [])
    assert news_mod._news_query("stock market", []) == ""


def test_a_company_name_query_infers_the_ticker():
    assert "GOOGL" in news_mod._symbols_from_query("Alphabet Q3 earnings miss")
    assert news_mod._symbols_from_query("Federal Reserve rate decision") == []


def test_merge_news_prefers_relevant_readable_items_and_drops_the_tape():
    items = [
        {
            "title": "Caterpillar's earnings plunge hits these ETFs",
            "summary": "A machinery story.",
            "date": "2026-10-29 10:00",
            "link": "https://example.com/cat",
            "provider": "finnhub",
        },
        {
            "title": "Alphabet falls 13% after earnings",
            "summary": "",
            "date": "2026-10-29 11:00",
            "link": "https://example.com/googl",
            "provider": "google",
        },
        {
            "title": "Alphabet Q3 miss: what broke the stock",
            "summary": "Search revenue missed and free cash flow was negative.",
            "date": "2026-10-29 09:00",
            "link": "https://example.com/googl-q3",
            "provider": "marketaux",
        },
    ]
    out = news_mod._merge_news(items, 5, symbols=["GOOGL"])
    assert out[0]["title"].startswith("Alphabet Q3")
    assert all("Caterpillar" not in row["title"] for row in out)


def test_duckduckgo_redirects_are_unwrapped():
    wrapped = "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fstory&rut=x"
    assert news_mod._news_link(wrapped) == "https://example.com/story"
    assert news_mod._news_link("https://example.com/direct") == "https://example.com/direct"


def test_a_symbol_request_uses_the_company_feed_not_the_general_tape(monkeypatch):
    calls: list[str] = []

    monkeypatch.setattr(news_mod, "_finnhub_key", lambda: "k")
    monkeypatch.setattr(
        news_mod,
        "_finnhub_company_news",
        lambda *a, **k: calls.append("company")
        or [
            {
                "title": "Alphabet falls after earnings",
                "summary": "Search missed.",
                "date": "2026-10-29 10:00",
                "link": "https://example.com/a",
                "provider": "finnhub",
            }
        ],
    )
    monkeypatch.setattr(
        news_mod, "_finnhub_general", lambda *a, **k: calls.append("general") or []
    )
    monkeypatch.setattr(news_mod, "_marketaux_news", lambda *a, **k: [])
    monkeypatch.setattr(news_mod, "_google_news", lambda *a, **k: [])
    monkeypatch.setattr(news_mod, "_yahoo_news", lambda *a, **k: [])
    monkeypatch.setattr(news_mod, "_ddg_search", lambda *a, **k: [])

    out = news_mod.fetch_news(symbols=["GOOGL"], limit=5)
    assert calls == ["company"], "a symbol request must not fall back to the general tape"
    assert out and out[0]["title"].startswith("Alphabet")


def test_a_free_text_query_is_a_real_search(monkeypatch):
    seen: list[str] = []

    monkeypatch.setattr(news_mod, "_finnhub_key", lambda: "")
    monkeypatch.setattr(news_mod, "_marketaux_news", lambda *a, **k: [])
    monkeypatch.setattr(
        news_mod, "_google_news", lambda q, limit: seen.append(q) or []
    )
    monkeypatch.setattr(news_mod, "_yahoo_news", lambda *a, **k: [])
    monkeypatch.setattr(news_mod, "_ddg_search", lambda q, n: seen.append(q) or [])

    news_mod.fetch_news(query="Alphabet earnings drop", limit=5)
    assert any("Alphabet" in q for q in seen), seen
    assert all("stock market" not in q for q in seen), seen


# ------------------------------------------------------------------ gap event study


def _gap_frame() -> pd.DataFrame:
    n = 120
    index = pd.bdate_range("2024-01-01", periods=n)
    close = np.full(n, 100.0)
    open_ = close.copy()
    for i in (20, 50, 80):
        open_[i] = close[i - 1] * 0.88
        close[i] = open_[i] * 1.02
    # drift after each event
    for i in (20, 50, 80):
        for j in range(1, 11):
            close[i + j] = close[i] * (1.0 + 0.01 * j)
            open_[i + j] = close[i + j - 1]
    return pd.DataFrame(
        {
            "Open": open_,
            "High": np.maximum(open_, close),
            "Low": np.minimum(open_, close),
            "Close": close,
            "Volume": 1_000_000.0,
        },
        index=index,
    )


def test_gap_event_study_reports_n_and_a_wilson_interval():
    out = analytics.gap_event_study(_gap_frame(), -0.10)
    assert out["n"] == 3
    assert out["horizons"]["5"]["n"] == 3
    assert out["horizons"]["5"]["median"] > 0
    assert out["horizons"]["5"]["wilson_low"] is not None
    assert out["entry"] == "event-day close"


def test_gap_event_study_says_when_there_is_no_analog():
    out = analytics.gap_event_study(_gap_frame(), -0.50)
    assert out["n"] == 0
    assert out["horizons"]["5"]["n"] == 0
    assert "no completed analog" in out["horizons"]["5"]["note"]


# ------------------------------------------------------------------ the stock brief


def test_stock_brief_is_a_stock_session_with_the_question(monkeypatch):
    from app.agent import stock

    monkeypatch.setattr(
        "app.data.fetcher.get_quotes",
        lambda syms: [
            {
                "symbol": syms[0],
                "price": 100.0,
                "open": 95.0,
                "previous_close": 110.0,
                "day_high": 101.0,
                "day_low": 94.0,
            }
        ],
    )
    monkeypatch.setattr(
        "app.agent.tools.technicals.technicals_snapshot",
        lambda *a, **k: {
            "ok": True,
            "last_bar": "2026-10-29",
            "partial_bar": {"date": "2026-10-29", "close": 100.0},
            "levels": {"close": 100.0},
            "warnings": [],
        },
    )
    monkeypatch.setattr(
        "app.agent.news.fetch_news",
        lambda **k: [
            {
                "title": "Alphabet falls after earnings",
                "summary": "Search revenue missed.",
                "source": "CNBC",
                "date": "2026-10-29 10:00",
                "link": "https://example.com/a",
                "provider": "finnhub",
            }
        ],
    )
    monkeypatch.setattr(
        "app.agent.tools.research.t_earnings_calendar",
        lambda params: {"symbols": {"GOOGL": []}},
    )

    brief = stock.build_stock_brief("GOOGL", "Why did it fall and is it a buy?")
    assert brief["kind"] == "stock"
    assert brief["symbols"] == ["GOOGL"]
    assert brief["candidate_symbols"] == ["GOOGL"]
    assert brief["objective"] == "Why did it fall and is it a buy?"
    assert "Alphabet falls after earnings" in brief["context"]
    assert "partial_bar" in brief["context"]
    assert "TRADE PLAN" in brief["context"]


def test_the_stock_route_refuses_a_missing_symbol():
    from fastapi import HTTPException

    from app.modules.agent.router import api_stock_research

    with pytest.raises(HTTPException) as exc:
        api_stock_research({"symbol": ""}, None)
    assert exc.value.status_code == 400
    assert "symbol" in str(exc.value.detail).lower()
