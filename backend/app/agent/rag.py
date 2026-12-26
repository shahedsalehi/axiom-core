"""Semantic retrieval over the agent's memory (FEATURE_IDEAS #5, lightweight).

A dependency-free RAG layer over three persistent stores:
  - the knowledge base (learnings.json),
  - the trade journal (journal/trades.json),
  - past research sessions (agent/sessions/*.json, reports + critiques).

Two ranking tiers (P1-3 hybrid, "lease don't build"):

  - ``trigram`` — character n-gram Jaccard similarity. Surprisingly effective
    for short financial texts and cheap (no embeddings model, no network).
    Always available; the graceful fallback.
  - ``hybrid`` — ``0.60*embedding + 0.30*trigram + 0.10*recency`` (each tier
    already 0..1-normalized), then the P0-2 Teach/symbol/strategy boosts and
    recency decay applied on top via the shared :func:`_apply_boosts` helper.

``mode="auto"`` (the default) picks hybrid when an embedding backend is
reachable, else trigram — never an error. The runner injects the top semantic
matches into the system prompt as hypotheses, so a session can recall "what
setups actually worked" even when the exact symbol/strategy tags don't match.
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import time
from collections import OrderedDict
from typing import Any

log = logging.getLogger("axiom.rag")

_STOP = re.compile(r"[^a-z0-9%.\-]+")

#: Hybrid blend weights (P1-3 §11.4.1): each tier is 0..1-normalized.
HYBRID_W_EMB = 0.60
HYBRID_W_TRIG = 0.30
HYBRID_W_REC = 0.10

#: Valid ``mode`` values for :func:`semantic_search`.
RAG_MODES = ("auto", "trigram", "hybrid")

#: Minimum embedding score that rescues a zero-trigram doc into the hybrid
#: candidate set (paraphrase path, e.g. "crude supply disruption" for
#: query "oil shock energy markets").
HYBRID_RESCUE_THRESHOLD = 0.30

#: Embedding backends. ``local-mini`` is a dependency-free hashed token
#: vector with synonym expansion (always available); ``st`` is
#: sentence-transformers/all-MiniLM-L6-v2 when importable; ``openai`` is
#: text-embedding-3-small when AXIOM_RAG_EMBEDDING=openai + key set;
#: ``none`` when AXIOM_RAG_EMBEDDING=off.
_EMB_DIM = 256

#: Paraphrase bridge for the dependency-free local-mini backend: canonical
#: token -> related tokens (symmetric at lookup time). Covers the eval
#: families in backend/benchmarks/rag_eval.yaml (oil shock, Fed pivot,
#: sector rotation) plus general market vocabulary.
_SYNONYM_GROUPS = (
    ("oil", "crude", "petroleum"),
    ("shock", "disruption", "spike", "surge", "turmoil", "jolt"),
    ("supply", "inventory", "inventories", "output", "production"),
    ("fed", "federal", "fomc", "powell", "reserve"),
    ("pivot", "cut", "cuts", "easing", "reversal", "shift", "rotate"),
    ("rate", "rates", "hike", "hikes"),
    ("sector", "sectors", "industry", "rotation", "cyclical", "cyclicals"),
    ("recession", "downturn", "slowdown", "contraction"),
    ("inflation", "cpi", "prices", "disinflation"),
    ("energy", "power", "utilities", "xle"),
    ("market", "markets", "equities", "stocks"),
    ("rally", "surge", "breakout", "bull"),
    ("selloff", "sell-off", "drawdown", "bear", "correction"),
    ("volatility", "vix", "swings"),
    ("earnings", "results", "guidance"),
    ("jobs", "payrolls", "employment", "unemployment"),
    ("bank", "banks", "financials", "lending"),
    ("tech", "technology", "semis", "semiconductors", "ai"),
    ("bond", "bonds", "treasury", "yield", "yields"),
    ("gold", "metal", "metals", "safe-haven"),
    ("airline", "airlines", "travel", "carriers"),
)

_EXPAND: dict[str, frozenset[str]] = {}
for _group in _SYNONYM_GROUPS:
    _expanded = frozenset(_group)
    for _tok in _group:
        _EXPAND[_tok] = _expanded
del _group, _expanded, _tok

#: Bounded in-memory doc-embedding cache: (backend, text) -> unit vector.
_DOC_EMB_CACHE: OrderedDict[tuple[str, str], tuple[float, ...]] = OrderedDict()
_DOC_EMB_CACHE_MAX = 500

#: Lazily-loaded sentence-transformers model (None = not tried yet).
_st_model: Any = None
_st_failed: bool = False

#: Teach-boost tags (P0-2): a ``kind=="teach"`` learning earns the +0.30
#: boost when it overlaps the query symbols OR carries one of these tags.
_TEACH_BOOST_TAGS = ("context", "benchmark")

#: Greedy char budget for injected memory (P0-2 §5.3).
DEFAULT_TOTAL_CHARS = 800

#: Minimum score applied AFTER boosts (P0-2 §5.4.1) — a low-jaccard Teach
#: entry with symbol overlap can still surface.
DEFAULT_MIN_SCORE = 0.04


def _ngrams(text: str, n: int = 3) -> set[str]:
    t = _STOP.sub(" ", (text or "").lower())
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= n:
        return {t} if t else set()
    return {t[i : i + n] for i in range(len(t) - n + 1)}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _tag_hit(symbol: str, item: dict) -> bool:
    sym = symbol.upper()
    return sym in item.get("text", "").upper() or sym in {s.upper() for s in item.get("symbols", [])}


def _apply_boosts(
    base_score: float,
    symbols_hit: int,
    strategies_hit: int,
    kind: str,
    tags: list[str] | None,
    ts: float | None,
    query_symbols: list[str] | None,
) -> tuple[float, list[str]]:
    """Teach-aware score (P0-2 §5.4.1, shared by trigram + hybrid tiers).

    - +0.30 ``teach`` when ``kind=="teach"`` and (symbol overlap or tag in
      {context, benchmark}); +0.10 ``verifier`` for verifier-backed learnings.
    - +0.12 symbol overlap, +0.08 strategy overlap.
    - −0.02 per day of age, capped at 90d; ``aged`` trace when older than 60d.
    - Gated by ``AXIOM_RAG_TEACH_BOOST`` (default 1): when 0, legacy scoring
      (base + symbol/strategy bonuses, no teach/verifier/decay) applies.

    Returns ``(score, why)`` where ``why`` is a trace like
    ``["teach", "symbols"]`` for ``GET /api/agent/rag?explain=1``.
    """
    from ..core.config import load_settings

    tag_list = [str(t or "").strip().lower() for t in (tags or []) if str(t or "").strip()]
    norm_kind = str(kind or "legacy").strip().lower() or "legacy"
    boost_on = load_settings().rag_teach_boost
    why: list[str] = []
    s = float(base_score or 0.0)
    if boost_on:
        if norm_kind == "teach" and (symbols_hit or any(t in tag_list for t in _TEACH_BOOST_TAGS)):
            s += 0.30
            why.append("teach")
        elif norm_kind == "verifier":
            s += 0.10
            why.append("verifier")
        if symbols_hit:
            s += 0.12
            why.append("symbols")
        if strategies_hit:
            s += 0.08
            why.append("strategies")
    else:
        # legacy scoring: stacked symbol/strategy bonuses, no boosts/decay.
        if symbols_hit:
            s += min(int(symbols_hit), 3) * 0.12
            why.append("symbols")
        if strategies_hit:
            s += min(int(strategies_hit), 2) * 0.08
            why.append("strategies")
    if boost_on and ts is not None:
        try:
            age = (time.time() - float(ts)) / 86400.0
        except (TypeError, ValueError):
            age = 0.0
        age = max(0.0, age)
        s -= min(age, 90.0) * 0.02
        if age > 60.0:
            why.append("aged")
    return s, why


#: Backward-compatible alias (P0-2 name for the shared boosts helper).
_score = _apply_boosts


def _tokens(text: str) -> list[str]:
    """Lowercase alphanumeric tokens (len>=2) for the local-mini backend."""
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if len(t) >= 2]


def _local_hash_embed(text: str) -> tuple[float, ...]:
    """Dependency-free unit vector: hashed token presence + synonym expansion.

    Exact tokens weigh 1.0, synonym-group mates 0.5, hashed into ``_EMB_DIM``
    buckets and L2-normalized so cosine == dot product. Repetition saturates
    (binary presence), so keyword stuffing cannot inflate the norm.
    """
    vec = [0.0] * _EMB_DIM
    for tok in set(_tokens(text)):
        vec[int(hashlib.md5(tok.encode()).hexdigest(), 16) % _EMB_DIM] += 1.0
        for syn in _EXPAND.get(tok, ()):
            if syn != tok:
                vec[int(hashlib.md5(syn.encode()).hexdigest(), 16) % _EMB_DIM] += 0.5
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 0:
        return tuple(vec)
    return tuple(v / norm for v in vec)


def _repetition_factor(text: str) -> float:
    """Anti-keyword-stuffing saturation (BM25-style) for local-mini scores.

    Repetition already saturates in the binary-presence vector; this further
    discounts docs whose tokens are mostly repeats (``oil shock oil shock
    ...``) so a coherent paraphrase outranks a keyword-stuffed doc.
    Returns 1.0 for all-unique texts, down to 0.70 for pure repetition.
    """
    toks = _tokens(text)
    if len(toks) < 4:
        return 1.0
    ratio = (len(toks) - len(set(toks))) / len(toks)
    return 1.0 - 0.30 * min(1.0, ratio * 2.0)


def _cosine(a: tuple[float, ...] | list[float], b: tuple[float, ...] | list[float]) -> float:
    """Cosine similarity clipped to 0..1 (non-negative embedding spaces)."""
    try:
        dot = sum(x * y for x, y in zip(a, b))
    except TypeError:
        return 0.0
    if not math.isfinite(dot):
        return 0.0
    return max(0.0, min(1.0, dot))


def _cached_doc_embed(backend: str, text: str) -> tuple[float, ...]:
    """LRU-500 doc embedding cache keyed by ``(backend, text)``."""
    key = (backend, text)
    hit = _DOC_EMB_CACHE.get(key)
    if hit is not None:
        _DOC_EMB_CACHE.move_to_end(key)
        return hit
    vec = _local_hash_embed(text)
    _DOC_EMB_CACHE[key] = vec
    while len(_DOC_EMB_CACHE) > _DOC_EMB_CACHE_MAX:
        _DOC_EMB_CACHE.popitem(last=False)
    return vec


def _embedding_backend() -> str:
    """Best-available embedding backend: ``st`` | ``openai`` | ``local-mini`` | ``none``.

    ``none`` only when ``AXIOM_RAG_EMBEDDING=off``. ``openai`` requires
    ``AXIOM_RAG_EMBEDDING=openai`` plus a key; ``st`` requires an importable
    ``sentence_transformers``. Otherwise the dependency-free ``local-mini``
    hash backend applies — hybrid math always runs when explicitly asked.
    Never raises, never touches the network (probe only).
    """
    try:
        from ..core.config import load_settings

        emb = load_settings().rag_embedding
    except Exception:  # noqa: BLE001 — config must never break retrieval
        emb = "local"
    if emb == "off":
        return "none"
    try:
        import sentence_transformers  # noqa: F401

        return "st"
    except Exception:  # noqa: BLE001 — optional dep absent
        pass
    if emb == "openai":
        import os as _os

        if (_os.environ.get("OPENAI_API_KEY") or "").strip():
            return "openai"
    return "local-mini"


def _embedding_available() -> bool:
    """True when a *leased/real* embedding model is reachable (P1-3 §11.4.1).

    Probes the ``sentence_transformers`` import, else the OpenAI embedding
    endpoint *presence* (``AXIOM_RAG_EMBEDDING=openai`` + ``OPENAI_API_KEY``
    set — no network call at probe time). The dependency-free ``local-mini``
    backend does NOT count: ``mode="auto"`` stays pure trigram without new
    deps/keys so every existing test passes unchanged. Never raises.
    """
    try:
        from ..core.config import load_settings

        emb = load_settings().rag_embedding
    except Exception:  # noqa: BLE001
        emb = "local"
    if emb == "off":
        return False
    try:
        import sentence_transformers  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        pass
    if emb == "openai":
        import os as _os

        return bool((_os.environ.get("OPENAI_API_KEY") or "").strip())
    return False


def _st_embed(texts: list[str]) -> list[tuple[float, ...]] | None:
    """Encode via sentence-transformers (lazy 1st load); None on any failure."""
    global _st_model, _st_failed
    if _st_failed:
        return None
    try:
        if _st_model is None:
            from sentence_transformers import SentenceTransformer

            _st_model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
        vecs = _st_model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
        out: list[tuple[float, ...]] = []
        for v in vecs:
            try:
                out.append(tuple(float(x) for x in v))
            except TypeError:
                out.append(tuple())
        return out
    except Exception as exc:  # noqa: BLE001 — optional dep path, degrade quietly
        _st_failed = True
        log.info("rag: sentence-transformers unavailable (%s); using local-mini", exc)
        return None


def _openai_embed(texts: list[str]) -> list[tuple[float, ...]] | None:
    """Encode via OpenAI text-embedding-3-small; None on any failure."""
    import os as _os

    key = (_os.environ.get("OPENAI_API_KEY") or "").strip()
    if not key:
        return None
    try:
        from ..data.http_client import post as _post

        clipped = [(t or "")[:1000] for t in texts]
        r = _post(
            "https://api.openai.com/v1/embeddings",
            headers={"Authorization": "Bearer {}".format(key)},
            json={"model": "text-embedding-3-small", "input": clipped},
            timeout=15,
        )
        r.raise_for_status()
        data = sorted(r.json().get("data", []), key=lambda d: d.get("index", 0))
        out: list[tuple[float, ...]] = []
        for d in data:
            v = [float(x) for x in (d.get("embedding") or [])]
            n = math.sqrt(sum(x * x for x in v))
            out.append(tuple(x / n for x in v) if n > 0 else tuple(v))
        return out if len(out) == len(texts) else None
    except Exception as exc:  # noqa: BLE001 — leased path, degrade quietly
        log.info("rag: openai embeddings failed (%s); using local-mini", exc)
        return None


def _embedding_scores(query: str, docs: list[dict], backend: str | None = None) -> list[float]:
    """Cosine(query, doc) per doc, 0..1, best-available backend.

    ``st`` → real model (falls back to local-mini on load failure);
    ``openai`` → leased endpoint (falls back to local-mini); ``local-mini``
    → dependency-free hash vectors (LRU-500 doc cache); ``none`` → zeros.
    Never raises.
    """
    texts = [(d.get("text") or "") for d in docs]
    be = backend or _embedding_backend()
    try:
        if be == "st":
            vecs = _st_embed([query] + texts)
            if vecs and len(vecs) == len(texts) + 1:
                qv = vecs[0]
                return [_cosine(qv, v) for v in vecs[1:]]
            be = "local-mini"
        if be == "openai":
            vecs = _openai_embed([query] + texts)
            if vecs and len(vecs) == len(texts) + 1:
                qv = vecs[0]
                return [_cosine(qv, v) for v in vecs[1:]]
            be = "local-mini"
        if be == "none":
            return [0.0] * len(texts)
        qv = _local_hash_embed(query or "")
        return [
            _cosine(qv, _cached_doc_embed("local-mini", t)) * _repetition_factor(t)
            for t in texts
        ]
    except Exception as exc:  # noqa: BLE001 — retrieval must never 500
        log.info("rag: embedding scores failed (%s); zeros", exc)
        return [0.0] * len(texts)


def _recency(ts: float | None, now: float | None = None) -> float:
    """Recency tier 0..1 for the hybrid blend: 1.0 fresh → 0.0 at 90d+.

    Docs without a timestamp score neutral 0.5 so undated memories are
    neither promoted nor buried by the recency tier.
    """
    if ts is None:
        return 0.5
    try:
        age_days = max(0.0, ((now if now is not None else time.time()) - float(ts)) / 86400.0)
    except (TypeError, ValueError):
        return 0.5
    return max(0.0, 1.0 - min(age_days, 90.0) / 90.0)


def _resolve_mode(mode: str | None) -> str:
    """Resolve ``auto`` via ``AXIOM_RAG_MODE`` (``auto|trigram|hybrid``).

    Explicit ``trigram``/``hybrid`` always win. ``auto`` honors a valid
    ``AXIOM_RAG_MODE`` override, else hybrid-iff-:func:`_embedding_available`,
    else trigram. Never raises; unknown values degrade to trigram logic.
    """
    m = (mode or "auto").strip().lower() or "auto"
    if m in ("trigram", "hybrid"):
        return m
    try:
        from ..core.config import load_settings

        cfg_mode = load_settings().rag_mode
    except Exception:  # noqa: BLE001
        cfg_mode = "auto"
    if cfg_mode in ("trigram", "hybrid"):
        return cfg_mode
    try:
        return "hybrid" if _embedding_available() else "trigram"
    except Exception:  # noqa: BLE001
        return "trigram"


def build_corpus(
    knowledge: list[dict] | None = None,
    journal: list[dict] | None = None,
    sessions: list[dict] | None = None,
    session_report_limit: int = 900,
    max_sessions: int = 40,
) -> list[dict]:
    """Assemble searchable text items from the three memory stores.

    Knowledge rows carry ``kind``/``tags``/``ts``/``owner`` through (P0-1
    schema; missing keys default to the legacy lane) so Teach-aware scoring
    can boost them; journal/session rows default to the legacy lane with
    their own timestamps when available."""
    items: list[dict] = []
    for k in knowledge or []:
        items.append(
            {
                "text": (k.get("text") or "")[:600],
                "source": "knowledge",
                "symbols": k.get("symbols", []),
                "strategies": k.get("strategies", []),
                "kind": k.get("kind", "legacy"),
                "tags": k.get("tags", []),
                "ts": k.get("ts"),
                # ``owner`` is provenance (teach/remember/legacy); the memory
                # partition bucket is ``owner_user`` and lives in ``scope``.
                "owner": k.get("owner", "legacy"),
                "scope": k.get("owner_user") or k.get("scope") or "legacy",
            }
        )
    for t in journal or []:
        sym = str(t.get("symbol") or "")
        side = str(t.get("side") or "")
        text = "{} {} pnl {} r_multiple {} setup {} notes {}".format(
            side, sym, t.get("pnl"), t.get("r_multiple"), t.get("setup"), t.get("notes")
        )
        items.append(
            {
                "text": text.strip(),
                "source": "journal",
                "symbols": [sym] if sym else [],
                "strategies": [],
                "kind": "legacy",
                "tags": [],
                "ts": t.get("ts"),
                "owner": t.get("owner", "legacy"),
                "scope": t.get("owner_user") or "legacy",
            }
        )
    for s in (sessions or [])[:max_sessions]:
        brief = s.get("brief", {}) if isinstance(s, dict) else {}
        report = (s.get("report") or "")[:session_report_limit]
        if not report.strip():
            continue
        title = brief.get("title") or "research session"
        items.append(
            {
                "text": "Past research ({}): {}".format(title, report),
                "source": "session",
                "symbols": brief.get("symbols", []),
                "strategies": brief.get("strategies", []),
                "kind": "legacy",
                "tags": [],
                "ts": s.get("updated_at") or s.get("created_at"),
                "owner": s.get("owner", "legacy"),
                "scope": s.get("owner_user") or "legacy",
            }
        )
    return items


def semantic_search(
    query: str,
    corpus: list[dict],
    top_k: int = 8,
    symbols: list[str] | None = None,
    strategies: list[str] | None = None,
    min_score: float = DEFAULT_MIN_SCORE,
    total_chars: int = DEFAULT_TOTAL_CHARS,
    owner: str | None = None,
    mode: str = "auto",
) -> list[dict]:
    """Rank corpus items for the query, with Teach-aware boosts (P0-2 §5.4.1),
    recency decay, and a greedy char budget.

    ``mode`` (P1-3): ``auto`` (default) resolves via ``AXIOM_RAG_MODE`` and
    :func:`_embedding_available` to ``hybrid`` iff a real embedding model is
    reachable, else ``trigram``. ``hybrid`` blends
    ``0.60*embedding + 0.30*trigram + 0.10*recency`` and applies the shared
    P0-2 boosts on top; zero-trigram docs are rescued when their embedding
    score clears ``HYBRID_RESCUE_THRESHOLD`` (the paraphrase path). An
    explicit ``hybrid`` with no backend (``AXIOM_RAG_EMBEDDING=off``) degrades
    to trigram with an info log — never an error. Hybrid rows carry
    ``"hybrid"`` in ``why`` (``"fallback"`` when degraded); trigram rows keep
    the exact P0-2 ``why`` trace.

    ``min_score`` applies AFTER boosts so a low-jaccard Teach entry with
    symbol overlap can surface. ``total_chars`` caps the injected block by
    greedily taking top rows until the budget is hit. ``owner`` scopes to the
    memory partition (a corpus item's ``scope``, which ``build_corpus`` maps from
    ``owner_user``) ∪ global ∪ legacy; ``None``/``legacy`` disables filtering.
    Rows carry ``score`` + ``why``.
    """
    if not corpus or not (query or "").strip():
        return []
    qg = _ngrams(query)
    symbols = [s for s in (symbols or []) if s]
    strategies = [s for s in (strategies or []) if s]
    rows = list(corpus)
    if owner is not None and str(owner).strip().lower() not in ("", "legacy", "global", "*"):
        ow = str(owner).strip().lower()
        # Filter on the PARTITION bucket (``scope``), not the provenance field
        # ``owner``. Corpora built by older callers only have ``owner``.
        rows = [
            it
            for it in rows
            if str(it.get("scope") or it.get("owner") or "legacy").strip().lower()
            in (ow, "global", "legacy")
        ]
    resolved = _resolve_mode(mode)
    hybrid = resolved == "hybrid"
    fallback = False
    backend = "none"
    emb_scores: list[float] = [0.0] * len(rows)
    if hybrid:
        backend = _embedding_backend()
        if backend == "none":
            log.info("rag: hybrid requested but AXIOM_RAG_EMBEDDING=off; trigram fallback")
            hybrid = False
            fallback = True
        else:
            if backend == "local-mini":
                log.info("rag: hybrid via local-mini hash embeddings (no model installed)")
            emb_scores = _embedding_scores(query, rows, backend=backend)
    scored = []
    for idx, it in enumerate(rows):
        trig = jaccard(qg, _ngrams(it.get("text", "")))
        if hybrid:
            base = HYBRID_W_EMB * emb_scores[idx] + HYBRID_W_TRIG * trig + HYBRID_W_REC * _recency(it.get("ts"))
            if trig <= 0 and emb_scores[idx] < HYBRID_RESCUE_THRESHOLD:
                continue
        else:
            base = trig
            if base <= 0:
                continue
        symbols_hit = sum(1 for s in symbols if _tag_hit(s, it)) if symbols else 0
        strategies_hit = sum(1 for st in strategies if st in it.get("text", "")) if strategies else 0
        score, why = _apply_boosts(
            base,
            symbols_hit,
            strategies_hit,
            it.get("kind", "legacy"),
            it.get("tags") or [],
            it.get("ts"),
            symbols,
        )
        if hybrid:
            why = why + ["hybrid"]
        elif fallback:
            why = why + ["fallback"]
        if score < min_score:
            continue
        scored.append(
            {
                "score": round(score, 4),
                "text": it.get("text", "")[:400],
                "source": it.get("source", "?"),
                "symbols": it.get("symbols", []),
                "strategies": it.get("strategies", []),
                "kind": str(it.get("kind") or "legacy"),
                "tags": [str(t) for t in (it.get("tags") or [])],
                "owner": str(it.get("owner") or "legacy"),
                "why": why,
            }
        )
    scored.sort(key=lambda x: x["score"], reverse=True)
    ranked = [s for s in scored][:top_k]
    # greedy char budget: take top rows in rank order until total_chars hit
    out: list[dict] = []
    used = 0
    for row in ranked:
        n = len(row.get("text") or "")
        if out and used + n > total_chars:
            break
        out.append(row)
        used += n
    return out


def rag_search(
    query: str,
    symbols: list[str] | None = None,
    strategies: list[str] | None = None,
    top_k: int = 8,
    include_sessions: bool = True,
    include_journal: bool = True,
    include_knowledge: bool = True,
    total_chars: int = DEFAULT_TOTAL_CHARS,
    owner: str | None = None,
    mode: str = "auto",
) -> list[dict]:
    """End-to-end retrieval over the three live stores (used by the API + agent
    tool + the runner's hypothesis injection). ``mode`` selects the ranking
    tier (P1-3): ``auto`` (default) → hybrid iff an embedding model is
    reachable, else trigram."""
    from .journal import trade_journal
    from .knowledge import knowledge_store
    from .store import session_store

    # ``owner`` scopes the KNOWLEDGE retrieval to the caller's memory partition
    # (P1-4) before the corpus is built, so another user's learnings are never
    # retrieved at all -- a hard filter, not a demotion. It is still passed down
    # because semantic_search has its own (provenance-based) owner handling.
    knowledge = knowledge_store().list(scope=owner) if include_knowledge else []
    journal = trade_journal().list() if include_journal else []
    sessions = session_store().list() if include_sessions else []
    corpus = build_corpus(knowledge=knowledge, journal=journal, sessions=sessions)
    return semantic_search(
        query, corpus, top_k=top_k, symbols=symbols, strategies=strategies,
        total_chars=total_chars, owner=owner, mode=mode,
    )
