"""Leased web-search proxy for Hybrid RAG (P1-3 §11.4.2, "lease don't build").

Thin shim that fans out to rented providers when keys are present and falls
back to the local keyless path otherwise:

    TAVILY_API_KEY set → Tavily search
    elif EXA_API_KEY set → Exa search
    else → local ``news.web_search`` (Serper → Brave → DuckDuckGo keyless)

:func:`rerank` is the optional second pass (top-20 → top-8): Cohere Rerank
when ``COHERE_API_KEY`` is set, else the dependency-free local-mini ranker
(trigram overlap), else identity. Gated by ``AXIOM_RERANK_ENABLED`` (default
off → identity).

No credential is ever required: absence is not an error, and every failure
degrades (never raises — endpoints must never 500 for lack of keys).
"""

from __future__ import annotations

import logging
import os
from typing import Any

log = logging.getLogger("axiom.vault")

_TAVILY_URL = "https://api.tavily.com/search"
_EXA_URL = "https://api.exa.ai/search"
_COHERE_URL = "https://api.cohere.com/v2/rerank"
_TIMEOUT = 15


def _clean(v: Any, limit: int) -> str:
    return str(v or "")[:limit]


def _normalize(title: Any, url: Any, snippet: Any, provider: str, symbols: list[str] | None = None) -> dict:
    doc: dict = {
        "title": _clean(title, 160),
        "url": _clean(url, 500),
        "snippet": _clean(snippet, 300),
        "provider": provider,
    }
    if symbols:
        doc["symbols"] = list(symbols)
    return doc


def _tavily_search(query: str, top_k: int) -> list[dict] | None:
    """Tavily search; None when unkeyed or on any failure (fall through)."""
    key = (os.environ.get("TAVILY_API_KEY") or "").strip()
    if not key:
        return None
    try:
        from ..data.http_client import post as _post

        r = _post(
            _TAVILY_URL,
            headers={"Authorization": "Bearer {}".format(key)},
            json={"query": query, "max_results": top_k, "search_depth": "basic"},
            timeout=_TIMEOUT,
        )
        r.raise_for_status()
        return [
            _normalize(it.get("title"), it.get("url"), it.get("content"), "tavily")
            for it in (r.json().get("results") or [])
            if it.get("url")
        ][:top_k]
    except Exception as exc:  # noqa: BLE001 — leased path, fall through
        log.info("vault: tavily failed (%s); falling through", exc)
        return None


def _exa_search(query: str, top_k: int) -> list[dict] | None:
    """Exa search; None when unkeyed or on any failure (fall through)."""
    key = (os.environ.get("EXA_API_KEY") or "").strip()
    if not key:
        return None
    try:
        from ..data.http_client import post as _post

        r = _post(
            _EXA_URL,
            headers={"x-api-key": key},
            json={"query": query, "numResults": top_k},
            timeout=_TIMEOUT,
        )
        r.raise_for_status()
        return [
            _normalize(it.get("title"), it.get("url"), it.get("text"), "exa")
            for it in (r.json().get("results") or [])
            if it.get("url")
        ][:top_k]
    except Exception as exc:  # noqa: BLE001 — leased path, fall through
        log.info("vault: exa failed (%s); falling through", exc)
        return None


def _local_search(query: str, top_k: int) -> list[dict]:
    """Local keyless fallback via ``news.web_search``; [] on any failure."""
    try:
        from .news import web_search

        payload = web_search(query, max_results=top_k) or {}
        return [
            _normalize(r.get("title"), r.get("url"), r.get("snippet"),
                       str(payload.get("source") or "local"))
            for r in (payload.get("results") or [])
        ][:top_k]
    except Exception as exc:  # noqa: BLE001 — retrieval must never 500
        log.info("vault: local search failed (%s)", exc)
        return []


def vault_search(query: str, top_k: int = 8, symbols: list[str] | None = None) -> list[dict]:
    """Leased-first web search: Tavily → Exa → local. Never raises.

    Returns ``[{title, url, snippet, provider[, symbols]}]``; empty list when
    the query is blank or every provider fails. Absence of keys is not an
    error — the local path serves keyless.
    """
    query = (query or "").strip()
    if not query:
        return []
    try:
        top_k = max(1, min(20, int(top_k)))
    except (TypeError, ValueError):
        top_k = 8
    syms = [str(s).strip() for s in (symbols or []) if str(s).strip()]
    for attempt in (_tavily_search(query, top_k), _exa_search(query, top_k)):
        if attempt:
            for d in attempt:
                if syms:
                    d["symbols"] = list(syms)
            return attempt
    docs = _local_search(query, top_k)
    for d in docs:
        if syms:
            d["symbols"] = list(syms)
    return docs


def _local_rerank(query: str, docs: list[dict], top_k: int) -> list[dict]:
    """Dependency-free mini-ranker: trigram overlap between query and
    title+snippet, stable (ties keep input order)."""
    from .rag import _ngrams, jaccard

    qg = _ngrams(query)
    scored = []
    for pos, d in enumerate(docs):
        text = "{} {}".format(d.get("title") or "", d.get("snippet") or "")
        scored.append((jaccard(qg, _ngrams(text)), -pos, d))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [d for _, _, d in scored[:top_k]]


def _cohere_rerank(query: str, docs: list[dict], top_k: int) -> list[dict] | None:
    """Cohere Rerank; None when unkeyed or on any failure."""
    key = (os.environ.get("COHERE_API_KEY") or "").strip()
    if not key:
        return None
    try:
        from ..data.http_client import post as _post

        texts = ["{} {}".format(d.get("title") or "", d.get("snippet") or "")[:500] for d in docs]
        r = _post(
            _COHERE_URL,
            headers={"Authorization": "Bearer {}".format(key)},
            json={"model": "rerank-english-v3.0", "query": query,
                  "documents": texts, "top_n": top_k},
            timeout=_TIMEOUT,
        )
        r.raise_for_status()
        order = sorted(
            (it for it in (r.json().get("results") or []) if isinstance(it, dict)),
            key=lambda it: float(it.get("relevance_score") or 0.0),
            reverse=True,
        )
        out = []
        for it in order[:top_k]:
            try:
                out.append(docs[int(it.get("index"))])
            except (TypeError, ValueError, IndexError):
                continue
        return out or None
    except Exception as exc:  # noqa: BLE001 — leased path, fall through
        log.info("vault: cohere rerank failed (%s); using local-mini", exc)
        return None


def rerank(query: str, docs: list[dict], top_k: int = 8) -> list[dict]:
    """Second-pass rank (top-20 → top-8). Never raises.

    When ``AXIOM_RERANK_ENABLED`` is unset/0 → identity (``docs[:top_k]``,
    order preserved). When enabled → Cohere when keyed, else the local-mini
    trigram ranker; any failure degrades to identity.
    """
    docs = list(docs or [])
    try:
        top_k = max(1, min(20, int(top_k)))
    except (TypeError, ValueError):
        top_k = 8
    if not docs:
        return []
    try:
        from ..core.config import load_settings

        enabled = load_settings().rerank_enabled
    except Exception:  # noqa: BLE001
        enabled = False
    if not enabled:
        return docs[:top_k]
    try:
        ranked = _cohere_rerank(query or "", docs, top_k)
        if ranked:
            return ranked
        return _local_rerank(query or "", docs, top_k)
    except Exception as exc:  # noqa: BLE001 — rerank must never break search
        log.info("vault: rerank failed (%s); identity", exc)
        return docs[:top_k]
