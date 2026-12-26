"""Earnings + News AI summaries (feature #3).

AlphaSense/FinChat-style one-click AI summaries for a symbol in the deep-dive
view: a structured LLM summary of the latest earnings event, plus a
sentiment-graded recent news feed.

This module REUSES the existing news and LLM machinery — it does not invent a
second news fetch or a new provider:
  - news: ``app.agent.news.fetch_news`` (provider chain Finnhub -> Yahoo ->
    Google News RSS), same source the research agent uses.
  - LLM: ``app.agent.llm.make_client`` + ``client.chat(messages, [])``, the
    exact call pattern used by the rest of the agent (critic.py, brief.py,
    panel.py) against the configured LM Studio / OpenAI-compatible endpoint.

Every function is resilient: LLM failures, empty news and missing earnings
data degrade to a graceful partial result rather than raising, so the caller
never gets a 500.
"""

from __future__ import annotations

import datetime as _dt
import logging
import re
from typing import Any

from .agent.llm import make_client
from .agent.news import fetch_news

log = logging.getLogger("axiom.earnings")

_SENTIMENT_CACHE: dict[str, tuple[float, dict]] = {}
_SENT_TTL = 600.0


def _json_safe(obj: Any) -> Any:
    """Recursively coerce a value tree to JSON-safe native types."""
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, (_dt.datetime, _dt.date)):
        return obj.isoformat()
    if obj is None or isinstance(obj, (str, int, bool)):
        return obj
    try:
        return str(obj)
    except Exception:  # noqa: BLE001
        return None


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def recent_news(symbol: str, limit: int = 10) -> list[dict]:
    """Recent news for a symbol, reusing the app's existing news module.

    Returns a normalized list of ``{title, source, published_at, url, summary}``
    dicts. Returns ``[]`` gracefully when no news can be fetched.
    """
    symbol = (symbol or "").strip().upper()
    if not symbol:
        return []
    try:
        items = fetch_news(query=symbol, symbols=[symbol], limit=max(int(limit or 10), 1))
    except Exception as exc:  # noqa: BLE001
        log.warning("earnings recent_news failed for %s: %s", symbol, exc)
        return []
    out: list[dict] = []
    for it in items or []:
        out.append(
            {
                "title": it.get("title") or "",
                "source": it.get("source") or it.get("provider") or "",
                "published_at": it.get("date") or it.get("pubDate") or "",
                "url": it.get("link") or "",
                "summary": it.get("summary") or "",
            }
        )
    return out


def _earnings_related(news: list[dict]) -> list[dict]:
    """Filter news items that look earnings-related (headline/summary terms)."""
    pat = re.compile(
        r"(earnings|eps|quarter|q[1-4]\b|revenue|guidance|beat|miss|profit|loss|fiscal)",
        re.IGNORECASE,
    )
    out = []
    for it in news or []:
        text = " ".join(
            p for p in (it.get("title"), it.get("summary"), it.get("published_at")) if p
        )
        if pat.search(text):
            out.append(it)
    return out


def _extract_earnings_date(news: list[dict]) -> str | None:
    """Best-effort earnings date from news headlines (e.g. 'Q2 earnings' dates).

    Looks for an explicit date in an earnings headline (2025-01-30, Jan 30 2025,
    1/30/25, etc.). Returns None when not found.
    """
    pats = [
        r"(20\d{2})[-/](\d{1,2})[-/](\d{1,2})",
        r"(20\d{2})[-/](\d{1,2})",
        r"(\d{1,2})[-/](\d{1,2})[-/](20\d{2})",
        r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),?\s+(20\d{2})\b",
    ]
    for it in _earnings_related(news):
        text = " ".join(p for p in (it.get("title"), it.get("summary")) if p)
        for p in pats:
            m = re.search(p, text)
            if not m:
                continue
            g = m.groups()
            try:
                if len(g) == 3 and (pats.index(p) == 0 or pats.index(p) == 2):
                    if pats.index(p) == 0:
                        y, mo, d = int(g[0]), int(g[1]), int(g[2])
                    else:
                        mo, d, y = int(g[0]), int(g[1]), int(g[2])
                elif len(g) == 2:
                    y, mo, d = int(g[0]), int(g[1]), 1
                else:
                    mon, d, y = g
                    _MON = {
                        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                        "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
                    }
                    mo = _MON.get(mon[:3].lower())
                    d, y = int(d), int(y)
                return f"{y:04d}-{mo:02d}-{d:02d}"
            except (ValueError, TypeError, KeyError):
                continue
    return None


