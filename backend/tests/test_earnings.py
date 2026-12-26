"""Unit tests for the earnings + news AI summaries module (feature #3).

Mocks the news fetch and the LLM call so no network / real provider is hit.
"""

from __future__ import annotations

import pytest

from app import earnings


def _news_items():
    return [
        {
            "title": "ACME beats Q2 earnings on Jan 30 2025, raises guidance",
            "source": "Yahoo",
            "date": "2025-01-30 09:00",
            "link": "https://example.com/1",
            "summary": "ACME beat EPS estimates and raised full-year guidance.",
        },
        {
            "title": "ACME announces new product line",
            "source": "Reuters",
            "date": "2025-01-28 11:00",
            "link": "https://example.com/2",
            "summary": "ACME expands into adjacent market.",
        },
    ]


@pytest.fixture(autouse=True)
def _clear_cache():
    earnings._SENTIMENT_CACHE.clear()
    yield


# ---------- recent_news ----------


def test_recent_news_normalizes(monkeypatch):
    monkeypatch.setattr(earnings, "fetch_news", lambda **kw: _news_items())
    out = earnings.recent_news("acme", limit=10)
    assert len(out) == 2
    item = out[0]
    assert item["title"] == "ACME beats Q2 earnings on Jan 30 2025, raises guidance"
    assert item["source"] == "Yahoo"
    assert item["published_at"] == "2025-01-30 09:00"
    assert item["url"] == "https://example.com/1"
    assert item["summary"]


def test_recent_news_empty_when_module_fails(monkeypatch):
    def boom(**kw):
        raise RuntimeError("news down")

    monkeypatch.setattr(earnings, "fetch_news", boom)
    assert earnings.recent_news("ACME") == []


def test_recent_news_empty_when_no_items(monkeypatch):
    monkeypatch.setattr(earnings, "fetch_news", lambda **kw: [])
    assert earnings.recent_news("ACME") == []


def test_recent_news_empty_symbol():
    assert earnings.recent_news("") == []


# ---------- earnings_summary ----------


def test_earnings_summary_full(monkeypatch):
    monkeypatch.setattr(earnings, "fetch_news", lambda **kw: _news_items())
    monkeypatch.setattr(
        earnings,
        "_llm_text",
        lambda prompt, system: '{"summary": "ACME beat on Q2 earnings.", "sentiment": "positive", "key_points": ["EPS beat", "Raised guidance"]}',
    )
    result = earnings.earnings_summary("ACME")
    assert result["symbol"] == "ACME"
    assert result["sentiment"] == "positive"
    assert result["summary"].startswith("ACME beat")
    assert result["key_points"] == ["EPS beat", "Raised guidance"]
    assert result["earnings_date"] is not None
    assert result["note"] == ""


def test_earnings_summary_degrades_to_partial_when_llm_raises(monkeypatch):
    monkeypatch.setattr(earnings, "fetch_news", lambda **kw: _news_items())

    def boom(prompt, system):
        raise RuntimeError("LLM down")

    monkeypatch.setattr(earnings, "_llm_text", boom)
    result = earnings.earnings_summary("ACME")
    # still a usable result, sourced from the raw headlines
    assert result["symbol"] == "ACME"
    assert result["summary"]
    assert result["sentiment"] is None
    assert result["key_points"] == []
    assert "unavailable" in result["note"]


def test_earnings_summary_no_news(monkeypatch):
    monkeypatch.setattr(earnings, "fetch_news", lambda **kw: [])
    result = earnings.earnings_summary("ACME")
    assert result["summary"] == ""
    assert result["note"]
    assert result["sentiment"] is None


def test_earnings_summary_bad_symbol():
    result = earnings.earnings_summary("")
    assert result["symbol"] == ""
    assert result["note"]


# ---------- news_sentiment ----------


def test_news_sentiment_structure_llm(monkeypatch):
    monkeypatch.setattr(earnings, "fetch_news", lambda **kw: _news_items())
    monkeypatch.setattr(
        earnings,
        "_llm_text",
        lambda prompt, system: '{"sentiment": "positive", "score": 0.6, "headline": "Sentiment is positive on earnings beat."}',
    )
    result = earnings.news_sentiment("ACME")
    assert set(result) >= {"symbol", "sentiment", "score", "headline", "top_articles", "generated_at"}
    assert result["symbol"] == "ACME"
    assert result["sentiment"] == "positive"
    assert result["score"] == 0.6
    assert result["headline"]
    assert len(result["top_articles"]) == 2


def test_news_sentiment_falls_back_when_llm_fails(monkeypatch):
    monkeypatch.setattr(earnings, "fetch_news", lambda **kw: _news_items())

    def boom(prompt, system):
        raise RuntimeError("LLM down")

    monkeypatch.setattr(earnings, "_llm_text", boom)
    result = earnings.news_sentiment("ACME")
    assert result["symbol"] == "ACME"
    # heuristic fallback still yields a label within the allowed set
    assert result["sentiment"] in ("positive", "neutral", "negative")
    assert result["top_articles"]
    assert "unavailable" in result["note"]


def test_news_sentiment_no_news(monkeypatch):
    monkeypatch.setattr(earnings, "fetch_news", lambda **kw: [])
    result = earnings.news_sentiment("ACME")
    assert result["sentiment"] is None
    assert result["top_articles"] == []
    assert result["note"]


def test_news_sentiment_caches(monkeypatch):
    calls = {"n": 0}

    def fake_llm(prompt, system):
        calls["n"] += 1
        return '{"sentiment": "neutral", "score": 0.0, "headline": "Mixed."}'

    monkeypatch.setattr(earnings, "fetch_news", lambda **kw: _news_items())
    monkeypatch.setattr(earnings, "_llm_text", fake_llm)
    earnings.news_sentiment("ACME")
    earnings.news_sentiment("ACME")
    assert calls["n"] == 1
