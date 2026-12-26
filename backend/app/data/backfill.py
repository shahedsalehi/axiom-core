"""Backfill the document archive from Finnhub company-news.

The archive only holds what was fetched while it existed, so a date last month is still
"unknown" until something backfills it. Finnhub's company-news endpoint accepts a date range
(the free tier serves the last year), which makes it the one free source that can fill history
per symbol — and, unlike a general market feed, each item is genuinely *about* that symbol.

Constraints this module respects:

* **Free-tier window.** A start older than a year is clamped, because Finnhub returns nothing
  for it and silently pretending otherwise would leave holes that look like quiet news days.
* **60 calls/minute.** Calls are paced; a 429 waits and retries once, then moves on.
* **Fail-soft.** A symbol that fails is recorded and the run continues.
* **One run at a time.** A second start returns the running state instead of doubling the calls.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, timedelta
from typing import Any, Callable

from ..core.redact import redact_text
from . import http_client, telemetry

log = logging.getLogger("axiom.data.backfill")

FINNHUB_NEWS_URL = "https://finnhub.io/api/v1/company-news"
YAHOO_RSS_URL = "https://feeds.finance.yahoo.com/rss/2.0/headline"
GOOGLE_RSS_URL = "https://news.google.com/rss/search"
_RSS_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AxiomTradingDesk/1.0)"}
MAX_SYMBOLS = 60
MAX_CHUNK_DAYS = 120
DEFAULT_CHUNK_DAYS = 90
#: Free tier: 60 requests/minute. One request per 1.1 s stays under it with headroom.
DEFAULT_SLEEP_S = 1.1
#: The free tier will not serve older than a year; asking is a wasted call.
MAX_LOOKBACK_DAYS = 365

_lock = threading.Lock()
_state: dict[str, Any] = {"running": False}
_thread: threading.Thread | None = None


def _key() -> str:
    from ..agent.news import _finnhub_key

    return _finnhub_key()


def _clamp(start: str, end: str) -> tuple[str, str]:
    """Keep the request inside the window the free tier will answer."""
    try:
        end_d = date.fromisoformat(end[:10])
    except ValueError:
        end_d = date.today()
    try:
        start_d = date.fromisoformat(start[:10])
    except ValueError:
        start_d = end_d - timedelta(days=MAX_LOOKBACK_DAYS)
    floor = date.today() - timedelta(days=MAX_LOOKBACK_DAYS)
    if start_d < floor:
        start_d = floor
    if end_d > date.today():
        end_d = date.today()
    if end_d < start_d:
        end_d = start_d
    return start_d.isoformat(), end_d.isoformat()


def _chunks(start: str, end: str, chunk_days: int) -> list[tuple[str, str]]:
    step = max(1, min(int(chunk_days or DEFAULT_CHUNK_DAYS), MAX_CHUNK_DAYS))
    out: list[tuple[str, str]] = []
    cursor = date.fromisoformat(start)
    stop = date.fromisoformat(end)
    while cursor <= stop:
        chunk_end = min(cursor + timedelta(days=step - 1), stop)
        out.append((cursor.isoformat(), chunk_end.isoformat()))
        cursor = chunk_end + timedelta(days=1)
    return out


def _one_chunk(symbol: str, start: str, end: str) -> tuple[list[dict], str]:
    """One company-news request. Returns (normalised items, error)."""
    key = _key()
    if not key:
        return [], "no Finnhub key configured (Settings -> Finnhub API key, or FINNHUB_API_KEY)"
    started = time.perf_counter()
    try:
        resp = http_client.get(
            FINNHUB_NEWS_URL,
            params={"symbol": symbol, "from": start, "to": end, "token": key},
            timeout=25.0,
        )
        status = int(getattr(resp, "status_code", 0) or 0)
        if status == 429:
            telemetry.fetch_log().record(
                provider="finnhub", operation="archive", symbol=symbol, ok=False, status=status,
                duration_ms=(time.perf_counter() - started) * 1000.0,
                error="429 Too Many Requests", error_class="rate_limit", rate_limited=True,
            )
            time.sleep(5.0)
            resp = http_client.get(
                FINNHUB_NEWS_URL,
                params={"symbol": symbol, "from": start, "to": end, "token": key},
                timeout=25.0,
            )
            status = int(getattr(resp, "status_code", 0) or 0)
            if status == 429:
                return [], "rate limited"
        resp.raise_for_status()
        rows = resp.json() or []
        items = []
        for row in rows:
            stamp = row.get("datetime")
            if not stamp:
                continue
            when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(int(stamp)))
            items.append(
                {
                    "title": row.get("headline", ""),
                    "summary": row.get("summary", ""),
                    "date": when,
                    "link": row.get("url", ""),
                    "provider": "finnhub",
                    "related": row.get("related", "") or symbol,
                    "source": row.get("source", ""),
                }
            )
        telemetry.fetch_log().record(
            provider="finnhub", operation="archive", symbol=symbol, ok=True, status=status,
            rows=len(items), duration_ms=(time.perf_counter() - started) * 1000.0,
        )
        return items, ""
    except Exception as exc:  # noqa: BLE001
        telemetry.fetch_log().record(
            provider="finnhub", operation="archive", symbol=symbol, ok=False, status=None,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            error=redact_text(str(exc)), error_class=telemetry.classify_error(exc),
            rate_limited=telemetry.looks_rate_limited(None, str(exc)),
        )
        return [], redact_text(str(exc))[:200]


def _rss_items(url: str, params: dict[str, Any], symbol: str, provider: str) -> list[dict]:
    """Parse an RSS headline feed. Yahoo and Google both date items in RFC 822."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime

    resp = http_client.get(url, params=params, headers=_RSS_HEADERS, timeout=20.0)
    resp.raise_for_status()
    root = ET.fromstring(resp.text or "")
    items: list[dict] = []
    for node in root.iter("item"):
        title = (node.findtext("title") or "").strip()
        if not title:
            continue
        published = (node.findtext("pubDate") or "").strip()
        when = ""
        if published:
            try:
                when = parsedate_to_datetime(published).strftime("%Y-%m-%d %H:%M")
            except (TypeError, ValueError):
                when = ""
        source = (node.findtext("source") or "").strip()
        items.append(
            {
                "title": title,
                "summary": (node.findtext("description") or "").strip()[:1200],
                "date": when,
                "link": (node.findtext("link") or "").strip(),
                "provider": provider,
                "source": source or provider,
                # The feed was queried FOR this symbol (Yahoo's s=, Google's q=), so its items
                # belong to it. This is the one place a feed's scope, not its text, is the
                # evidence of relevance.
                "related": symbol,
            }
        )
    return items