def _prompt_body(template_id: str, fallback: str) -> str:
    """A prompt from the registry (feature #93), else the shipped constant.

    Resolved lazily inside the function because pp.agent.prompts imports this
    module for its builtin catalogue — a module-level import here would be a cycle.
    """
    try:
        from .agent.prompts import active_body

        return active_body(template_id, fallback=fallback)
    except Exception:  # noqa: BLE001 — the shipped constant is a fine answer
        return fallback


def _llm_text(prompt: str, system: str) -> str | None:
    """Run one LLM chat call and return the plain text reply (None on failure)."""
    try:
        client = make_client(_cfg())
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]
        reply = client.chat(messages, [])
        text = (
            reply.get("raw")
            or reply.get("report")
            or reply.get("content")
            or ""
        )
        text = str(text).strip()
        return text or None
    except Exception as exc:  # noqa: BLE001
        log.warning("earnings LLM call failed: %s", exc)
        return None


def _cfg():
    """Build the agent config (cached) exactly as the rest of the app does."""
    from .agent.config import AgentConfig

    return AgentConfig()


_SUMMARY_SYSTEM = (
    "You are a concise financial research assistant. Given a company's recent "
    "news headlines and any available earnings context, produce a SHORT earnings "
    "summary. Reply with a single JSON object of exactly this shape (no markdown, "
    "no commentary): "
    '{"summary": "2-4 sentence plain-language summary of the latest earnings '
    'event/highlights", "sentiment": "positive"|"neutral"|"negative", '
    '"key_points": ["3-6 bullet insights grounded ONLY in the provided headlines"]}'
)

_SENTIMENT_SYSTEM = (
    "You are a financial sentiment analyst. Given a list of recent news headlines "
    "for a single ticker, grade the overall sentiment. Reply with a single JSON "
    "object of exactly this shape (no markdown, no commentary): "
    '{"sentiment": "positive"|"neutral"|"negative", "score": <number from -1.0 to '
    '1.0>, "headline": "one short sentence summarizing the sentiment read"}'
)


def _parse_json_obj(text: str) -> dict | None:
    """Tolerant extraction of the first balanced JSON object from a reply."""
    from .agent.llm import BaseClient

    try:
        return BaseClient._extract_json_object(text or "")
    except Exception:  # noqa: BLE001
        return None


def earnings_summary(symbol: str) -> dict:
    """AI summary of a company's latest earnings event.

    Fetches recent news (reusing the app's news module), isolates earnings-
    related headlines, and asks the LLM for a structured summary + sentiment.
    Always returns a dict; on LLM failure or missing data it degrades to a
    partial result with a ``note`` explaining what came through.
    """
    symbol = (symbol or "").strip().upper()
    base: dict = {
        "symbol": symbol,
        "earnings_date": None,
        "summary": "",
        "sentiment": None,
        "key_points": [],
        "generated_at": _now_iso(),
        "note": "",
    }
    if not symbol:
        base["note"] = "No symbol provided."
        return base

    news = recent_news(symbol, limit=15)
    earnings_news = _earnings_related(news)
    earnings_date = _extract_earnings_date(news)

    headlines = [it.get("title") for it in (earnings_news or news) if it.get("title")]

    if not headlines:
        base["note"] = "No recent news available — could not generate an AI earnings summary."
        return base

    base["earnings_date"] = earnings_date

    prompt_lines = [f"Ticker: {symbol}"]
    if earnings_date:
        prompt_lines.append(f"Inferred earnings date: {earnings_date}")
    prompt_lines.append("Recent news headlines:")
    for h in headlines[:15]:
        prompt_lines.append(f"- {h}")
    prompt_lines.append("Reply with the JSON object only.")

    try:
        llm_reply = _llm_text("\n".join(prompt_lines), _prompt_body("earnings.summary", _SUMMARY_SYSTEM)) or ""
    except Exception as exc:  # noqa: BLE001
        log.warning("earnings summary LLM call raised: %s", exc)
        llm_reply = ""
    result = _parse_json_obj(llm_reply)
    if not result:
        # LLM unavailable / malformed -> graceful partial from the headlines
        base["summary"] = " ".join(headlines[:3]) or ""
        base["note"] = (
            "AI summary unavailable (LLM did not respond). Showing raw headlines instead."
        )
        return base

    base["summary"] = str(result.get("summary") or "").strip()
    sent = (str(result.get("sentiment") or "").strip().lower())
    if sent in ("positive", "neutral", "negative"):
        base["sentiment"] = sent
    else:
        base["sentiment"] = None
    base["key_points"] = [
        str(k).strip() for k in (result.get("key_points") or []) if str(k).strip()
    ][:6]

    if not base["summary"]:
        base["summary"] = " ".join(headlines[:3]) or ""
        base["note"] = "Partial result — LLM returned no summary text."
    return base


