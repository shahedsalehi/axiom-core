"""Teach-aware prioritized RAG (P0-2 §5.6) + Hybrid RAG (P1-3 §11.6).

P0-2 covers the ``_score`` boosts (teach/verifier/symbol/strategy/decay), the
800-char greedy budget, post-boost ``min_score`` filtering, and backward
compatibility with legacy corpus rows that carry no ``kind``/``tags``/``ts``.

P1-3 covers the hybrid tier (0.60*embedding + 0.30*trigram + 0.10*recency
with P0-2 boosts on top), the trigram fallback when no model is reachable,
the leased vault proxy (Tavily → Exa → local), and the hybrid char budget.
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app.agent.rag import build_corpus, jaccard, semantic_search, _ngrams

DAY = 86400.0


@pytest.fixture(autouse=True)
def _teach_boost_on(monkeypatch):
    """Pin the P0-2 boost flag on regardless of the developer's shell env."""
    monkeypatch.setenv("AXIOM_RAG_TEACH_BOOST", "1")


@pytest.fixture
def client(tmp_path, monkeypatch):
    """TestClient with journal + sessions redirected into tmp (knowledge is
    already isolated by conftest's _isolate_agent_stores)."""
    import app.agent.journal as journal_mod
    import app.agent.store as store_mod
    from app.agent.journal import TradeJournal
    from app.agent.store import SessionStore

    monkeypatch.setattr(journal_mod, "trade_journal",
                        lambda: TradeJournal(path=tmp_path / "journal.json"))
    monkeypatch.setattr(store_mod, "session_store",
                        lambda: SessionStore(root=tmp_path / "sessions"))
    from app.main import app

    return TestClient(app)


def _row(text, kind="legacy", symbols=None, tags=None, ts=None, source="knowledge", owner="legacy"):
    row = {"text": text, "source": source, "symbols": symbols or [], "strategies": []}
    if kind is not None:
        row["kind"] = kind
    if tags is not None:
        row["tags"] = tags
    if ts is not None:
        row["ts"] = ts
    row["owner"] = owner
    return row


def test_teach_boosts_over_legacy_same_jaccard(tmp_path):
    """Same text (identical jaccard) + same symbol overlap: teach outranks legacy."""
    from app.agent.knowledge import KnowledgeStore

    store = KnowledgeStore(tmp_path / "learnings.json")
    text = "NVDA momentum breakout setup with volume expansion confirmation"
    store.add(text, symbols=["NVDA"], strategies=["momentum"], kind="teach",
              tags=["context"], origin="teach", source_session="R-1")
    store.add(text, symbols=["NVDA"], strategies=["momentum"], kind="legacy",
              source_session="R-2")
    hits = store.ranked(text, symbols=["NVDA"], strategies=["momentum"])
    assert len(hits) == 2
    assert hits[0]["kind"] == "teach"
    assert "teach" in hits[0]["why"]
    assert hits[1]["kind"] == "legacy"
    assert "teach" not in hits[1]["why"]
    assert hits[0]["score"] - hits[1]["score"] == pytest.approx(0.30)


def test_symbol_hit_plus_teach_stacks():
    """Teach boost and the symbol bonus compose: teach+symbol > teach-by-tag."""
    # shared text carries no ticker string, so the symbol hit comes only
    # from the symbols list (identical jaccard for both rows).
    text = "momentum breakout setup with volume expansion confirmation"
    corpus = [
        _row(text, kind="teach", symbols=["NVDA"], tags=[]),
        _row(text, kind="teach", symbols=["SPY"], tags=["context"]),
    ]
    hits = semantic_search(text, corpus, symbols=["NVDA"])
    assert len(hits) == 2
    assert hits[0]["symbols"] == ["NVDA"]
    assert hits[0]["why"] == ["teach", "symbols"]
    assert hits[1]["why"] == ["teach"]
    assert hits[0]["score"] - hits[1]["score"] == pytest.approx(0.12)


