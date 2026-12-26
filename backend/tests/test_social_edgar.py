"""Social feeds and SEC EDGAR: the two data sources that must be honest about time.

The failure this pins is subtle: a historical run that quietly reads today's Reddit posts or
a restated balance sheet produces a plausible number that did not exist on that date.
"""

from __future__ import annotations

import pytest

from app.data import edgar, social


@pytest.fixture(autouse=True)
def _reset_social_cache():
    social._CACHE.clear()
    social._REDDIT_BLOCKED_UNTIL = 0.0
    social._REDDIT_TOKEN = None
    yield
    social._CACHE.clear()
    social._REDDIT_BLOCKED_UNTIL = 0.0
    social._REDDIT_TOKEN = None


class _Resp:
    def __init__(self, payload=None, status=200, text=""):
        self._payload = payload or {}
        self.status_code = status
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"{self.status_code}", response=self)


# --------------------------------------------------------------------- social


def test_a_historical_date_is_withheld_without_touching_the_network(monkeypatch):
    def _boom(*args, **kwargs):  # pragma: no cover - the assertion is that this is not called
        raise AssertionError("a historical run must not read live social feeds")

    monkeypatch.setattr(social.http_client, "get", _boom)
    out = social.social_sentiment("NVDA", as_of="2024-03-01")
    assert out["as_of_unavailable"] is True
    assert out["stocktwits"]["count"] == 0
    assert out["reddit"]["count"] == 0
    assert "UNKNOWN" in out["note"]


def test_stocktwits_stances_are_counted_from_the_posters_tags(monkeypatch):
    payload = {
        "messages": [
            {"created_at": "2026-10-20T12:00:00Z", "entities": {"sentiment": {"basic": "Bullish"}},
             "user": {"username": "a"}, "body": "buying"},
            {"created_at": "2026-10-20T12:05:00Z", "entities": {"sentiment": {"basic": "Bearish"}},
             "user": {"username": "b"}, "body": "selling"},
            {"created_at": "2026-10-20T12:10:00Z", "entities": {}, "user": {"username": "c"}, "body": "hmm"},
        ]
    }

    def _get(url, **kwargs):
        assert kwargs["headers"]["User-Agent"] == "AxiomTradingDesk/1.0 (self-hosted research)"
        if "stocktwits" in url:
            return _Resp(payload)
        return _Resp({"data": {"children": [
            {"data": {"subreddit": "stocks", "title": "NVDA", "selftext": "long", "score": 10,
                      "num_comments": 2, "created_utc": 1}}
        ]}})

    monkeypatch.setattr(social.http_client, "get", _get)
    out = social.social_sentiment("NVDA")
    assert out["stocktwits"]["stances"] == {"bullish": 1, "bearish": 1, "neutral": 1}
    assert out["counts"]["reddit"] == 3  # one post from each of the three subreddits
    assert out["as_of_unavailable"] is False


def test_a_429_is_visible_in_the_fetch_log(monkeypatch):
    def _get(url, **kwargs):
        if "stocktwits" in url:
            return _Resp(status=429, text="Too Many Requests")
        return _Resp({"data": {"children": []}})

    monkeypatch.setattr(social.http_client, "get", _get)
    social.social_sentiment("NVDA")
    rows = [
        r for r in __import__("app.data.telemetry", fromlist=["x"]).fetch_log().recent(20)
        if r["provider"] == "stocktwits"
    ]
    assert rows and rows[0]["rate_limited"] is True
    assert rows[0]["status"] == 429


# ---------------------------------------------------------------------- EDGAR


def test_canadian_and_futures_symbols_have_no_cik(monkeypatch):
    monkeypatch.setattr(edgar, "_cik_map", lambda: {"AAPL": 320193})
    assert edgar.cik_for("AAPL") == 320193
    assert edgar.cik_for("RY.TO") is None
    assert edgar.cik_for("GC=F") is None
    assert edgar.cik_for("BTC-USD") is None