def news_sentiment(symbol: str, limit: int = 10) -> dict:
    """LLM-graded sentiment over a symbol's recent news.

    Returns ``{symbol, sentiment, score, headline, top_articles, generated_at}``.
    Degrades gracefully: if the LLM is unavailable it falls back to a simple
    heuristic label derived from the available (non-LLM) news data, or to a
    neutral/None result with a note. Results are cached briefly to avoid
    hammering the LLM.
    """
    symbol = (symbol or "").strip().upper()
    base: dict = {
        "symbol": symbol,
        "sentiment": None,
        "score": None,
        "headline": "",
        "top_articles": [],
        "generated_at": _now_iso(),
        "note": "",
    }
    if not symbol:
        base["note"] = "No symbol provided."
        return base

    cache_key = symbol + f":{int(limit or 10)}"
    now = _dt.datetime.now(_dt.timezone.utc).timestamp()
    cached = _SENTIMENT_CACHE.get(cache_key)
    if cached and now - cached[0] < _SENT_TTL:
        return cached[1]

    news = recent_news(symbol, limit=int(limit or 10))
    base["top_articles"] = _json_safe(news[: int(limit or 10)])

    if not news:
        base["note"] = "No recent news available for sentiment analysis."
        return base

    headlines = [it.get("title") for it in news if it.get("title")][:10]
    prompt_lines = [f"Ticker: {symbol}", "Recent news headlines:"]
    prompt_lines += [f"- {h}" for h in headlines]
    prompt_lines.append("Reply with the JSON object only.")

    try:
        llm_reply = _llm_text("\n".join(prompt_lines), _prompt_body("earnings.sentiment", _SENTIMENT_SYSTEM)) or ""
    except Exception as exc:  # noqa: BLE001
        log.warning("news sentiment LLM call raised: %s", exc)
        llm_reply = ""
    result = _parse_json_obj(llm_reply)

    if result and result.get("sentiment") in ("positive", "neutral", "negative"):
        base["sentiment"] = str(result["sentiment"])
        try:
            score = float(result.get("score"))
            base["score"] = max(-1.0, min(1.0, round(score, 3)))
        except (TypeError, ValueError):
            base["score"] = None
        base["headline"] = str(result.get("headline") or "").strip()
    else:
        # heuristic fallback when the LLM is unavailable / malformed
        label, score = _heuristic_sentiment(headlines)
        base["sentiment"] = label
        base["score"] = score
        base["note"] = (
            "LLM sentiment unavailable — used a keyless heuristic over the "
            "headline text instead."
        )

    _SENTIMENT_CACHE[cache_key] = (
        _dt.datetime.now(_dt.timezone.utc).timestamp(),
        base,
    )
    return base


_POS_WORDS = re.compile(
    r"\b(beat|gain|rise|rises|surge|record|strong|growth|profit|outperform|upgrade|positive|rally|boost|jump)\b",
    re.IGNORECASE,
)
_NEG_WORDS = re.compile(
    r"\b(miss|drop|fall|fell|decline|weak|loss|down|downgrade|negative|cut|slump|plunge|layoff|investigat|lawsuit|risk)\b",
    re.IGNORECASE,
)


def _heuristic_sentiment(headlines: list[str]) -> tuple[str, float | None]:
    """Keyless lexicon-ish heuristic over headlines (never invents numbers)."""
    texts = [h or "" for h in headlines]
    joined = " ".join(texts)
    if not joined.strip():
        return "neutral", None
    pos = len(_POS_WORDS.findall(joined))
    neg = len(_NEG_WORDS.findall(joined))
    score = None
    if pos or neg:
        total = pos + neg
        score = round((pos - neg) / total, 3)
        score = max(-1.0, min(1.0, score))
        if score > 0.15:
            label = "positive"
        elif score < -0.15:
            label = "negative"
        else:
            label = "neutral"
    else:
        label = "neutral"
    return label, score
