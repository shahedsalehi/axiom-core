"""News, sentiment and full-text reading tools.

Split out of what was a single 63 KB ``tools.py`` (feature #96 follow-up). The
registry, the JSON schemas and dispatch live in :mod:`app.agent.tools._registry`;
this module holds only handlers, which is why it is scannable. Bodies are
unchanged, and ``tests/test_tools_split.py`` pins the registry against a
recorded baseline so a dropped or reordered tool fails the build.
"""

from __future__ import annotations

from ._base import _as_list, _clean, _first


def t_web_search(params: dict) -> dict:
    """Web search (#2): Serper/Brave if keyed, else keyless DuckDuckGo."""
    from ...agent.news import web_search

    query = str(_first(params, "query", default=""))
    if not query:
        raise ValueError("'query' is required for a web search.")
    return _clean(web_search(query, max_results=int(_first(params, "max_results", default=8))))


def t_market_news(params: dict) -> dict:
    """Recent market headlines + summaries from the best available legal source
    (Finnhub if keyed, else Yahoo Finance, else Google News)."""
    from ...agent.news import fetch_news
    from ...data.documents import document_store, publication_cutoff, published_by

    try:
        q = str(_first(params, "query", default="stock market"))
        limit = int(_first(params, "limit", default=20))
        symbols = _as_list(params.get("symbols"))
        read_top = int(_first(params, "read_top", default=0))
        days = int(_first(params, "days", default=7))
        requested_cutoff = str(_first(params, "as_of", default="") or "").strip()
        as_of = publication_cutoff(requested_cutoff) if requested_cutoff else ""
        # A dated run reads the archive first: it is the only way to see what was published
        # by then. Live feeds serve the present and are saved for later dated runs.
        if as_of:
            try:
                archived = document_store().search(
                    symbol=(symbols[0] if len(symbols) == 1 else ""),
                    as_of=as_of,
                    limit=limit,
                )
            except Exception:  # noqa: BLE001 - the archive must never break a read
                archived = []
            if archived:
                return {
                    "ok": True,
                    "query": q,
                    "as_of": as_of,
                    "from_archive": True,
                    "headlines_only": True,
                    "count": len(archived),
                    "source_provider": archived[0].get("source", ""),
                    "headlines": [
                        {
                            "title": row.get("title", ""),
                            "date": row.get("published_ts") or row.get("published_at", ""),
                            "link": row.get("url", ""),
                            "provider": row.get("source", ""),
                        }
                        for row in archived
                    ],
                }
        items = fetch_news(q, limit=limit, symbols=symbols or None, read_top=0 if as_of else read_top, days=days)
        try:
            document_store().save(items, symbol=(symbols[0] if len(symbols) == 1 else ""))
        except Exception:  # noqa: BLE001 - archiving is best effort
            pass
        if as_of:
            # News feeds serve the present. For a dated run, keep only items whose own
            # publication date is on or before it; if that leaves nothing, say "withheld"
            # rather than letting today's headlines into a historical decision.
            kept = [
                {key: item.get(key) for key in ("title", "date", "link", "provider")}
                for item in items if published_by(item.get("date"), as_of)
            ]
            if not kept:
                return {
                    "ok": True,
                    "as_of": as_of,
                    "withheld": True,
                    "reason": (
                        "nothing in the archive was published by this date, and the live feed "
                        "serves the present; treat news as unknown for this run"
                    ),
                    "headlines": [],
                }
            return {"ok": True, "query": q, "as_of": as_of, "headlines_only": True,
                    "count": len(kept), "source_provider": kept[0].get("provider", ""), "headlines": kept}
        if not items:
            return {"error": "No headlines could be fetched right now."}
        return {"query": q, "count": len(items), "source_provider": items[0].get("provider", ""), "headlines": items}
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_market_sentiment(params: dict) -> dict:
    """Per-symbol news sentiment (Alpha Vantage -> Marketaux -> Finnhub paid ->
    keyless VADER lexicon over fetched article text). Never guesses."""
    from ...agent.news import market_sentiment

    try:
        symbols = _as_list(params.get("symbols"))
        return market_sentiment(symbols or None)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def t_read_article(params: dict) -> dict:
    """Fetch and read the FULL TEXT of an article URL (trafilatura extraction).
    Use on important articles (CPI, Fed, macro) so claims are grounded in the
    actual content, not just the headline."""
    from ...agent.news import read_article
    from ...data.documents import publication_cutoff

    try:
        url = str(_first(params, "url", default="")).strip()
        max_chars = int(_first(params, "max_chars", default=8000))
        if not url:
            return {"error": "Provide a url to read."}
        if cutoff := params.get("as_of"):
            return {"ok": False, "withheld": True, "as_of": publication_cutoff(str(cutoff)),
                    "reason": "A version of the article frozen at the historical cutoff is unavailable."}
        return read_article(url, max_chars=max_chars)
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