def test_unavailable_sec_index_does_not_label_an_issuer_a_non_filer(monkeypatch):
    monkeypatch.setattr(edgar, "_cik_map", lambda: {})
    absent_index = edgar.company_facts("AAPL")
    assert absent_index["ok"] is False and absent_index["withheld"] is True
    assert "issuer status is unknown" in absent_index["reason"]
    assert edgar.company_facts("RY.TO")["reason"] == "not an SEC filer"

    monkeypatch.setattr(edgar, "_cik_map", lambda: {"AAPL": 320193})
    missing_ticker = edgar.company_facts("MISSING")
    assert missing_ticker["reason"] == "not an SEC filer" and missing_ticker["withheld"] is False


def test_as_filed_reads_the_vintage_public_on_that_date(monkeypatch):
    """The paper's own example: assets filed at 39.6B, restated to 36.2B two years later."""
    payload = {
        "facts": {
            "us-gaap": {
                "Assets": {
                    "units": {
                        "USD": [
                            {"end": "2008-09-27", "val": 39_600_000_000, "filed": "2008-11-01",
                             "form": "10-K", "fy": 2008, "fp": "FY"},
                            {"end": "2008-09-27", "val": 36_200_000_000, "filed": "2010-01-25",
                             "form": "10-K", "fy": 2009, "fp": "FY"},
                        ]
                    }
                }
            }
        }
    }
    monkeypatch.setattr(edgar, "_facts", lambda symbol, as_of: {"ok": True, "payload": payload, "cik": 1})
    early = edgar.company_facts("AAPL", as_of="2009-06-01")
    late = edgar.company_facts("AAPL", as_of="2011-01-01")
    assert early["facts"]["assets"][0]["value"] == 39_600_000_000
    assert late["facts"]["assets"][0]["value"] == 36_200_000_000
    intraday = edgar.company_facts("AAPL", as_of="2010-01-25T23:15:00Z")
    assert intraday["facts"]["assets"][0]["value"] == 39_600_000_000
    assert intraday["facts"]["assets"][0]["unit"] == "USD"
    end_of_day = edgar.company_facts("AAPL", as_of="2010-01-25")
    assert end_of_day["facts"]["assets"][0]["value"] == 36_200_000_000


def test_nothing_filed_by_the_cutoff_is_withheld(monkeypatch):
    payload = {
        "facts": {"us-gaap": {"Assets": {"units": {"USD": [
            {"end": "2024-12-31", "val": 1, "filed": "2025-02-01", "form": "10-K", "fy": 2024, "fp": "FY"}
        ]}}}}
    }
    monkeypatch.setattr(edgar, "_facts", lambda symbol, as_of: {"ok": True, "payload": payload, "cik": 1})
    out = edgar.company_facts("AAPL", as_of="2024-06-01")
    assert out["withheld"] is True
    assert out["facts"] == {}
    assert "filed by this date" in out["reason"]


def test_xbrl_duration_and_accession_preserve_quarter_and_ytd(monkeypatch):
    tag = edgar.CONCEPTS["revenue"][0]
    rows = [
        {"start": "2024-04-01", "end": "2024-06-30", "val": 10, "filed": "2024-08-04",
         "accn": "0000000001-24-000001", "fp": "Q2"},
        {"start": "2024-01-01", "end": "2024-06-30", "val": 21, "filed": "2024-08-04",
         "accn": "0000000001-24-000001", "fp": "Q2"},
    ]
    payload = {"facts": {"us-gaap": {tag: {"units": {"USD": rows}}}}}
    monkeypatch.setattr(edgar, "_facts", lambda *args: {"ok": True, "payload": payload, "cik": 1})
    revenue = edgar.company_facts("AAPL", as_of="2024-08-05")["facts"]["revenue"]
    assert {(fact["start"], fact["value"]) for fact in revenue} == {("2024-04-01", 10), ("2024-01-01", 21)}
    assert all(fact["accession"] == "0000000001-24-000001" and fact["concept"] == tag for fact in revenue)


def test_a_non_sec_filer_says_so(monkeypatch):
    monkeypatch.setattr(edgar, "_facts", lambda symbol, as_of: {"ok": False, "reason": "not an SEC filer"})
    out = edgar.company_facts("RY.TO")
    assert out["ok"] is False
    assert "SEC filer" in out["reason"]


