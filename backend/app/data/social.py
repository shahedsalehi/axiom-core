"""Social sentiment: StockTwits cashtags and Reddit search, with honest time semantics.

TradingAgents makes a good case for retail tone as an input, and it also documents the trap:
these feeds are **not archived**. A run dated last month cannot see last month's posts, and
pretending otherwise silently leaks today's chatter into a historical test. So every
historical request returns ``as_of_unavailable: true`` with no posts, and the prompt is told
to treat the source as missing.

Both endpoints are free and keyless. They are rate-limited (StockTwits especially), so every
attempt is recorded in `data_fetch_log` and a 429 is visible on the Data sources panel.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date, datetime, timezone
from typing import Any

from . import http_client, telemetry

log = logging.getLogger("axiom.data.social")

STOCKTWITS_URL = "https://api.stocktwits.com/api/2/streams/symbol/{symbol}.json"
REDDIT_URL = "https://www.reddit.com/r/{sub}/search.json"
REDDIT_OAUTH_URL = "https://oauth.reddit.com/r/{sub}/search.json"
REDDIT_TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
SUBREDDITS = ("wallstreetbets", "stocks", "investing")
CRYPTO_SUBREDDITS = ("CryptoCurrency", "CryptoMarkets", "Bitcoin")
_HEADERS = {"User-Agent": "AxiomTradingDesk/1.0 (self-hosted research)"}
_TIMEOUT = 15.0
_TTL = 900.0  # 15 minutes: social chatter is not tick data, but it is not daily either
_REDDIT_BLOCK_TTL = 1800.0  # 30-min circuit breaker after unauthenticated HTTP 403
_CACHE: dict[str, tuple[float, dict]] = {}
_REDDIT_TOKEN: tuple[float, str] | None = None
_REDDIT_BLOCKED_UNTIL: float = 0.0


def _now() -> float:
    return time.time()


def _is_historical(as_of: str | None) -> bool:
    """True when the requested date is before today (feeds cannot be rewound)."""
    if not as_of:
        return False
    try:
        wanted = date.fromisoformat(str(as_of)[:10])
    except ValueError:
        return False
    return (date.today() - wanted).days > 1


def _record(provider: str, symbol: str, ok: bool, status: int | None, rows: int, started: float, error: str = "") -> None:
    telemetry.fetch_log().record(
        provider=provider,
        operation="social",
        symbol=symbol,
        ok=ok,
        status=status,
        rows=rows,
        duration_ms=(time.perf_counter() - started) * 1000.0,
        error=error,
        error_class=telemetry.classify_error(error or None),
        rate_limited=telemetry.looks_rate_limited(status, error),
    )


def _stocktwits(symbol: str, limit: int = 30) -> dict[str, Any]:
    started = time.perf_counter()
    url = STOCKTWITS_URL.format(symbol=symbol.upper())
    try:
        resp = http_client.get(url, timeout=_TIMEOUT, headers=_HEADERS)
        status = int(getattr(resp, "status_code", 0) or 0)
        if status == 429:
            _record("stocktwits", symbol, False, status, 0, started, "429 Too Many Requests")
            return {"ok": False, "error": "rate limited", "rate_limited": True, "messages": []}
        resp.raise_for_status()
        payload = resp.json()
        raw = (payload.get("messages") or [])[:limit]
        messages = []
        counts = {"bullish": 0, "bearish": 0, "neutral": 0}
        for item in raw:
            basic = ((item.get("entities") or {}).get("sentiment") or {}).get("basic")
            stance = str(basic or "").lower()
            if stance == "bullish":
                counts["bullish"] += 1
            elif stance == "bearish":
                counts["bearish"] += 1
            else:
                stance = "neutral"
                counts["neutral"] += 1
            messages.append(
                {
                    "at": item.get("created_at"),
                    "stance": stance,
                    "user": ((item.get("user") or {}).get("username") or "")[:40],
                    "body": str(item.get("body") or "")[:400],
                }
            )
        _record("stocktwits", symbol, True, status, len(messages), started)
        return {
            "ok": True,
            "messages": messages,
            "count": len(messages),
            "stances": counts,
            "labelled": counts["bullish"] + counts["bearish"],
            "note": "labels are the poster's own Bullish/Bearish tag, not a classifier",
        }
    except Exception as exc:  # noqa: BLE001
        _record("stocktwits", symbol, False, None, 0, started, str(exc))
        return {"ok": False, "error": str(exc)[:200], "messages": []}


def _subreddits_for(symbol: str) -> tuple[str, ...]:
    return CRYPTO_SUBREDDITS if symbol.upper().endswith("-USD") else SUBREDDITS


def _reddit_enabled() -> bool:
    raw = os.environ.get("AXIOM_REDDIT_ENABLED", "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _reddit_headers(token: str | None = None) -> dict[str, str]:
    ua = os.environ.get("REDDIT_USER_AGENT", "").strip() or _HEADERS["User-Agent"]
    headers = {"User-Agent": ua}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _reddit_oauth_token() -> str | None:
    """Fetch/cache an app-only Reddit OAuth2 bearer token when creds are configured."""
    global _REDDIT_TOKEN
    cid = os.environ.get("REDDIT_CLIENT_ID", "").strip()
    csec = os.environ.get("REDDIT_CLIENT_SECRET", "").strip()
    if not cid or not csec:
        return None
    now = _now()
    if _REDDIT_TOKEN and _REDDIT_TOKEN[0] > now:
        return _REDDIT_TOKEN[1]
    try:
        resp = http_client.post(
            REDDIT_TOKEN_URL,
            data={"grant_type": "client_credentials"},
            auth=(cid, csec),
            headers=_reddit_headers(),
            timeout=_TIMEOUT,
        )
        resp.raise_for_status()
        body = resp.json() or {}
        tok = str(body.get("access_token") or "").strip()
        if not tok:
            return None
        expires_in = float(body.get("expires_in") or 3600.0)
        _REDDIT_TOKEN = (now + max(60.0, expires_in - 60.0), tok)
        return tok
    except Exception as exc:  # noqa: BLE001
        log.warning("reddit oauth token fetch failed: %s", exc)
        return None


def _reddit(symbol: str, per_sub: int = 12) -> dict[str, Any]:
    global _REDDIT_BLOCKED_UNTIL
    subs = list(_subreddits_for(symbol))
    if not _reddit_enabled():
        return {
            "ok": False,
            "disabled": True,
            "posts": [],
            "count": 0,
            "subreddits": subs,
            "errors": [],
            "rate_limited": False,
            "note": "Reddit disabled via AXIOM_REDDIT_ENABLED=0",
        }

    token = _reddit_oauth_token()
    if not token and _now() < _REDDIT_BLOCKED_UNTIL:
        return {
            "ok": False,
            "blocked": True,
            "posts": [],
            "count": 0,
            "subreddits": subs,
            "errors": ["reddit blocked (403 cooldown)"],
            "rate_limited": False,
            "note": "Skipped after recent HTTP 403; configure REDDIT_CLIENT_ID/SECRET or set AXIOM_REDDIT_ENABLED=0.",
        }

    started = time.perf_counter()
    wanted = symbol.upper()
    posts: list[dict] = []
    errors: list[str] = []
    rate_limited = False
    url_tpl = REDDIT_OAUTH_URL if token else REDDIT_URL
    headers = _reddit_headers(token)
    for sub in subs:
        url = url_tpl.format(sub=sub)
        try:
            resp = http_client.get(
                url,
                params={"q": wanted, "restrict_sr": 1, "sort": "new", "limit": per_sub, "t": "week"},
                timeout=_TIMEOUT,
                headers=headers,
            )
            status = int(getattr(resp, "status_code", 0) or 0)
            if status == 403:
                errors.append(f"r/{sub}: blocked (403)")
                _record("reddit", symbol, False, 403, 0, started, "403 Blocked")
                if not token:
                    _REDDIT_BLOCKED_UNTIL = _now() + _REDDIT_BLOCK_TTL
                break
            if status == 429:
                rate_limited = True
                errors.append(f"r/{sub}: rate limited")
                _record("reddit", symbol, False, status, 0, started, "429 Too Many Requests")
                continue
            resp.raise_for_status()
            children = ((resp.json().get("data") or {}).get("children") or [])[:per_sub]
            for child in children:
                data = child.get("data") or {}
                posts.append(
                    {
                        "subreddit": data.get("subreddit") or sub,
                        "title": str(data.get("title") or "")[:200],
                        "body": str(data.get("selftext") or "")[:400],
                        "score": data.get("score"),
                        "comments": data.get("num_comments"),
                        "at": data.get("created_utc"),
                    }
                )
            _record("reddit", symbol, True, status, len(children), started)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"r/{sub}: {str(exc)[:80]}")
            _record("reddit", symbol, False, None, 0, started, str(exc))
    return {
        "ok": bool(posts),
        "posts": posts,
        "count": len(posts),
        "subreddits": subs,
        "errors": errors,
        "rate_limited": rate_limited,
        "note": "no vote or comment weighting is applied; judge a post by its body",
    }


def social_sentiment(symbol: str, days: int = 7, as_of: str | None = None) -> dict[str, Any]:
    """Retail tone for a symbol. Returns no posts (and says why) for a historical date."""
    sym = (symbol or "").strip().upper()
    if not sym:
        raise ValueError("'symbol' is required")
    window = max(1, min(int(days or 7), 30))
    if _is_historical(as_of):
        return {
            "ok": True,
            "symbol": sym,
            "as_of": str(as_of)[:10],
            "window_days": window,
            "as_of_unavailable": True,
            "stocktwits": {"messages": [], "count": 0},
            "reddit": {"posts": [], "count": 0},
            "note": (
                "StockTwits and Reddit do not archive posts per day, so this source cannot be "
                "rewound. Treat retail sentiment as UNKNOWN for this date; do not substitute "
                "today's chatter."
            ),
        }

    key = f"{sym}:{window}"
    cached = _CACHE.get(key)
    if cached and _now() - cached[0] < _TTL:
        return dict(cached[1])

    started = time.perf_counter()
    st = _stocktwits(sym)
    rd = _reddit(sym)
    out = {
        "ok": bool(st.get("ok") or rd.get("ok")),
        "symbol": sym,
        "as_of": str(as_of)[:10] if as_of else date.today().isoformat(),
        "window_days": window,
        "as_of_unavailable": False,
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stocktwits": st,
        "reddit": rd,
        "counts": {
            "stocktwits": st.get("count", 0),
            "reddit": rd.get("count", 0),
            "bullish": (st.get("stances") or {}).get("bullish", 0),
            "bearish": (st.get("stances") or {}).get("bearish", 0),
            "unlabelled": (st.get("stances") or {}).get("neutral", 0),
        },
        "notes": [
            "These feeds are live-only: no post is dated by a trading day, so read the count "
            "as a sample of the last few days.",
            "A ratio needs its sample size: 3 bullish posts is not a signal.",
        ],
        "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1),
    }
    _CACHE[key] = (_now(), out)
    return dict(out)


__all__ = ["CRYPTO_SUBREDDITS", "SUBREDDITS", "social_sentiment"]