def test_recency_decay_sorts_older_lower():
    """Identical rows 20 days apart differ by 20 * 0.02; 65d teach flags aged."""
    now = time.time()
    text = "NVDA momentum breakout setup with volume expansion confirmation"
    corpus = [
        _row(text, kind="legacy", symbols=["NVDA"], tags=["context"], ts=now - 5 * DAY),
        _row(text, kind="legacy", symbols=["NVDA"], tags=["data"], ts=now - 25 * DAY),
        _row(text, kind="teach", symbols=["NVDA"], tags=["benchmark"], ts=now - 65 * DAY),
    ]
    hits = semantic_search(text, corpus, symbols=["NVDA"], strategies=["momentum"])
    by_tag = {tuple(h["tags"]): h for h in hits}
    fresh, older, aged = by_tag[("context",)], by_tag[("data",)], by_tag[("benchmark",)]
    assert hits.index(fresh) < hits.index(older)
    assert fresh["score"] - older["score"] == pytest.approx(0.40)
    assert "aged" in aged["why"]
    assert "teach" in aged["why"]


def test_total_chars_budget_respected():
    """Five ~300-char matches collapse to a <=800-char greedy prefix, rank kept."""
    head = "NVDA momentum breakout analysis with volume confirmation signals"
    filler = " ".join("zxq{} wvb{} kjp{}".format(i, i, i) for i in range(60))
    corpus = [_row((head + " " + filler + " row{}".format(i))[:300],
                   kind="legacy", symbols=["NVDA"]) for i in range(5)]
    assert all(len(r["text"]) == 300 for r in corpus)
    query = head + " NVDA"
    full = semantic_search(query, corpus, symbols=["NVDA"], total_chars=10**9)
    assert len(full) == 5  # all five match absent the budget
    hits = semantic_search(query, corpus, symbols=["NVDA"])  # default 800
    assert len(hits) < 5
    assert sum(len(h["text"]) for h in hits) <= 800
    assert [h["score"] for h in hits] == sorted([h["score"] for h in hits], reverse=True)
    assert hits[0]["text"] == full[0]["text"]


def test_min_score_allows_boosted_teach_through():
    """A sub-threshold teach entry with symbol overlap surfaces; legacy peer drops."""
    query = "NVDA breakout momentum analysis"
    filler = " ".join("zxq{} wvb{} kjp{}".format(i, i, i) for i in range(40))
    teach_text = "NVDA " + filler
    legacy_text = "analysis " + filler
    # sanity: both are genuinely below the 0.04 floor on jaccard alone
    assert jaccard(_ngrams(query), _ngrams(teach_text)) < 0.04
    assert jaccard(_ngrams(query), _ngrams(legacy_text)) < 0.04
    corpus = [
        _row(teach_text, kind="teach", symbols=["NVDA"], tags=["context"], ts=time.time()),
        _row(legacy_text, kind="legacy", symbols=[], tags=[], ts=time.time()),
    ]
    hits = semantic_search(query, corpus, symbols=["NVDA"])
    kinds = [h["kind"] for h in hits]
    assert "teach" in kinds
    assert "legacy" not in kinds
    teach_hit = next(h for h in hits if h["kind"] == "teach")
    assert teach_hit["score"] >= 0.04
    assert "teach" in teach_hit["why"] and "symbols" in teach_hit["why"]


def test_backward_compat_legacy_entries_no_kind():
    """Rows without kind/tags/ts/owner score exactly like the legacy formula."""
    text = "SMA cross works on GLD; stop at 2x ATR."
    corpus = [{"text": text, "source": "knowledge", "symbols": ["GLD"], "strategies": []}]
    query = "GLD SMA cross setup"
    hits = semantic_search(query, corpus, symbols=["GLD"])
    assert len(hits) == 1
    expected = jaccard(_ngrams(query), _ngrams(text)) + 0.12
    assert hits[0]["score"] == pytest.approx(round(expected, 4))
    assert hits[0]["why"] == ["symbols"]
    assert hits[0]["kind"] == "legacy"
    assert hits[0]["tags"] == []
    assert hits[0]["owner"] == "legacy"


