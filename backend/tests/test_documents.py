"""The document archive: point-in-time news instead of a permanent "withheld".

The feeds serve the present, so a dated run used to be told news was unknown. Storing every
headline with its publication date makes yesterday's (and last month's) news readable again —
provided the item was stored *before* the run, which is what the test spells out.
"""

from __future__ import annotations

from app.data.documents import DocumentStore, _published, document_store


def test_only_items_with_a_trustworthy_date_are_kept(tmp_path):
    store = DocumentStore(db_path=tmp_path / "docs.db")
    saved = store.save(
        [
            {"title": "dated", "link": "u1", "date": "2026-10-20 09:30", "provider": "yahoo"},
            {"title": "undated", "link": "u2", "date": "", "provider": "yahoo"},
            {"title": "bad date", "link": "u3", "date": "not-a-date", "provider": "yahoo"},
        ]
    )
    assert saved == 1
    assert store.count() == 1


def test_a_refetch_upserts_instead_of_duplicating(tmp_path):
    store = DocumentStore(db_path=tmp_path / "docs.db")
    item = {"title": "same", "link": "u1", "date": "2026-10-20 09:30", "provider": "yahoo"}
    assert store.save([item]) == 1
    # a refetch updates the row but is NOT a new document
    assert store.save([{**item, "summary": "filled in later"}]) == 0
    rows = store.search(limit=10)
    assert len(rows) == 1
    assert rows[0]["summary"] == "filled in later"


def test_search_respects_the_as_of_cutoff(tmp_path):
    store = DocumentStore(db_path=tmp_path / "docs.db")
    store.save(
        [
            {"title": "feb", "link": "u1", "date": "2024-02-01 08:00", "provider": "yahoo"},
            {"title": "apr", "link": "u2", "date": "2024-04-01 08:00", "provider": "yahoo"},
        ]
    )
    march = store.search(as_of="2024-03-01", limit=10)
    assert [r["title"] for r in march] == ["feb"]
    later = store.search(as_of="2024-05-01", limit=10)
    assert {r["title"] for r in later} == {"feb", "apr"}
    assert store.count(as_of="2024-03-01") == 1
    # An unparseable cutoff must withhold, not silently drop the filter and return today's
    # news as if it were the archive for that date.
    assert store.search(as_of="not-a-date", limit=10) == []
    assert store.count(as_of="not-a-date") == 0


def test_a_symbol_scoped_document_is_found_and_a_shared_one_too(tmp_path):
    store = DocumentStore(db_path=tmp_path / "docs.db")
    # Tagging requires the item to BE about the symbol (`related` names it). Passing the
    # symbol alone is not enough: a general wrap fetched for SPY is shared, not an SPY doc.
    store.save(
        [{"title": "NVDA story", "link": "u1", "date": "2024-02-01", "provider": "finnhub",
          "related": "NVDA"}],
        symbol="NVDA",
    )
    store.save([{"title": "market wrap", "link": "u2", "date": "2024-02-02", "provider": "finnhub"}], symbol="")
    rows = store.search(symbol="NVDA", as_of="2024-03-01", limit=10)
    assert {r["title"] for r in rows} == {"NVDA story", "market wrap"}
    assert next(r for r in rows if r["title"] == "NVDA story")["symbol"] == "NVDA"
    other = store.search(symbol="QQQ", as_of="2024-03-01", limit=10)
    assert [r["title"] for r in other] == ["market wrap"]


def test_the_singleton_defaults_to_the_app_database():
    assert document_store().db_path is None


def test_published_parsing_is_strict():
    assert _published("2026-10-20 09:30") == "2026-10-20"
    assert _published("2026-10-20T09:30:00Z") == "2026-10-20"
    assert _published("") == ""
    assert _published("2026-13-45") == ""


# ------------------------------------------------------------------ the tool