def _yahoo_items(symbol: str, limit: int = 30) -> tuple[list[dict], str]:
    """Free forward-only coverage for a symbol Finnhub refuses.

    Yahoo's `/v1/finance/search` news endpoint returns nothing unauthenticated now (checked
    2026-10-21), so this uses Yahoo's **headline RSS** (`s=<symbol>`), then Google News RSS as a
    second attempt. Both carry `pubDate`, so items are datable; neither can be date-ranged,
    which is why this only covers the present forward.
    """
    started = time.perf_counter()
    errors: list[str] = []
    for url, params, provider in (
        (YAHOO_RSS_URL, {"s": symbol, "region": "US", "lang": "en-US"}, "yahoo-rss"),
        (GOOGLE_RSS_URL, {"q": f"{symbol} stock", "hl": "en-US", "gl": "US", "ceid": "US:en"}, "google-news"),
    ):
        try:
            items = _rss_items(url, params, symbol, provider)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{provider}: {redact_text(str(exc))[:120]}")
            continue
        items = items[:limit]
        if items:
            telemetry.fetch_log().record(
                provider=provider, operation="archive", symbol=symbol, ok=True, status=200,
                rows=len(items), duration_ms=(time.perf_counter() - started) * 1000.0,
            )
            return items, ""
        errors.append(f"{provider}: no items")
    telemetry.fetch_log().record(
        provider="yahoo-rss", operation="archive", symbol=symbol, ok=False, status=None,
        duration_ms=(time.perf_counter() - started) * 1000.0,
        error="; ".join(errors)[:200], error_class="no_data",
    )
    return [], "; ".join(errors)