def test_build_corpus_passes_kind_tags_ts_owner():
    """P0-1 schema fields survive build_corpus into the ranked rows."""
    now = time.time()
    corpus = build_corpus(knowledge=[{
        "text": "NVDA fast windows below 15 overfit",
        "symbols": ["NVDA"], "strategies": ["sma_cross"],
        "kind": "teach", "tags": ["context"], "ts": now, "owner": "legacy",
    }])
    assert corpus[0]["kind"] == "teach"
    assert corpus[0]["tags"] == ["context"]
    assert corpus[0]["ts"] == now
    assert corpus[0]["owner"] == "legacy"
    hits = semantic_search("NVDA overfit windows", corpus, symbols=["NVDA"])
    assert hits and hits[0]["kind"] == "teach" and "teach" in hits[0]["why"]


def test_rag_endpoint_default_shape_unchanged_and_explain(client):
    """GET /api/agent/rag keeps {query, results}; ?explain=1 gives scored hits."""
    from app.agent.knowledge import knowledge_store

    knowledge_store().add(
        "NVDA fast windows below 15 overfit; 20-30 is stable.",
        symbols=["NVDA"], strategies=["sma_cross"],
        kind="teach", tags=["context"], origin="teach", source_session="R-teach",
    )
    default = client.get("/api/agent/rag", params={"q": "NVDA overfit windows", "symbols": "NVDA"})
    assert default.status_code == 200
    body = default.json()
    assert set(body) == {"query", "results"}
    assert body["query"] == "NVDA overfit windows"
    assert body["results"] and body["results"][0]["kind"] == "teach"

    explained = client.get("/api/agent/rag",
                           params={"q": "NVDA overfit windows", "symbols": "NVDA", "explain": 1})
    assert explained.status_code == 200
    assert set(explained.json()) == {"hits"}
    hits = explained.json()["hits"]
    assert hits
    assert set(hits[0]) == {"text", "source", "score", "why"}
    assert hits[0]["why"] and "teach" in hits[0]["why"]
    import json

    json.dumps(explained.json())  # JSON-safe


# ---------------------------------------------------------------------------
# P1-3 Hybrid RAG (§11.6)
# ---------------------------------------------------------------------------

PARA_QUERY = "oil shock energy markets airlines impact"
PARA_TEXT = "crude supply disruption rattles energy markets and airlines with higher fuel costs"
STUFFED_TEXT = "oil shock oil shock oil shock markets today"


def _hybrid_corpus():
    return [
        _row(PARA_TEXT, kind="legacy", symbols=[], tags=[]),
        _row(STUFFED_TEXT, kind="legacy", symbols=[], tags=[]),
    ]


def test_hybrid_ranks_semantic_match_above_trigram_only():
    """Paraphrase ("crude supply disruption ...") beats the keyword-stuffed
    doc under hybrid, while pure trigram ranks the stuffed doc first —
    the §11.7 acceptance flip, dependency-free via local-mini."""
    from app.agent.rag import semantic_search

    corpus = _hybrid_corpus()
    tri = semantic_search(PARA_QUERY, corpus, mode="trigram")
    assert len(tri) == 2
    assert tri[0]["text"] == STUFFED_TEXT  # trigram rewards repetition
    assert "hybrid" not in tri[0]["why"]

    hy = semantic_search(PARA_QUERY, corpus, mode="hybrid")
    assert len(hy) == 2
    assert hy[0]["text"] == PARA_TEXT  # hybrid sees through stuffing
    assert "hybrid" in hy[0]["why"]
    # ... and higher than trigram alone scores the paraphrase.
    tri_para = next(h for h in tri if h["text"] == PARA_TEXT)
    hy_para = next(h for h in hy if h["text"] == PARA_TEXT)
    assert hy_para["score"] > tri_para["score"]