def test_insider_history_is_withheld_and_live_data_is_flagged(monkeypatch):
    held = edgar.insider_transactions("AAPL", as_of="2024-03-01")
    assert held["withheld"] is True
    assert held["transactions"] == []

    class _Frame:
        empty = False
        def head(self, n):
            return self
        def iterrows(self):
            rows = [
                {"Insider": "A", "Position": "CEO", "Transaction": "Purchase", "Shares": 100,
                 "Value": 1000, "Start Date": "2026-10-01", "URL": "u"},
                {"Insider": "B", "Position": "CFO", "Transaction": "Purchase", "Shares": 50,
                 "Value": 500, "Start Date": "2026-10-02", "URL": "u"},
                {"Insider": "C", "Position": "Dir", "Transaction": "Purchase", "Shares": 10,
                 "Value": 100, "Start Date": "2026-10-03", "URL": "u"},
            ]
            for i, row in enumerate(rows):
                yield i, row

    import yfinance as yf

    monkeypatch.setattr(yf, "Ticker", lambda sym: type("T", (), {"insider_transactions": _Frame()})())
    live = edgar.insider_transactions("AAPL")
    assert live["buy_count"] == 3
    assert live["cluster_buy"] is True

def test_news_as_of_keeps_only_older_headlines(monkeypatch):
    from app.agent.tools import news as news_tools

    monkeypatch.setattr(
        "app.agent.news.fetch_news",
        lambda *a, **k: [
            {"title": "old", "date": "2024-02-01 09:00", "link": "u1", "provider": "yahoo"},
            {"title": "new", "date": "2026-10-21 09:00", "link": "u2", "provider": "yahoo"},
        ],
    )
    out = news_tools.t_market_news({"query": "spy", "as_of": "2024-03-01"})
    assert [h["title"] for h in out["headlines"]] == ["old"]


def test_news_as_of_with_nothing_old_enough_is_withheld(monkeypatch):
    from app.agent.tools import news as news_tools

    monkeypatch.setattr(
        "app.agent.news.fetch_news",
        lambda *a, **k: [{"title": "today", "date": "2026-10-21 09:00", "link": "u", "provider": "yahoo"}],
    )
    out = news_tools.t_market_news({"query": "spy", "as_of": "2024-03-01"})
    assert out["withheld"] is True
    assert out["headlines"] == []


def test_reddit_disabled_env_skips_network(monkeypatch):
    monkeypatch.setenv("AXIOM_REDDIT_ENABLED", "0")
    calls = []

    def _get(url, **kwargs):
        calls.append(url)
        return _Resp({"messages": []})

    monkeypatch.setattr(social.http_client, "get", _get)
    out = social.social_sentiment("UBER")
    assert out["reddit"]["disabled"] is True
    assert not any("reddit.com" in u for u in calls)


def test_reddit_403_breaks_early_and_cools_down(monkeypatch):
    monkeypatch.delenv("AXIOM_REDDIT_ENABLED", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_ID", raising=False)
    monkeypatch.delenv("REDDIT_CLIENT_SECRET", raising=False)
    reddit_calls = []

    def _get(url, **kwargs):
        if "reddit.com" in url:
            reddit_calls.append(url)
            return _Resp(status=403, text="Blocked")
        return _Resp({"messages": []})

    monkeypatch.setattr(social.http_client, "get", _get)
    first = social.social_sentiment("UBER")
    assert first["reddit"]["ok"] is False
    assert len(reddit_calls) == 1

    second = social.social_sentiment("META")
    assert second["reddit"]["blocked"] is True
    assert len(reddit_calls) == 1


def test_reddit_oauth_uses_bearer_token_and_oauth_host(monkeypatch):
    monkeypatch.delenv("AXIOM_REDDIT_ENABLED", raising=False)
    monkeypatch.setenv("REDDIT_CLIENT_ID", "cid_123")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "csec_456")
    posts = []
    gets = []

    def _post(url, **kwargs):
        posts.append((url, kwargs))
        return _Resp({"access_token": "tok_abc", "expires_in": 3600})

    def _get(url, **kwargs):
        gets.append((url, kwargs))
        if "oauth.reddit.com" in url:
            return _Resp(
                {
                    "data": {
                        "children": [
                            {
                                "data": {
                                    "subreddit": "stocks",
                                    "title": "MSFT cloud",
                                    "selftext": "strong",
                                    "score": 42,
                                    "num_comments": 5,
                                    "created_utc": 100,
                                }
                            }
                        ]
                    }
                }
            )
        return _Resp({"messages": []})

    monkeypatch.setattr(social.http_client, "post", _post)
    monkeypatch.setattr(social.http_client, "get", _get)

    out = social.social_sentiment("MSFT")
    assert out["reddit"]["ok"] is True
    assert out["counts"]["reddit"] == 3
    assert posts[0][0] == social.REDDIT_TOKEN_URL
    assert posts[0][1]["auth"] == ("cid_123", "csec_456")
    oauth_gets = [g for g in gets if "oauth.reddit.com" in g[0]]
    assert len(oauth_gets) == 3
    assert oauth_gets[0][1]["headers"]["Authorization"] == "Bearer tok_abc"