def backfill(
    symbols: list[str],
    start: str,
    end: str,
    *,
    chunk_days: int = DEFAULT_CHUNK_DAYS,
    sleep_s: float = DEFAULT_SLEEP_S,
    yahoo_fallback: bool = True,
    progress: Callable[[dict], None] | None = None,
) -> dict[str, Any]:
    """Fetch company news per symbol over a range and store it. Synchronous."""
    from .documents import document_store

    wanted = [s.strip().upper() for s in symbols if s and s.strip()][:MAX_SYMBOLS]
    if not wanted:
        raise ValueError("no symbols to backfill")
    span_start, span_end = _clamp(start, end)
    chunks = _chunks(span_start, span_end, chunk_days)
    store = document_store()
    result: dict[str, Any] = {
        "start": span_start,
        "end": span_end,
        "symbols": wanted,
        "chunks_per_symbol": len(chunks),
        "calls": 0,
        "saved": 0,
        "errors": [],
        "unsupported": [],
        "fallback": [],
        "fallback_saved": 0,
    }
    for index, symbol in enumerate(wanted, start=1):
        saved_here = 0
        for chunk_start, chunk_end in chunks:
            items, error = _one_chunk(symbol, chunk_start, chunk_end)
            result["calls"] += 1
            if error:
                result["errors"].append(f"{symbol} {chunk_start}..{chunk_end}: {error}")
                # A 403 means this symbol is not on the plan (Finnhub's free tier does not
                # serve TSX names). Retrying the other chunks only burns calls.
                if "403" in error:
                    result["unsupported"].append(symbol)
                    # Forward-only coverage: Yahoo cannot be date-ranged, but it can still
                    # archive what is published from now on for a symbol the plan excludes.
                    if yahoo_fallback:
                        items, yerr = _yahoo_items(symbol)
                        if items:
                            result["fallback_saved"] += store.save(items, symbol=symbol)
                        result["fallback"].append(symbol)
                        if yerr:
                            result["errors"].append(f"{symbol} yahoo fallback: {yerr}")
                    break
            elif items:
                saved_here += store.save(items, symbol=symbol)
            if sleep_s:
                time.sleep(float(sleep_s))
        result["saved"] += saved_here
        result["symbols_done"] = index
        result["current"] = symbol
        if progress is not None:
            try:
                progress(dict(result))
            except Exception:  # noqa: BLE001
                pass
    result["symbols_done"] = len(wanted)
    result["current"] = ""
    return result


def start_backfill(
    symbols: list[str],
    start: str,
    end: str,
    *,
    chunk_days: int = DEFAULT_CHUNK_DAYS,
    yahoo_fallback: bool = True,
) -> dict[str, Any]:
    """Run the backfill on a daemon thread; returns the (shared) status document."""
    global _thread
    with _lock:
        if _state.get("running"):
            return dict(_state)
        _state.clear()
        _state.update(
            {
                "running": True,
                "started_at": time.time(),
                "finished_at": None,
                "symbols_total": len([s for s in symbols if s and s.strip()][:MAX_SYMBOLS]),
                "symbols_done": 0,
                "calls": 0,
                "saved": 0,
                "errors": [],
                "unsupported": [],
                "fallback": [],
                "fallback_saved": 0,
                "current": "",
            }
        )

    def _work() -> None:
        try:
            result = backfill(symbols, start, end, chunk_days=chunk_days, yahoo_fallback=yahoo_fallback)
            with _lock:
                _state.update(
                    {
                        k: v
                        for k, v in result.items()
                        if k in ("calls", "saved", "errors", "unsupported", "fallback", "fallback_saved")
                    }
                )
                _state["running"] = False
                _state["finished_at"] = time.time()
        except Exception as exc:  # noqa: BLE001
            log.warning("archive backfill failed: %s", exc)
            with _lock:
                _state["running"] = False
                _state["finished_at"] = time.time()
                _state["errors"] = [*_state.get("errors", []), redact_text(str(exc))[:300]]

    # Snapshot the initial state BEFORE the thread starts: a fast run can finish before this
    # function returns, and the caller is asking "did it start", not "is it still going".
    initial = dict(_state)
    _thread = threading.Thread(target=_work, name="archive-backfill", daemon=True)
    _thread.start()
    return initial


def status() -> dict[str, Any]:
    with _lock:
        return dict(_state)


def reset() -> None:
    """Forget the last run (tests)."""
    global _thread
    with _lock:
        _state.clear()
        _state["running"] = False
    _thread = None


__all__ = ["backfill", "reset", "start_backfill", "status"]