def test_hybrid_fallback_to_trigram_when_no_model(monkeypatch):
    """AXIOM_RAG_EMBEDDING=off + explicit hybrid degrades to trigram scores
    (info-logged, never an error); auto mode matches trigram exactly."""
    from app.agent.rag import _embedding_available, semantic_search

    monkeypatch.setenv("AXIOM_RAG_EMBEDDING", "off")
    assert _embedding_available() is False

    corpus = _hybrid_corpus()
    tri = semantic_search(PARA_QUERY, corpus, mode="trigram")
    degraded = semantic_search(PARA_QUERY, corpus, mode="hybrid")
    auto = semantic_search(PARA_QUERY, corpus, mode="auto")
    assert [h["text"] for h in degraded] == [h["text"] for h in tri]
    assert [h["score"] for h in degraded] == [h["score"] for h in tri]
    assert all("fallback" in h["why"] for h in degraded)
    assert [h["score"] for h in auto] == [h["score"] for h in tri]
    assert all("hybrid" not in h["why"] and "fallback" not in h["why"] for h in auto)


def test_auto_matches_trigram_without_model():
    """Default env (no sentence-transformers, no keys): auto == trigram."""
    from app.agent.rag import _embedding_available, semantic_search

    assert _embedding_available() is False
    corpus = _hybrid_corpus()
    auto = semantic_search(PARA_QUERY, corpus)
    tri = semantic_search(PARA_QUERY, corpus, mode="trigram")
    assert auto == tri


def test_total_chars_budget_respected_hybrid():
    """Same greedy 800-char budget applies on the hybrid path, rank kept."""
    from app.agent.rag import semantic_search

    head = "crude supply disruption analysis with energy market confirmation signals"
    filler = " ".join("zxq{} wvb{} kjp{}".format(i, i, i) for i in range(60))
    corpus = [_row((head + " " + filler + " row{}".format(i))[:300],
                   kind="legacy", symbols=[]) for i in range(5)]
    query = head + " oil shock"
    full = semantic_search(query, corpus, mode="hybrid", total_chars=10**9)
    assert len(full) == 5
    assert all("hybrid" in h["why"] for h in full)
    hits = semantic_search(query, corpus, mode="hybrid")  # default 800
    assert len(hits) < 5
    assert sum(len(h["text"]) for h in hits) <= 800
    assert [h["score"] for h in hits] == sorted([h["score"] for h in hits], reverse=True)
    assert hits[0]["text"] == full[0]["text"]


def test_rag_mode_env_selects_tier(monkeypatch):
    """AXIOM_RAG_MODE=hybrid forces the hybrid tier under mode=auto."""
    from app.agent.rag import semantic_search

    monkeypatch.setenv("AXIOM_RAG_MODE", "hybrid")
    corpus = _hybrid_corpus()
    hits = semantic_search(PARA_QUERY, corpus, mode="auto")
    assert hits and hits[0]["text"] == PARA_TEXT
    assert "hybrid" in hits[0]["why"]


def test_vault_proxy_prefers_tavily_when_keyed(monkeypatch):
    """TAVILY_API_KEY set → Tavily serves; Exa/local never touched."""
    import app.agent.vault_proxy as vault
    import app.data.http_client as http_mod

    monkeypatch.setenv("TAVILY_API_KEY", "tv-test")
    monkeypatch.setenv("EXA_API_KEY", "")

    calls = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"results": [
                {"title": "Oil shock latest", "url": "https://x.test/a",
                 "content": "crude disruption snippet"},
            ]}

    def _fake_post(url, **kwargs):
        calls.append(url)
        assert "tavily" in url
        return _Resp()

    monkeypatch.setattr(http_mod, "post", _fake_post)
    monkeypatch.setattr("app.agent.news.web_search",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("local must not run")))

    docs = vault.vault_search("oil shock", top_k=5, symbols=["SPY"])
    assert len(docs) == 1
    assert docs[0]["provider"] == "tavily"
    assert docs[0]["symbols"] == ["SPY"]
    assert len(calls) == 1