def test_news_reads_the_archive_for_a_dated_run(monkeypatch):
    from app.agent.tools import news as news_tools

    def _boom(*args, **kwargs):  # pragma: no cover
        raise AssertionError("a dated run with archived news must not touch the live feed")

    monkeypatch.setattr("app.agent.news.fetch_news", _boom)
    store = document_store()
    store.save([{"title": "archived", "link": "u", "date": "2024-02-01 09:00", "provider": "yahoo"}])
    out = news_tools.t_market_news({"query": "spy", "as_of": "2024-03-01"})
    assert out["from_archive"] is True
    assert out["headlines"][0]["title"] == "archived"


def test_a_live_fetch_is_archived_for_later_dated_runs(monkeypatch):
    from app.agent.tools import news as news_tools

    monkeypatch.setattr(
        "app.agent.news.fetch_news",
        lambda *a, **k: [{"title": "live", "link": "u9", "date": "2026-10-21 09:00",
                          "summary": "s", "provider": "yahoo"}],
    )
    news_tools.t_market_news({"query": "spy", "symbols": ["SPY"]})
    rows = document_store().search(symbol="SPY", as_of="2026-10-22", limit=10)
    assert [r["title"] for r in rows] == ["live"]


def test_intraday_news_cutoff_matches_live_fallback_and_archive(monkeypatch):
    from app.agent.tools import news as news_tools

    cutoff = "2026-10-21T08:30:00-04:00"
    items = [
        {"title": "at cutoff", "date": "2026-10-21T12:30:00Z", "link": "u1", "summary": "possibly revised"},
        {"title": "one microsecond after", "date": "2026-10-21T12:30:00.000001Z", "link": "u2"},
        {"title": "same day unknown zone", "date": "2026-10-21 08:45", "link": "u3"},
        {"title": "prior day only", "date": "2026-10-20", "link": "u4", "body": "possibly revised"},
        {"title": "after in another time zone", "date": "2026-10-21T00:45:00-12:00", "link": "u5"},
    ]
    calls = []

    def live(*args, **kwargs):
        calls.append(kwargs["read_top"])
        return items

    monkeypatch.setattr("app.agent.news.fetch_news", live)
    request = {"as_of": cutoff, "read_top": 5}
    fallback = news_tools.t_market_news(request)
    archive = news_tools.t_market_news(request)
    for result in (fallback, archive):
        assert result["headlines_only"] is True
        assert {row["title"] for row in result["headlines"]} == {"at cutoff", "prior day only"}
        assert all("summary" not in row and "body" not in row for row in result["headlines"])
    assert archive["from_archive"] is True
    assert document_store().count(as_of=cutoff) == 2
    invalid = news_tools.t_market_news({"as_of": "2026-10-21T08:30:00"})
    assert "time zone" in invalid["error"]
    assert calls == [0]


def test_previous_provider_date_does_not_mean_before_utc_cutoff(tmp_path):
    store = DocumentStore(tmp_path / "offset.db")
    store.save([
        {"title": "absolute time is later", "link": "u1", "date": "2026-10-20T23:30:00-04:00"},
        {"title": "absolute time is earlier", "link": "u2", "date": "2026-10-21T02:30:00+04:00"},
        {"title": "publication time unknown", "link": "u3", "date": "2026-10-20"},
    ])
    cutoff = "2026-10-21T00:00:00Z"
    assert [row["title"] for row in store.search(as_of=cutoff)] == ["absolute time is earlier"]
    assert store.count(as_of=cutoff) == 1


def test_article_tool_withholds_current_text_on_a_dated_read(monkeypatch):
    from app.agent.tools.news import t_read_article

    def fail(*args, **kwargs):
        raise AssertionError("Historical article read attempted a live fetch")

    monkeypatch.setattr("app.agent.news.read_article", fail)
    result = t_read_article({"url": "https://fixtures.example.invalid/news", "as_of": "2026-10-21"})
    assert result["withheld"] is True and result["ok"] is False
