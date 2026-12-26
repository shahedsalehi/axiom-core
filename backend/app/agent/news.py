"""News & article reading for the research agent.

Two layers:
  1. fetch_news()  — broad market news with SUMMARIES, legal & keyless where
     possible. Provider chain:
        a) Finnhub general/company news (if FINNHUB_API_KEY set) — headline,
           summary, source, url, related symbols + per-symbol sentiment.
        b) Yahoo Finance (yfinance .get_news) — title + summary + provider + url
           (keyless, our existing data source).
        c) Google News RSS (headline + source + date only) as fallback.
  2. read_article() — fetch + extract the FULL TEXT of an article URL via
     trafilatura (works for public sites: Reuters, CNBC, etc.; paywalled
     NYT/WSJ/Bloomberg may return partial text). Returns the article body so the
     agent can ground claims in actual content instead of headline guesses.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from ..data import http_client
from ..data.http_client import get as _http_get
from ..data.http_client import post as _http_post

log = logging.getLogger("axiom.news")

FINNHUB_BASE = "https://finnhub.io/api/v1"

# key tickers whose per-symbol news we pool for a broad market read
_WATCH = ["SPY", "QQQ", "^VIX", "GLD", "TLT", "AAPL", "MSFT", "NVDA"]
_NEWS_TIMEOUT = 15
_DEFAULT_QUERY = "stock market"


def _finnhub_key() -> str:
    """News/sentiment API key: Settings-page config first, then env var."""
    try:
        from .config import AgentConfig

        key = AgentConfig().finnhub_api_key()
        if key:
            return key
    except Exception:  # noqa: BLE001
        pass
    return (os.environ.get("FINNHUB_API_KEY") or "").strip()


# --------------------------------------------------------------------------
# fetch_news — provider chain
# --------------------------------------------------------------------------


def _news_query(query: str, symbols: list[str], days: int = 7) -> str:
    """A Google News query that reflects the request instead of silently using 'stock market'."""
    q = str(query or "").strip()
    syms = [str(s).strip().upper() for s in (symbols or []) if str(s).strip()]
    window = f" when:{max(1, min(int(days or 7), 30))}d"
    if syms:
        base = syms[0] if len(syms) == 1 else "(" + " OR ".join(syms[:5]) + ")"
        if q and q.lower() != _DEFAULT_QUERY:
            base = f"{base} {q}"
        return base + window
    if q and q.lower() != _DEFAULT_QUERY:
        return q + window
    return ""


def _news_ts(item: dict) -> float:
    raw = str(item.get("date") or "").strip()
    if not raw:
        return 0.0
    for parse in (
        lambda s: datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp(),
        lambda s: datetime.strptime(s[:16], "%Y-%m-%d %H:%M").timestamp(),
        lambda s: parsedate_to_datetime(s).timestamp(),
    ):
        try:
            return float(parse(raw))
        except Exception:  # noqa: BLE001
            continue
    return 0.0


def _norm_title(title: str) -> str:
    text = re.sub(r"\s+-\s+[^-]{2,50}$", "", str(title or "").strip())
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


#: Common company names for the symbols the desk actually trades. A symbol request should
#: not rank a FedEx story above Alphabet just because both are in a broad feed.
_ALIASES: dict[str, tuple[str, ...]] = {
    "GOOGL": ("google", "alphabet", "goog"),
    "GOOG": ("google", "alphabet", "googl"),
    "AAPL": ("apple",),
    "MSFT": ("microsoft",),
    "NVDA": ("nvidia",),
    "AMZN": ("amazon",),
    "META": ("meta platforms", "facebook"),
    "TSLA": ("tesla",),
    "SPY": ("s p 500", "sp500"),
    "QQQ": ("nasdaq 100", "nasdaq"),
    "IEF": ("treasury", "treasuries", "bond"),
    "TLT": ("treasury", "treasuries", "bond"),
    "GLD": ("gold",),
    "USO": ("oil", "crude"),
}
_STOPWORDS = {
    "the", "and", "for", "with", "from", "this", "that", "what", "why", "how",
    "stock", "stocks", "share", "shares", "today", "after", "before", "market",
}


def _relevance(item: dict, symbols: list[str], query: str) -> int:
    text = _norm_title(f"{item.get('title') or ''} {item.get('summary') or ''}")
    words = set(text.split())
    score = 0
    for sym in symbols:
        aliases = (sym.lower(),) + _ALIASES.get(sym.upper(), ())
        if any(alias and alias in text for alias in aliases):
            score += 2
    if query and query.lower() != _DEFAULT_QUERY:
        tokens = [w for w in _norm_title(query).split() if len(w) > 2 and w not in _STOPWORDS]
        score += sum(1 for w in tokens if w in words)
    return score


def _symbols_from_query(query: str) -> list[str]:
    """Infer a ticker from a company name in a free-text query ('Alphabet Q3 miss')."""
    text = f" {_norm_title(query)} "
    found: list[str] = []
    for symbol, aliases in _ALIASES.items():
        names = (symbol.lower(),) + tuple(aliases)
        if any(f" {_norm_title(name)} " in text for name in names if name):
            found.append(symbol)
    # GOOGL/GOOG both match "Alphabet"; keep one feed, not two copies.
    return found[:2]


def _news_link(url: str) -> str:
    """Unwrap a DuckDuckGo redirect (the keyless search returns one)."""
    raw = str(url or "").strip()
    if raw.startswith("//"):
        raw = "https:" + raw
    if "duckduckgo.com/l/" in raw:
        try:
            target = parse_qs(urlparse(raw).query).get("uddg") or []
            if target:
                return unquote(target[0])
        except Exception:  # noqa: BLE001
            pass
    return raw


_TIER1_DOMAINS: frozenset[str] = frozenset({
    "sec.gov",
    "reuters.com",
    "bloomberg.com",
    "wsj.com",
    "ft.com",
    "cnbc.com",
    "barrons.com",
    "prnewswire.com",
    "businesswire.com",
    "globenewswire.com",
    "marketwatch.com",
    "apnews.com",
    "finance.yahoo.com",
    "tiingo.com",
})

_BLOCKED_SEO_DOMAINS: frozenset[str] = frozenset({
    "beststocks.com",
    "fxleaders.com",
    "tradingkey.com",
    "venturasecurities.com",
    "markets.com",
    "insidermonkey.com",
    "defenseworld.net",
    "marketbeat.com",
    "fool.com",
    "zacks.com",
    "247wallst.com",
    "investorplace.com",
    "tipranks.com",
})

_BLOCKED_SOURCE_NAMES: tuple[str, ...] = (
    "beststocks", "fxleaders", "tradingkey", "ventura securities",
    "insider monkey", "defense world", "marketbeat", "motley fool",
    "zacks", "24/7 wall st", "investorplace", "tipranks",
)

_TIER1_SOURCE_NAMES: tuple[str, ...] = (
    "sec edgar", "reuters", "bloomberg", "wall street journal", "wsj",
    "financial times", "cnbc", "barron's", "barrons", "pr newswire",
    "business wire", "globenewswire", "marketwatch", "ap news", "associated press",
    "yahoo finance", "tiingo",
)


def _source_tier(url: str = "", source_name: str = "") -> int:
    """Classify a news source: ``1`` Tier-1, ``0`` neutral, ``-1`` SEO aggregator/farm."""
    host = ""
    raw = str(url or "").strip()
    if raw:
        try:
            host = (urlparse(raw).hostname or "").lower().strip(".")
            if host.startswith("www."):
                host = host[4:]
        except Exception:  # noqa: BLE001
            host = ""
    name = str(source_name or "").strip().lower()
    if host and any(host == d or host.endswith("." + d) for d in _BLOCKED_SEO_DOMAINS):
        return -1
    if host and any(host == d or host.endswith("." + d) for d in _TIER1_DOMAINS):
        return 1
    if name and any(tok in name for tok in _BLOCKED_SOURCE_NAMES):
        return -1
    if name and any(tok in name for tok in _TIER1_SOURCE_NAMES):
        return 1
    return 0


def _merge_news(items: list[dict], limit: int, symbols: list[str] | None = None, query: str = "") -> list[dict]:
    """De-duplicate across providers, prefer readable/relevant/Tier-1 items, newest first."""
    out: list[dict] = []
    by_title: dict[str, dict] = {}
    by_url: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict) or not str(item.get("title") or "").strip():
            continue
        item = dict(item)
        item["link"] = _news_link(item.get("link") or "")
        title_key = _norm_title(item.get("title") or "")
        url_key = str(item.get("link") or "").rstrip("/")
        existing = by_title.get(title_key) or (by_url.get(url_key) if url_key else None)
        if existing is not None:
            # Keep the richer copy: a summary/full text beats a Google headline.
            if len(str(item.get("summary") or "")) > len(str(existing.get("summary") or "")):
                existing.update({k: v for k, v in item.items() if v not in (None, "", [])})
            continue
        out.append(item)
        by_title[title_key] = item
        if url_key:
            by_url[url_key] = item

    syms = [s.upper() for s in (symbols or []) if s]
    q = str(query or "")
    clean_only = [it for it in out if _source_tier(it.get("link") or "", it.get("source") or "") >= 0]
    if len(clean_only) >= min(5, max(1, limit // 2)):
        out = clean_only

    scored = [(_relevance(it, syms, q), it) for it in out]
    if syms or (q and q.lower() != _DEFAULT_QUERY):
        relevant = [it for score, it in scored if score > 0]
        # If the feed returned a real cluster, drop the unrelated tape. Keep everything when
        # relevance found almost nothing (a sparse name must not return zero rows).
        if len(relevant) >= min(5, max(1, limit // 2)):
            scored = [(score, it) for score, it in scored if score > 0]
    # Readable (summary), relevant, and Tier-1 sources first; newest first inside each group.
    scored.sort(
        key=lambda pair: (
            pair[0] > 0,
            bool(str(pair[1].get("summary") or "").strip()),
            _source_tier(pair[1].get("link") or "", pair[1].get("source") or ""),
            pair[0],
            _news_ts(pair[1]),
        ),
        reverse=True,
    )
    return [it for _score, it in scored[: max(1, int(limit))]]


def _finnhub_general(key: str, limit: int) -> list[dict]:
    try:
        r = _http_get(f"{FINNHUB_BASE}/news", params={"category": "general", "token": key}, timeout=_NEWS_TIMEOUT)
        r.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        log.warning("finnhub general news failed: %s", exc)
        return []
    out = []
    for a in r.json() or []:
        out.append(
            {
                "source": a.get("source", ""),
                "title": a.get("headline", ""),
                "summary": a.get("summary", ""),
                "date": datetime.fromtimestamp(a["datetime"], timezone.utc).isoformat() if a.get("datetime") else "",
                "link": a.get("url", ""),
                "related": a.get("related", ""),
                "provider": "finnhub",
            }
        )
    return out


def _finnhub_company_news(key: str, symbols: list[str], limit: int, days: int = 7) -> list[dict]:
    """Per-symbol company news. This is the rich source the general feed used to bury."""
    out: list[dict] = []
    end = datetime.now()
    start = end - timedelta(days=max(1, min(int(days or 7), 30)))
    for sym in symbols:
        try:
            r = _http_get(
                f"{FINNHUB_BASE}/company-news",
                params={
                    "symbol": sym,
                    "token": key,
                    "from": start.strftime("%Y-%m-%d"),
                    "to": end.strftime("%Y-%m-%d"),
                },
                timeout=_NEWS_TIMEOUT,
            )
            r.raise_for_status()
            for a in r.json() or []:
                out.append(
                    {
                        "source": a.get("source", ""),
                        "title": a.get("headline", ""),
                        "summary": a.get("summary", ""),
                        "date": datetime.fromtimestamp(a["datetime"], timezone.utc).isoformat() if a.get("datetime") else "",
                        "link": a.get("url", ""),
                        "related": sym,
                        "provider": "finnhub",
                    }
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("finnhub company news failed for %s: %s", sym, exc)
    return out


def _marketaux_news(symbols: list[str], query: str, limit: int, days: int = 7) -> list[dict]:
    key = _config_key("marketaux_api_key")
    if not key:
        return []
    params: dict[str, Any] = {
        "filter_entities": "true",
        "language": "en",
        "limit": max(1, min(int(limit), 50)),
        "api_token": key,
    }
    if symbols:
        params["symbols"] = ",".join(symbols)
    elif query and query.lower() != _DEFAULT_QUERY:
        params["search"] = query
    else:
        return []
    if days:
        params["published_after"] = (
            datetime.now() - timedelta(days=max(1, min(int(days), 30)))
        ).strftime("%Y-%m-%dT%H:%M")
    try:
        r = _http_get("https://api.marketaux.com/v1/news/all", params=params, timeout=_NEWS_TIMEOUT)
        r.raise_for_status()
        rows = (r.json() or {}).get("data") or []
    except Exception as exc:  # noqa: BLE001
        log.warning("marketaux news failed: %s", exc)
        return []
    return [
        {
            "source": a.get("source", ""),
            "title": a.get("title", ""),
            "summary": a.get("description", ""),
            "date": str(a.get("published_at") or ""),
            "link": a.get("url", ""),
            "related": ",".join(
                str(e.get("symbol") or "") for e in (a.get("entities") or []) if e.get("symbol")
            ),
            "provider": "marketaux",
        }
        for a in rows
    ]


def _plugin_news(symbols: list[str] | None, query: str, limit: int) -> list[dict]:
    """Collect news items from enabled ``kind="news"`` plugin providers (fail-open)."""
    out: list[dict] = []
    try:
        from ..ext import loader

        providers = [p for p in loader.get_data_providers().values() if p.get("kind") == "news"]
    except Exception:  # noqa: BLE001
        return out
    for p in providers:
        pname = str(p.get("name") or "plugin")
        handler = p.get("handler")
        if handler is None:
            continue
        try:
            rows = handler(symbols=symbols, query=query, limit=limit)
            if not isinstance(rows, list):
                continue
            for r in rows:
                if not isinstance(r, dict):
                    continue
                related = r.get("related")
                if related is None and isinstance(r.get("symbols"), list):
                    related = ",".join(str(s).upper() for s in r["symbols"] if s)
                out.append(
                    {
                        "source": str(r.get("source") or pname),
                        "title": str(r.get("title") or ""),
                        "summary": str(r.get("summary") or ""),
                        "date": str(r.get("date") or r.get("published_at") or ""),
                        "link": str(r.get("link") or r.get("url") or ""),
                        "related": str(related or ""),
                        "provider": str(r.get("provider") or pname),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("news provider plugin '%s' failed: %s", pname, exc)
    return out


def fetch_news(
    query: str = _DEFAULT_QUERY,
    limit: int = 20,
    symbols: list[str] | None = None,
    read_top: int = 0,
    days: int = 7,
) -> list[dict]:
    """Broad news with summaries, merging every available legal source.

    A symbol request fetches the company's own coverage (Finnhub company news, Marketaux)
    before the general tape; a free-text request is a real Google News search plus a keyless
    web search, not a query silently replaced by "stock market". The old order put Finnhub's
    general feed first and cut the list at `limit`, so a GOOGL request returned bank and LNG
    stories while 246 Alphabet articles sat below the truncation line.
    """
    syms = [str(s).strip().upper() for s in (symbols or []) if str(s).strip()]
    q = str(query or "").strip() or _DEFAULT_QUERY
    if not syms:
        # "Alphabet Q3 miss" is a company query even when the caller omitted `symbols`.
        syms = _symbols_from_query(q)
    limit = max(1, min(int(limit or 20), 100))
    items: list[dict] = []
    key = _finnhub_key()

    # 0. Plugin-registered news providers (e.g. tiingo_data when enabled & configured).
    items.extend(_plugin_news(syms or None, q, limit))
    # 1. The company's own coverage first: summaries, related symbol, a direct-ish link.
    if key and syms:
        items.extend(_finnhub_company_news(key, syms, limit, days=days))
    items.extend(_marketaux_news(syms, q, limit, days=days))
    licensed_count = len(items)
    skip_unlicensed = os.environ.get("AXIOM_SKIP_UNLICENSED_NEWS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    need_fallback = not skip_unlicensed and licensed_count < limit
    # 2. A real search for the symbol/query (Google News is keyless and broad).
    if need_fallback:
        google_query = _news_query(q, syms, days=days)
        if google_query:
            items.extend(_google_news(google_query, limit))
        # 3. Yahoo per symbol when it has anything (keyless).
        if syms:
            try:
                items.extend(_yahoo_news(q, syms, limit))
            except Exception as exc:  # noqa: BLE001
                log.warning("yahoo news failed: %s", exc)
    # 4. The general tape only when the caller asked for the market, not a name/event.
    if not syms and q.lower() == _DEFAULT_QUERY:
        if key:
            items.extend(_finnhub_general(key, limit))
        if need_fallback:
            try:
                items.extend(_yahoo_news(q, None, limit))
            except Exception as exc:  # noqa: BLE001
                log.warning("yahoo general news failed: %s", exc)
    # 5. Keyless web search adds direct publisher URLs for a specific question.
    if need_fallback and q.lower() != _DEFAULT_QUERY:
        try:
            for row in _ddg_search(q, min(10, limit)):
                items.append(
                    {
                        "source": urlparse(row.get("url") or "").netloc.replace("www.", ""),
                        "title": row.get("title", ""),
                        "summary": row.get("snippet", ""),
                        "date": "",
                        "link": row.get("url", ""),
                        "related": ",".join(syms),
                        "provider": "web",
                    }
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("web news search failed: %s", exc)

    out = _merge_news(items, limit, symbols=syms, query=q)
    if read_top > 0 and out:
        for it in out[:read_top]:
            if it.get("link"):
                it["full_text"] = read_article(it["link"], max_chars=4000)
    return out


def _yahoo_news(query: str, symbols: list[str] | None, limit: int) -> list[dict]:
    """Keyless: yfinance per-symbol news with summaries."""
    import yfinance as yf

    if symbols:
        syms = [s for s in symbols if s]
    elif query and query.lower() != _DEFAULT_QUERY:
        # Yahoo has no free-text news search; the query path is Google News + web search.
        syms = []
    else:
        syms = list(_WATCH)
    # a query that looks like a ticker also gets pulled
    if re.fullmatch(r"[A-Za-z^.\-]{1,10}", query or "") and query.upper() not in [s.upper() for s in syms]:
        syms.insert(0, query.upper())
    out: list[dict] = []
    seen: set[str] = set()
    for sym in syms:
        try:
            news = yf.Ticker(sym).get_news() or []
        except Exception:  # noqa: BLE001
            continue
        for item in news:
            c = item.get("content") or {}
            link = (c.get("canonicalUrl") or {}).get("url") or (c.get("clickThroughUrl") or {}).get("url") or ""
            if link and link in seen:
                continue
            if link:
                seen.add(link)
            prov = (c.get("provider") or {})
            out.append(
                {
                    "source": (prov.get("displayName") if isinstance(prov, dict) else str(prov)) or "",
                    "title": c.get("title", ""),
                    "summary": c.get("summary", ""),
                    "date": c.get("pubDate", ""),
                    "link": link,
                    "related": sym,
                    "provider": "yahoo",
                }
            )
            if len(out) >= limit:
                return out
    return out


def _google_news(query: str, limit: int) -> list[dict]:
    """Fallback: Google News RSS (headlines only)."""
    url = "https://news.google.com/rss/search"
    try:
        resp = _http_get(url, params={"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"}, timeout=_NEWS_TIMEOUT)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        log.warning("google news failed: %s", exc)
        return []
    out: list[dict] = []
    try:
        root = ET.fromstring(resp.text)
    except Exception:  # noqa: BLE001
        return []
    for item in root.iter("item"):
        if len(out) >= limit:
            break
        row = {"title": "", "source": "", "date": "", "link": "", "summary": "", "provider": "google"}
        for child in item:
            if child.tag == "title":
                row["title"] = (child.text or "").strip()
            elif child.tag == "source":
                row["source"] = (child.text or "").strip()
            elif child.tag == "pubDate":
                raw = (child.text or "").strip()
                try:
                    row["date"] = parsedate_to_datetime(raw).isoformat()
                except Exception:  # noqa: BLE001
                    row["date"] = raw
            elif child.tag == "link":
                row["link"] = (child.text or "").strip()
        if row["title"]:
            out.append(row)
    return out


# --------------------------------------------------------------------------
# read_article — full-text extraction (trafilatura)
# --------------------------------------------------------------------------


def read_article(url: str, max_chars: int = 8000) -> dict[str, Any]:
    """Fetch and extract the full text of an article URL.

    Returns {url, title, date, author, text, extracted, error?}. Validates both the
    initial URL and the final redirect destination against SSRF private/metadata IPs
    and fetches via ``http_client`` so every call is audited."""
    if not url or not url.startswith(("http://", "https://")):
        return {"url": url, "extracted": False, "error": "Invalid URL"}
    try:
        http_client.validate_outbound_url(url, allow_private=False)
    except ValueError as exc:
        return {"url": url, "extracted": False, "error": str(exc)}
    try:
        import trafilatura

        resp = http_client.get(
            url,
            timeout=15,
            headers={"User-Agent": "AxiomResearch/1.0"},
            allow_redirects=True,
        )
        final_url = str(getattr(resp, "url", "") or url)
        try:
            http_client.validate_outbound_url(final_url, allow_private=False)
        except ValueError as exc:
            return {"url": final_url, "extracted": False, "error": str(exc)}
        if getattr(resp, "status_code", 200) >= 400 or not getattr(resp, "text", ""):
            return {"url": final_url, "extracted": False, "error": "Could not fetch page (paywall or blocked)."}
        downloaded = resp.text
        text = trafilatura.extract(downloaded, include_comments=False, include_tables=True)
        if not text or len(text.strip()) < 120:
            return {"url": final_url, "extracted": False, "error": "No readable article body found (likely paywalled)."}
        title = trafilatura.extract(downloaded, output_format="json", include_comments=False)
        meta = {}
        if title:
            try:
                meta = json.loads(title)
            except Exception:  # noqa: BLE001
                meta = {}
        return {
            "url": final_url,
            "title": meta.get("title") or "",
            "date": meta.get("date") or meta.get("source") or "",
            "author": meta.get("author") or "",
            "hostname": meta.get("hostname") or "",
            "text": text[:max_chars] + ("…[truncated]" if len(text) > max_chars else ""),
            "extracted": True,
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("read_article failed for %s: %s", url, exc)
        return {"url": url, "extracted": False, "error": str(exc)}


def market_sentiment(symbols: list[str] | None = None) -> dict[str, Any]:
    """Per-symbol news sentiment, best available free source.

    Provider chain (never guesses):
      1. Alpha Vantage NEWS_SENTIMENT (free key; real per-ticker scores).
      2. Marketaux (free key; per-entity sentiment).
      3. Finnhub news-sentiment (paid plan only).
      4. Keyless fallback: VADER lexicon over the fetched article titles +
         summaries (always available; transparent, text-based).
    """
    syms = symbols or _WATCH
    av = _av_sentiment(syms)
    if av.get("data"):
        return _fill_gaps({"provider": "alphavantage", "symbols": av["data"], "note": "Alpha Vantage NEWS_SENTIMENT"}, syms)
    ma = _marketaux_sentiment(syms)
    if ma.get("data"):
        return _fill_gaps({"provider": "marketaux", "symbols": ma["data"], "note": "Marketaux entity sentiment"}, syms)
    key = _finnhub_key()
    if key:
        fh = _finnhub_sentiment(syms)
        if fh.get("data"):
            return _fill_gaps({"provider": "finnhub", "symbols": fh["data"], "note": "Finnhub news-sentiment"}, syms)
    lex = _lexicon_sentiment(syms)
    note = "VADER lexicon over fetched article text (keyless)" if lex.get("data") else "sentiment unavailable"
    return {"provider": "lexicon", "symbols": lex.get("data", {}), "note": note}


def _fill_gaps(result: dict[str, Any], syms: list[str]) -> dict[str, Any]:
    """Fill any requested symbol the chosen provider didn't score with the
    keyless lexicon (transparent, source-marked)."""
    data = result.get("symbols") or {}
    missing = [s for s in syms if s not in data]
    if missing:
        lex = _lexicon_sentiment(missing).get("data") or {}
        for s in lex:
            data[s] = lex[s]
        result["symbols"] = data
        if lex:
            result["note"] = result.get("note", "") + " (+lexicon fill for gaps)"
    return result


# --------------------------------------------------------------------------
# sentiment providers
# --------------------------------------------------------------------------

_sentiment_cache: dict[str, tuple[float, dict]] = {}
_SENT_TTL = 600.0  # 15 min; protects AV's 25/day free quota


def _config_key(name: str) -> str:
    try:
        from .config import AgentConfig

        val = getattr(AgentConfig(), name, lambda: "")()
        if val:
            return val
    except Exception:  # noqa: BLE001
        pass
    return ""


def _av_sentiment(symbols: list[str]) -> dict[str, Any]:
    key = _config_key("alphavantage_api_key")
    if not key:
        return {}
    ck = "av:" + ",".join(sorted(symbols))
    cached = _sentiment_cache.get(ck)
    if cached and time.time() - cached[0] < _SENT_TTL:
        return cached[1]
    try:
        r = _http_get(
            "https://www.alphavantage.co/query",
            params={"function": "NEWS_SENTIMENT", "tickers": ",".join(symbols), "limit": "50", "apikey": key},
            timeout=_NEWS_TIMEOUT,
        )
        r.raise_for_status()
        d = r.json()
        feed = d.get("feed") or []
        if not feed:
            return {"data": {}, "error": "no feed"}
        agg = {s: [] for s in symbols}
        for item in feed:
            for ts in item.get("ticker_sentiment") or []:
                t = (ts.get("ticker") or "").upper()
                if t in agg and ts.get("ticker_sentiment_score") is not None:
                    agg[t].append(float(ts["ticker_sentiment_score"]))
        data = {}
        for s, scores in agg.items():
            if scores:
                avg = sum(scores) / len(scores)
                data[s] = {"score": round(avg, 4), "label": _score_label(avg), "n": len(scores), "source": "alphavantage"}
        out = {"data": data}
        _sentiment_cache[ck] = (time.time(), out)
        return out
    except Exception as exc:  # noqa: BLE001
        log.warning("alphavantage sentiment failed: %s", exc)
        return {}


def _marketaux_sentiment(symbols: list[str]) -> dict[str, Any]:
    key = _config_key("marketaux_api_key")
    if not key:
        return {}
    ck = "ma:" + ",".join(sorted(symbols))
    cached = _sentiment_cache.get(ck)
    if cached and time.time() - cached[0] < _SENT_TTL:
        return cached[1]
    try:
        r = _http_get(
            "https://api.marketaux.com/v1/news/all",
            params={"symbols": ",".join(symbols), "filter_entities": "true", "language": "en", "limit": "10", "api_token": key},
            timeout=_NEWS_TIMEOUT,
        )
        r.raise_for_status()
        d = r.json()
        rows = d.get("data") or []
        agg = {s: [] for s in symbols}
        for item in rows:
            for ent in item.get("entities") or []:
                t = (ent.get("symbol") or "").upper()
                if t in agg and ent.get("sentiment_score") is not None:
                    agg[t].append(float(ent["sentiment_score"]))
        data = {}
        for s, scores in agg.items():
            if scores:
                avg = sum(scores) / len(scores)
                data[s] = {"score": round(avg, 4), "label": _score_label(avg), "n": len(scores), "source": "marketaux"}
        out = {"data": data}
        _sentiment_cache[ck] = (time.time(), out)
        return out
    except Exception as exc:  # noqa: BLE001
        log.warning("marketaux sentiment failed: %s", exc)
        return {}


def _finnhub_sentiment(symbols: list[str]) -> dict[str, Any]:
    key = _finnhub_key()
    if not key:
        return {}
    data = {}
    for sym in symbols:
        try:
            r = _http_get(f"{FINNHUB_BASE}/news-sentiment", params={"symbol": sym, "token": key}, timeout=_NEWS_TIMEOUT)
            if r.status_code in (401, 403):
                return {"data": {}, "error": "paid tier"}
            r.raise_for_status()
            d = r.json()
            data[sym] = {
                "score": d.get("score"),
                "company_news_score": d.get("companyNewsScore"),
                "buzz": d.get("buzz"),
                "n": None,
                "source": "finnhub",
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("finnhub sentiment failed for %s: %s", sym, exc)
    return {"data": data}


def _lexicon_sentiment(symbols: list[str]) -> dict[str, Any]:
    """Keyless VADER sentiment over fetched news text for each symbol."""
    try:
        from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

        sia = SentimentIntensityAnalyzer()
    except Exception:  # noqa: BLE001
        return {}
    data = {}
    for sym in symbols:
        texts = []
        try:
            items = _yahoo_news("", [sym], limit=8)
            for it in items:
                parts = [it.get("title", ""), it.get("summary", "")]
                texts.append(" ".join(p for p in parts if p))
        except Exception:  # noqa: BLE001
            continue
        if not texts:
            continue
        scores = [sia.polarity_scores(t)["compound"] for t in texts]
        avg = sum(scores) / len(scores)
        data[sym] = {"score": round(avg, 4), "label": _score_label(avg), "n": len(scores), "source": "lexicon"}
    return {"data": data}


def _score_label(score: float) -> str:
    if score >= 0.25:
        return "bullish"
    if score <= -0.25:
        return "bearish"
    return "neutral"


# ---------------------------------------------------------------------------
# Web search (feature #2) — provider chain: Serper -> Brave -> DuckDuckGo
# ---------------------------------------------------------------------------


def _serper_key() -> str:
    try:
        from .config import AgentConfig

        key = AgentConfig().serper_api_key()
        if key:
            return key
    except Exception:  # noqa: BLE001
        pass
    return (os.environ.get("SERPER_API_KEY") or "").strip()


def _brave_key() -> str:
    try:
        from .config import AgentConfig

        key = AgentConfig().brave_api_key()
        if key:
            return key
    except Exception:  # noqa: BLE001
        pass
    return (os.environ.get("BRAVE_API_KEY") or "").strip()


def _serper_search(query: str, key: str, max_results: int) -> list[dict]:
    r = _http_post(
        "https://google.serper.dev/search",
        json={"q": query, "num": max_results},
        headers={"X-API-KEY": key, "Content-Type": "application/json"},
        timeout=_NEWS_TIMEOUT,
    )
    r.raise_for_status()
    data = r.json()
    out = []
    for it in (data.get("organic") or [])[:max_results]:
        out.append({"title": it.get("title", ""), "url": it.get("link", ""), "snippet": it.get("snippet", "")})
    return out


def _brave_search(query: str, key: str, max_results: int) -> list[dict]:
    r = _http_get(
        "https://api.search.brave.com/res/v1/web/search",
        params={"q": query, "count": max_results},
        headers={"X-Subscription-Token": key, "Accept": "application/json"},
        timeout=_NEWS_TIMEOUT,
    )
    r.raise_for_status()
    data = r.json()
    out = []
    for it in (data.get("web") or {}).get("results", [])[:max_results]:
        out.append({"title": it.get("title", ""), "url": it.get("url", ""), "snippet": it.get("description", "")})
    return out


def _ddg_search(query: str, max_results: int) -> list[dict]:
    """Keyless DuckDuckGo HTML fallback (no API key needed)."""
    r = _http_get(
        "https://html.duckduckgo.com/html/",
        params={"q": query},
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        timeout=_NEWS_TIMEOUT,
    )
    r.raise_for_status()
    html = r.text
    out = []
    # result blocks: <a class="result__a" href="...">Title</a> ... <a class="result__snippet" ...>snip</a>
    for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S | re.I):
        url, title = _news_link(m.group(1)), re.sub(r"<[^>]+>", "", m.group(2)).strip()
        out.append({"title": title, "url": url, "snippet": ""})
        if len(out) >= max_results:
            break
    if not out:
        # fall back to DDG lite
        r2 = _http_get(
            "https://lite.duckduckgo.com/lite/",
            params={"q": query},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=_NEWS_TIMEOUT,
        )
        for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', r2.text, re.S | re.I):
            title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
            if title and "duckduckgo" not in m.group(1):
                out.append({"title": title, "url": _news_link(m.group(1)), "snippet": ""})
            if len(out) >= max_results:
                break
    return out


def web_search(query: str, max_results: int = 8) -> dict:
    """Search the web for a query. Returns top results with title/url/snippet.

    Provider chain: Serper (SERPER_API_KEY) -> Brave (BRAVE_API_KEY) ->
    DuckDuckGo HTML (keyless fallback). The agent should follow important
    results with `read_article(url)` to ground claims in full text.
    """
    query = (query or "").strip()
    if not query:
        return {"error": "Provide a search query."}
    results: list[dict] = []
    source = "duckduckgo"
    serper = _serper_key()
    brave = _brave_key()
    try:
        if serper:
            results = _serper_search(query, serper, max_results)
            source = "serper"
        elif brave:
            results = _brave_search(query, brave, max_results)
            source = "brave"
        else:
            results = _ddg_search(query, max_results)
    except Exception as exc:  # noqa: BLE001
        log.warning("web_search failed: %s", exc)
        return {"query": query, "error": str(exc), "results": []}
    return {
        "query": query,
        "source": source,
        "results": [
            {
                "title": (r.get("title") or "")[:160],
                "url": _news_link(r.get("url", "")),
                "snippet": (r.get("snippet") or "")[:300],
            }
            for r in results
        ],
        "note": "Ground important claims by calling read_article(url) on the sources.",
    }