def test_vault_proxy_no_key_uses_local(monkeypatch):
    """No leased keys → local news.web_search serves; never raises/500s."""
    import app.agent.vault_proxy as vault

    monkeypatch.setenv("TAVILY_API_KEY", "")
    monkeypatch.setenv("EXA_API_KEY", "")
    monkeypatch.setenv("COHERE_API_KEY", "")
    monkeypatch.setattr(
        "app.agent.news.web_search",
        lambda query, max_results=8: {
            "query": query, "source": "duckduckgo",
            "results": [{"title": "t", "url": "https://x.test/b", "snippet": "s"}],
        },
    )
    docs = vault.vault_search("SPY breakout", top_k=8)
    assert len(docs) == 1
    assert docs[0]["provider"] == "duckduckgo"
    assert docs[0]["url"] == "https://x.test/b"
    # blank query and total provider failure both degrade to [] (never raise)
    assert vault.vault_search("   ") == []
    monkeypatch.setattr("app.agent.news.web_search",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("net down")))
    assert vault.vault_search("SPY") == []


def test_rerank_identity_by_default_and_local_when_enabled(monkeypatch):
    """AXIOM_RERANK_ENABLED unset → identity; =1 without Cohere key →
    local-mini trigram order (most overlapping first)."""
    import app.agent.vault_proxy as vault

    docs = [
        {"title": "unrelated sports roundup", "url": "u1", "snippet": "football scores"},
        {"title": "oil shock energy markets", "url": "u2", "snippet": "crude disruption"},
    ]
    monkeypatch.setenv("AXIOM_RERANK_ENABLED", "")
    monkeypatch.setenv("COHERE_API_KEY", "")
    assert vault.rerank("oil shock", docs) == docs  # identity, order kept

    monkeypatch.setenv("AXIOM_RERANK_ENABLED", "1")
    ranked = vault.rerank("oil shock", docs)
    assert [d["url"] for d in ranked] == ["u2", "u1"]
    assert vault.rerank("oil shock", docs, top_k=1) == [docs[1]]


def test_vault_endpoints_no_key_use_local(client, monkeypatch):
    """GET /api/agent/rag/search + POST /api/agent/rag/vault work keyless."""
    monkeypatch.setenv("TAVILY_API_KEY", "")
    monkeypatch.setenv("EXA_API_KEY", "")
    monkeypatch.setenv("AXIOM_RERANK_ENABLED", "")
    monkeypatch.setattr(
        "app.agent.news.web_search",
        lambda query, max_results=8: {
            "query": query, "source": "duckduckgo",
            "results": [{"title": "t", "url": "https://x.test/c", "snippet": "s"}],
        },
    )
    import json

    get_r = client.get("/api/agent/rag/search", params={"q": "SPY", "symbols": "SPY"})
    assert get_r.status_code == 200
    body = get_r.json()
    assert body["query"] == "SPY"
    assert body["results"] and body["results"][0]["provider"] == "duckduckgo"
    json.dumps(body)  # JSON-safe

    post_r = client.post("/api/agent/rag/vault",
                         json={"query": "SPY", "top_k": 5, "symbols": ["SPY"]})
    assert post_r.status_code == 200
    assert post_r.json()["results"] and post_r.json()["results"][0]["url"] == "https://x.test/c"


def test_rag_endpoint_mode_param(client):
    """GET /api/agent/rag accepts ?mode=hybrid without changing shapes."""
    from app.agent.knowledge import knowledge_store

    knowledge_store().add(
        "Crude supply disruption rattles energy markets and airlines.",
        symbols=[], strategies=[], kind="legacy",
    )
    r = client.get("/api/agent/rag",
                   params={"q": PARA_QUERY, "mode": "hybrid", "explain": 1})
    assert r.status_code == 200
    hits = r.json()["hits"]
    assert hits and all("hybrid" in h["why"] for h in hits)