def test_edgar_company_facts_merges_across_revenue_tags(monkeypatch):
    payload = {
        "facts": {
            "us-gaap": {
                "RevenueFromContractWithCustomerExcludingAssessedTax": {
                    "units": {
                        "USD": [
                            {
                                "start": "2018-01-01",
                                "end": "2018-03-31",
                                "filed": "2018-05-01",
                                "val": 3_200_000_000,
                                "form": "10-Q",
                                "fy": 2018,
                                "fp": "Q1",
                                "accn": "0001045810-18-000001",
                            }
                        ]
                    }
                },
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "start": "2026-07-27",
                                "end": "2026-10-25",
                                "filed": "2026-12-09",
                                "val": 115_844_000_000,
                                "form": "10-Q",
                                "fy": 2026,
                                "fp": "Q3",
                                "accn": "0001045810-26-000101",
                            }
                        ]
                    }
                },
            },
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "end": "2026-11-20",
                                "filed": "2026-12-09",
                                "val": 24_190_000_000,
                                "form": "10-Q",
                                "fy": 2026,
                                "fp": "Q3",
                                "accn": "0001045810-26-000101",
                            }
                        ]
                    }
                }
            },
        }
    }
    monkeypatch.setattr(edgar, "_facts", lambda symbol, as_of, use_cache=True: {"ok": True, "payload": payload, "cik": 1045810})
    out = edgar.company_facts("NVDA", limit=4)
    assert out["ok"] is True
    rev = out["facts"]["revenue"]
    assert rev[0]["end"] == "2026-10-25"
    assert rev[0]["value"] == 115_844_000_000
    assert rev[0]["concept"] == "Revenues"
    assert out["facts"]["shares_outstanding"][0]["value"] == 24_190_000_000


def test_news_merge_drops_seo_farms_and_ranks_tier1_first():
    from app.agent.news import _merge_news

    items = [
        {"title": "NVDA hype article", "summary": "Long summary here", "link": "https://beststocks.com/nvda", "source": "BestStocks", "date": "2026-12-23T10:00:00Z"},
        {"title": "NVDA fx blog", "summary": "Long summary here", "link": "https://fxleaders.com/nvda", "source": "FXLeaders", "date": "2026-12-23T11:00:00Z"},
        {"title": "NVDA neutral blog", "summary": "Summary", "link": "https://independent.example/nvda", "source": "Independent", "date": "2026-12-23T12:00:00Z"},
        {"title": "NVDA Reuters story", "summary": "Summary", "link": "https://www.reuters.com/tech/nvda", "source": "Reuters", "date": "2026-12-22T12:00:00Z"},
        {"title": "NVDA CNBC story", "summary": "Summary", "link": "https://www.cnbc.com/nvda", "source": "CNBC", "date": "2026-12-22T13:00:00Z"},
        {"title": "NVDA WSJ story", "summary": "Summary", "link": "https://www.wsj.com/nvda", "source": "WSJ", "date": "2026-12-22T14:00:00Z"},
    ]
    merged = _merge_news(items, limit=5, symbols=["NVDA"])
    urls = [m["link"] for m in merged]
    assert not any("beststocks" in u or "fxleaders" in u for u in urls)
    assert "reuters.com" in urls[0] or "cnbc.com" in urls[0] or "wsj.com" in urls[0]
    assert urls[-1] == "https://independent.example/nvda"
