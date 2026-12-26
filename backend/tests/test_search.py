"""Tests for global search endpoint (app/search.py).

Uses tmp_path injection via monkeypatching module path globals, matching the
pattern in tests/test_events.py. Each test seeds isolated fixture data under
tmp_path and patches the search module's PLANS_ROOT / MEMOS_ROOT /
EXPERIMENTS_FILE / JOURNAL_FILE / RUNS_ROOT so real data_cache is never touched.
"""

from __future__ import annotations

import json
import time
from pathlib import Path


import app.search as search_mod


def _read_json_dir(root: Path) -> list[dict]:
    """Read every *.json in a directory — the old plans layout, for fixtures."""
    out: list[dict] = []
    if not root.exists():
        return out
    for path in sorted(root.glob("*.json")):
        if ".corrupt-" in path.stem:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(data, dict):
            out.append(data)
        elif isinstance(data, list):
            out.extend(d for d in data if isinstance(d, dict))
    return out


def _read_json_list(path: Path) -> list[dict]:
    """Read a JSON array file — the old experiments/journal layout, for fixtures."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(data, list):
        return []
    return [d for d in data if isinstance(d, dict)]


def _patch_roots(monkeypatch, tmp_path: Path):
    """Redirect every search source to tmp_path fixtures.

    Plans, experiments and journaled trades are read from their stores in
    production. Here they are injected as records, so these tests cover the
    matching/ranking logic; test_store_backed_sources_read_the_stores covers the
    wiring to SQLite.
    """
    plans = tmp_path / "plans"
    memos = tmp_path / "memos"
    runs = tmp_path / "runs"
    exp_file = tmp_path / "experiments.json"
    journal_file = tmp_path / "journal.json"
    # ensure dirs exist so search doesn't early-return missing
    plans.mkdir(parents=True, exist_ok=True)
    memos.mkdir(parents=True, exist_ok=True)
    runs.mkdir(parents=True, exist_ok=True)
    exp_file.write_text("[]", encoding="utf-8")
    journal_file.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(search_mod, "MEMOS_ROOT", memos)
    monkeypatch.setattr(search_mod, "RUNS_ROOT", runs)
    monkeypatch.setattr(search_mod, "plan_records", lambda: _read_json_dir(plans))
    monkeypatch.setattr(search_mod, "experiment_records", lambda: _read_json_list(exp_file))
    monkeypatch.setattr(search_mod, "journal_records", lambda: _read_json_list(journal_file))
    return {
        "plans": plans,
        "memos": memos,
        "runs": runs,
        "exp_file": exp_file,
        "journal_file": journal_file,
    }


def _write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_store_backed_sources_read_the_stores():
    """The migrated kinds must come from SQLite, not the frozen legacy files.

    conftest isolates the stores into tmp_path/axiom.db, so this cannot touch the
    real database.
    """
    from app.agent.experiments import experiment_store
    from app.agent.journal import trade_journal
    from app.agent.plan import plan_store

    # each source is exactly the store's own read
    assert search_mod.plan_records() == plan_store().list(limit=500)
    assert search_mod.experiment_records() == experiment_store().list(limit=10000)
    assert search_mod.journal_records() == trade_journal().list()

    # and a write is visible to search immediately (the legacy file is not)
    trade_journal().add({"symbol": "ZZSEARCH", "entry": 10.0, "exit": 11.0, "qty": 1.0})
    hits = search_mod._search_journal("ZZSEARCH", "zzsearch", True)
    assert hits, "a journaled trade written to the store must be searchable"
    assert hits[0]["symbol"] == "ZZSEARCH"


# ---------- keyword across at least 2 kinds ----------


def test_keyword_across_two_kinds(monkeypatch, tmp_path):
    roots = _patch_roots(monkeypatch, tmp_path)
    # plan containing keyword in report/market_report
    _write_json(roots["plans"] / "plan1.json", {
        "id": "plan1",
        "title": "GLD weekly outlook",
        "symbol": "GLD",
        "date": "2026-08-19",
        "report": "This is about unicorn_keyword in the market recap",
        "market_report": "",
        "trade_plan": [],
        "ts": time.time(),
    })
    # memo containing same keyword in thesis
    _write_json(roots["memos"] / "memo1.json", {
        "id": "memo1",
        "symbol": "SPY",
        "thesis": "Deep dive on unicorn_keyword thesis",
        "evidence_trail": [],
        "catalysts": "",
        "risks": "",
        "sizing": "",
        "notes": "",
        "plan_id": "",
        "created_at": "2026-08-18 10:00:00",
        "updated_at": "2026-08-18 10:00:00",
    })
    # also ensure experiments/journal/runs don't contain keyword
    res = search_mod.api_search(q="unicorn_keyword", limit=20)
    assert res["q"] == "unicorn_keyword"
    assert res["count"] >= 2
    kinds = {r["kind"] for r in res["results"]}
    assert "plan" in kinds
    assert "memo" in kinds
    for r in res["results"]:
        assert set(r) >= {"kind", "id", "title", "symbol", "date", "snippet", "href"}
        assert r["href"].startswith(("/plans", "/experiments", "/memos", "/journal", "/runs"))
        assert len(r["snippet"]) <= 140
        # snippet should contain keyword (case-insensitive)
        assert "unicorn_keyword".lower() in r["snippet"].lower() or "unicorn_keyword".lower() in r["title"].lower()


def test_case_insensitive_match(monkeypatch, tmp_path):
    roots = _patch_roots(monkeypatch, tmp_path)
    _write_json(roots["plans"] / "p.json", {
        "id": "p1",
        "title": "Hello World",
        "symbol": "SPY",
        "date": "2026-08-19",
        "report": "SpY rally was strong",
        "market_report": "",
        "trade_plan": [],
    })
    # query lower case should match upper case symbol/report
    res = search_mod.api_search(q="spy", limit=10)
    assert res["count"] >= 1
    assert any(r["kind"] == "plan" for r in res["results"])


# ---------- symbol query returns symbol matches first ----------


def test_symbol_query_ranking(monkeypatch, tmp_path):
    roots = _patch_roots(monkeypatch, tmp_path)
    # exact symbol match (should rank 0)
    _write_json(roots["plans"] / "exact.json", {
        "id": "exact",
        "title": "AAPL momentum plan",
        "symbol": "AAPL",
        "date": "2026-08-19",
        "report": "Body without the query term in a distinctive way - plain body",
        "market_report": "",
        "trade_plan": [],
    })
    # body-only match (symbol is MSFT, but body mentions AAPL) -> rank 2
    _write_json(roots["plans"] / "bodyonly.json", {
        "id": "bodyonly",
        "title": "MSFT value plan",
        "symbol": "MSFT",
        "date": "2026-08-19",
        "report": "This body mentions AAPL in passing as a comparable",
        "market_report": "",
        "trade_plan": [],
    })
    # also create a title-match plan (rank 1) to ensure ordering tiers
    _write_json(roots["plans"] / "titlematch.json", {
        "id": "titlematch",
        "title": "Why AAPL is interesting",
        "symbol": "GOOGL",
        "date": "2026-08-19",
        "report": "No symbol match here",
        "market_report": "",
        "trade_plan": [],
    })
    res = search_mod.api_search(q="AAPL", limit=10)
    # AAPL is a symbol-like query (all uppercase 1-6 chars) so exact symbol first
    assert res["count"] >= 3
    # first result should be the exact symbol match
    assert res["results"][0]["id"] == "exact"
    assert res["results"][0]["symbol"] == "AAPL"
    # second should be title match (rank 1) before body-only (rank 2)
    ids = [r["id"] for r in res["results"]]
    assert ids.index("titlematch") < ids.index("bodyonly")


def test_symbol_query_also_matches_experiments_and_memos(monkeypatch, tmp_path):
    roots = _patch_roots(monkeypatch, tmp_path)
    _write_json(roots["exp_file"].parent / "experiments.json", [
        {"id": "exp1", "ts": time.time(), "symbol": "TSLA", "strategy": "sma_cross", "tool": "backtest", "args": {}, "metrics": {}},
        {"id": "exp2", "ts": time.time(), "symbol": "AAPL", "strategy": "rsi", "tool": "backtest", "args": {}, "metrics": {}},
    ])
    # need to patch already done, but file was at tmp_path/experiments.json - we wrote to wrong place, fix
    # _patch_roots already set EXPERIMENTS_FILE to tmp_path/experiments.json, so rewrite there
    _write_json(roots["exp_file"], [
        {"id": "exp1", "ts": time.time(), "symbol": "TSLA", "strategy": "sma_cross", "tool": "backtest", "args": {}, "metrics": {}},
        {"id": "exp2", "ts": time.time(), "symbol": "AAPL", "strategy": "rsi", "tool": "backtest", "args": {}, "metrics": {}},
    ])
    res = search_mod.api_search(q="AAPL", limit=10)
    assert any(r["kind"] == "experiment" and r["id"] == "exp2" for r in res["results"])
    # exp1 should not be in results (different symbol, no body match)
    assert not any(r["id"] == "exp1" for r in res["results"])


# ---------- empty q ----------


def test_empty_q_returns_empty_results(monkeypatch, tmp_path):
    """Empty q returns empty results (count 0) — documented behaviour, not 422."""
    roots = _patch_roots(monkeypatch, tmp_path)
    _write_json(roots["plans"] / "p.json", {
        "id": "p1", "title": "Something", "symbol": "SPY", "date": "2026-08-19",
        "report": "hello", "trade_plan": []
    })
    res = search_mod.api_search(q="", limit=20)
    assert res["q"] == ""
    assert res["count"] == 0
    assert res["results"] == []
    # whitespace only also empty
    res2 = search_mod.api_search(q="   ", limit=20)
    assert res2["count"] == 0
    assert res2["results"] == []


# ---------- malformed source file does not break endpoint ----------


def test_malformed_source_does_not_break(monkeypatch, tmp_path):
    roots = _patch_roots(monkeypatch, tmp_path)
    # valid memo that should still be found
    _write_json(roots["memos"] / "good.json", {
        "id": "good",
        "symbol": "NVDA",
        "thesis": "Valid memo about resilient_keyword",
        "evidence_trail": [],
        "catalysts": "",
        "risks": "",
        "sizing": "",
        "notes": "",
        "created_at": "2026-08-18 10:00:00",
        "updated_at": "2026-08-18 10:00:00",
    })
    # corrupt plan file (malformed JSON)
    (roots["plans"] / "bad.json").write_text("{ this is not json", encoding="utf-8")
    # also corrupt experiments file? test per-source isolation: experiments malformed, but memo still found
    # instead, add a corrupt memo file
    (roots["memos"] / "bad2.json").write_text("not json at all", encoding="utf-8")
    # corrupt run file
    (roots["runs"] / "bad.json").write_text("{corrupt", encoding="utf-8")
    # corrupt journal file as malformed top-level (not a list)
    roots["journal_file"].write_text("{ not a list }", encoding="utf-8")

    # search for keyword present only in good memo -> should succeed despite corrupt files elsewhere
    res = search_mod.api_search(q="resilient_keyword", limit=20)
    # should not raise, should return the good memo
    assert res["count"] >= 1
    assert any(r["id"] == "good" and r["kind"] == "memo" for r in res["results"])


def test_malformed_experiments_file_skipped_gracefully(monkeypatch, tmp_path):
    roots = _patch_roots(monkeypatch, tmp_path)
    # experiments file is not JSON array but broken
    roots["exp_file"].write_text("{ broken json", encoding="utf-8")
    # valid plan still searchable
    _write_json(roots["plans"] / "p.json", {
        "id": "p1", "title": "Findme plan", "symbol": "SPY", "date": "2026-08-19",
        "report": "contains findme_keyword", "trade_plan": []
    })
    res = search_mod.api_search(q="findme_keyword", limit=10)
    assert res["count"] >= 1
    assert res["results"][0]["id"] == "p1"


# ---------- limit cap and snippet length ----------


def test_limit_capped_at_50(monkeypatch, tmp_path):
    roots = _patch_roots(monkeypatch, tmp_path)
    for i in range(60):
        _write_json(roots["plans"] / f"p{i}.json", {
            "id": f"p{i}",
            "title": f"Plan {i} with captest",
            "symbol": "SPY",
            "date": "2026-08-19",
            "report": "captest keyword everywhere",
            "trade_plan": [],
        })
    # request limit 50 should return 50, not 60
    res = search_mod.api_search(q="captest", limit=50)
    assert res["count"] == 50
    assert len(res["results"]) == 50
    # requesting limit 100 is rejected by Query validation (ge/le) -> FastAPI would 422,
    # but direct call with limit=100 should be capped to 50 by our manual cap
    res2 = search_mod.api_search(q="captest", limit=100)
    assert res2["count"] == 50


def test_snippet_length_and_href(monkeypatch, tmp_path):
    roots = _patch_roots(monkeypatch, tmp_path)
    long_body = "x" * 500 + " snippet_keyword " + "y" * 500
    _write_json(roots["plans"] / "p.json", {
        "id": "p1", "title": "Long plan", "symbol": "SPY", "date": "2026-08-19",
        "report": long_body, "trade_plan": []
    })
    res = search_mod.api_search(q="snippet_keyword", limit=10)
    assert res["count"] == 1
    r = res["results"][0]
    assert len(r["snippet"]) <= 140
    assert "snippet_keyword".lower() in r["snippet"].lower()
    # href must be a real in-app route
    assert r["href"].startswith("/plans")
    assert "/plans/" in r["href"] or r["href"] == "/plans"


def test_journal_and_runs_searchable(monkeypatch, tmp_path):
    roots = _patch_roots(monkeypatch, tmp_path)
    _write_json(roots["journal_file"], [
        {"id": "j1", "symbol": "MSFT", "notes": "Journal notes with journal_keyword", "setup": "breakout", "date": "2026-08-19", "ts": time.time()},
    ])
    _write_json(roots["runs"] / "run1.json", {
        "id": "run1", "symbol": "QQQ", "strategy": "rsi_mean_reversion", "name": "Run with run_keyword special", "start": "2026-01-01", "end": "2026-08-19", "saved_at": time.time()
    })
    res_j = search_mod.api_search(q="journal_keyword", limit=10)
    assert any(r["kind"] == "journal" and r["id"] == "j1" for r in res_j["results"])
    res_r = search_mod.api_search(q="run_keyword", limit=10)
    assert any(r["kind"] == "run" and r["id"] == "run1" for r in res_r["results"])


def test_response_shape(monkeypatch, tmp_path):
    roots = _patch_roots(monkeypatch, tmp_path)
    _write_json(roots["plans"] / "p.json", {
        "id": "p1", "title": "Shape test plan", "symbol": "SPY", "date": "2026-08-19",
        "report": "shape_keyword body", "trade_plan": []
    })
    res = search_mod.api_search(q="shape_keyword", limit=5)
    assert set(res.keys()) == {"q", "count", "results"}
    assert res["q"] == "shape_keyword"
    assert res["count"] == len(res["results"])
    for r in res["results"]:
        assert set(r.keys()) == {"kind", "id", "title", "symbol", "date", "snippet", "href"}
        assert r["kind"] in ("plan", "experiment", "memo", "journal", "run")
        assert isinstance(r["snippet"], str) and len(r["snippet"]) <= 140