def test_rag_eval_yaml_has_50_queries():
    """backend/benchmarks/rag_eval.yaml ships the 50-query eval set (§11.6)."""
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / "benchmarks" / "rag_eval.yaml").read_text(encoding="utf-8")
    entries = [ln for ln in text.splitlines() if ln.startswith("- {id:")]
    assert len(entries) == 50
    for family in ("oil_shock", "fed_pivot", "sector_rotation", "symbol_specific"):
        assert any("category: {}".format(family) in e for e in entries)
    assert all("paraphrase:" in e and "stuffed:" in e for e in entries)


def test_rag_config_defaults_and_parsing(monkeypatch):
    """AXIOM_RAG_MODE/EMBEDDING default auto/local; junk warns, never breaks."""
    from app.core.config import Settings, load_settings

    monkeypatch.setenv("AXIOM_RAG_MODE", "")
    monkeypatch.setenv("AXIOM_RAG_EMBEDDING", "")
    monkeypatch.setenv("AXIOM_RERANK_ENABLED", "")
    cfg = load_settings()
    assert cfg.rag_mode == "auto"
    assert cfg.rag_embedding == "local"
    assert cfg.rerank_enabled is False

    monkeypatch.setenv("AXIOM_RAG_MODE", "hybrid")
    monkeypatch.setenv("AXIOM_RAG_EMBEDDING", "off")
    monkeypatch.setenv("AXIOM_RERANK_ENABLED", "1")
    cfg = load_settings()
    assert (cfg.rag_mode, cfg.rag_embedding, cfg.rerank_enabled) == ("hybrid", "off", True)

    monkeypatch.setenv("AXIOM_RAG_MODE", "turbo")
    monkeypatch.setenv("AXIOM_RAG_EMBEDDING", "bogus")
    cfg = load_settings()
    assert (cfg.rag_mode, cfg.rag_embedding) == ("auto", "local")
    diags = Settings.load().validate()
    fields = {d[1] for d in diags}
    assert "AXIOM_RAG_MODE" in fields and "AXIOM_RAG_EMBEDDING" in fields


def test_render_memory_block_marks_teaches():
    """The prompt block labels a teach distinctly from everything else."""
    from app.agent.runner import render_memory_block

    assert render_memory_block([]) == ""

    block = render_memory_block(
        [
            {"kind": "teach", "text": "on SPY, 20-30 is stable", "source": "teach"},
            {"kind": "legacy", "text": "SMA crossover note", "source": "journal"},
        ]
    )
    assert block.startswith("\nMemory from past sessions/journal")
    assert "[teach] on SPY, 20-30 is stable" in block
    assert "[journal] SMA crossover note" in block


def test_memory_block_visibly_changes_once_a_teach_exists(tmp_path):
    """The P0 exit property (section 15.1), ported from the old exit-proof script.

    Legacy-only memory produces a block with no teach marker; adding one teach
    about the same text changes what the model actually receives. This is the
    injection half of the feature -- tests/test_rag.py's ranking tests cover the
    scoring half.
    """
    from app.agent.knowledge import KnowledgeStore
    from app.agent.rag import build_corpus, semantic_search
    from app.agent.runner import render_memory_block

    store = KnowledgeStore(path=tmp_path / "learnings.json")
    text = "NVDA momentum breakout setup with volume expansion confirmation"
    store.add(text, symbols=["NVDA"], kind="legacy", source_session="R-1")

    before = render_memory_block(
        semantic_search(text, build_corpus(knowledge=store.list(limit=200)), symbols=["NVDA"])
    )
    assert before, "legacy learning should be retrieved"
    assert "[teach]" not in before

    store.add(text, symbols=["NVDA"], kind="teach", tags=["context"], origin="teach")
    after = render_memory_block(
        semantic_search(text, build_corpus(knowledge=store.list(limit=200)), symbols=["NVDA"])
    )
    assert "[teach]" in after
    assert after.strip() != before.strip()