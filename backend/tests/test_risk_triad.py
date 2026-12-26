"""Tests for risk_triad + EpisodeStore."""

from __future__ import annotations

import json
import time



# ---------------------------------------------------------------------------
# risk_triad
# ---------------------------------------------------------------------------


def test_risk_triad_mock_aligned():
    from app.agent.risk_triad import run_risk_triad

    class MockLike:
        api = "mock"

    ideas = [
        {"symbol": "NVDA", "side": "long", "entry": 500, "stop": 490, "target": 520},
        {"symbol": "TSLA", "direction": "short", "entry": 300, "stop": 310, "target": 280},
    ]
    out = run_risk_triad(MockLike(), ideas, report="r", brief={})
    assert len(out) == 2
    for r in out:
        assert "symbol" in r
        assert "risk_score" in r
        assert 0 <= r["risk_score"] <= 10
        assert r["sizing"] in {"full", "half", "quarter", "skip"}
        assert "aggressive" in r and isinstance(r["aggressive"], str) and r["aggressive"]
        assert "conservative" in r and r["conservative"]
        assert "neutral" in r and r["neutral"]
        assert "verdict" in r and r["verdict"]
    assert out[0]["symbol"] == "NVDA"
    assert out[1]["symbol"] == "TSLA"
    # mock values
    assert out[0]["risk_score"] == 5.0
    assert out[0]["sizing"] == "half"


def test_risk_triad_per_idea_failure_isolation():
    from app.agent.risk_triad import run_risk_triad

    class Flaky:
        api = "real"

        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("boom on NVDA")
            return {
                "raw": json.dumps(
                    {
                        "risk_score": 3.0,
                        "sizing": "full",
                        "aggressive": "agg",
                        "conservative": "cons",
                        "neutral": "neut",
                        "verdict": "verdict ok",
                    }
                )
            }

    ideas = [
        {"symbol": "NVDA", "side": "long", "entry": 100, "stop": 95, "target": 110},
        {"symbol": "AAPL", "side": "long", "entry": 200, "stop": 195, "target": 210},
    ]
    out = run_risk_triad(Flaky(), ideas)
    assert len(out) == 2
    assert "error" in out[0]
    assert out[0]["symbol"] == "NVDA"
    # second idea succeeded
    assert out[1]["symbol"] == "AAPL"
    assert out[1]["risk_score"] == 3.0
    assert "error" not in out[1]


def test_risk_triad_tolerant_json_parsing():
    from app.agent.risk_triad import run_risk_triad

    class Messy:
        api = "real"

        def chat(self, messages, tools):
            # prose around JSON, like critic's pattern
            return {
                "raw": 'Sure thing, here is the triad:\n```json\n{"risk_score": 8.1, "sizing": "quarter", "aggressive": "a", "conservative": "c", "neutral": "n", "verdict": "v"}\n```\nDone.'
            }

    ideas = [{"symbol": "GLD", "side": "long"}]
    out = run_risk_triad(Messy(), ideas)
    assert len(out) == 1
    assert out[0]["risk_score"] == 8.1
    assert out[0]["sizing"] == "quarter"


def test_risk_triad_missing_numbers_tolerant():
    from app.agent.risk_triad import run_risk_triad

    class MockLike:
        api = "mock"

    # missing entry/stop/target entirely
    ideas = [{"symbol": "SPY"}]
    out = run_risk_triad(MockLike(), ideas)
    assert out[0]["symbol"] == "SPY"
    assert out[0]["risk_score"] == 5.0

    # direction alias
    ideas2 = [{"symbol": "QQQ", "direction": "bear"}]
    out2 = run_risk_triad(MockLike(), ideas2)
    assert out2[0]["symbol"] == "QQQ"


def test_risk_triad_empty_returns_empty():
    from app.agent.risk_triad import run_risk_triad

    class MockLike:
        api = "mock"

    assert run_risk_triad(MockLike(), []) == []


# ---------------------------------------------------------------------------
# EpisodeStore
# ---------------------------------------------------------------------------


def test_episode_store_roundtrip(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    rec = es.add(ts=time.time(), kind="debate", symbols=["NVDA"], stance="bullish", ideas=[{"symbol": "NVDA", "side": "long", "stance": "bullish"}], session_id="s1")
    assert rec["id"]
    # for_symbols case-insensitive
    got = es.for_symbols(["nvda"])
    assert len(got) == 1
    assert got[0]["id"] == rec["id"]

    # update outcome
    assert es.update_outcome(rec["id"], [{"symbol": "NVDA", "side": "long", "realized_return_pct": 2.1, "correct": True}]) is True
    # context_block contains symbol + HIT
    block = es.context_block(["NVDA"])
    assert "NVDA" in block
    assert "HIT" in block
    assert "2.1%" in block or "+2.1%" in block

    # stats hit_rate math: 1 hit
    st = es.stats(symbols=["NVDA"])
    assert st["n"] == 1
    assert st["hits"] == 1
    assert st["misses"] == 0
    assert st["hit_rate"] == 1.0

    # add a miss and check rate 0.5
    rec2 = es.add(ts=time.time(), kind="debate", symbols=["TSLA"], stance="bearish", ideas=[{"symbol": "TSLA", "side": "short"}], session_id="s2")
    es.update_outcome(rec2["id"], [{"symbol": "TSLA", "side": "short", "realized_return_pct": -3.4, "correct": False}])
    block2 = es.context_block(["TSLA"])
    assert "TSLA" in block2
    assert "MISS" in block2

    st_all = es.stats()
    assert st_all["n"] == 2
    assert st_all["hits"] == 1
    assert st_all["misses"] == 1
    assert st_all["hit_rate"] == 0.5

    # stats filtered by symbol
    st_nvda = es.stats(symbols=["NVDA"])
    assert st_nvda["n"] == 1

    # unknown id
    assert es.update_outcome("nope", []) is False


def test_episode_store_dedup(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    r1 = es.add(ts=1000.0, kind="risk_triad", symbols=["AAPL"], stance="neutral", session_id="sess1")
    r2 = es.add(ts=1001.0, kind="risk_triad", symbols=["aapl"], stance="neutral", session_id="sess1")
    assert r1["id"] == r2["id"]
    assert len(es._load()) == 1
    # different session_id -> not deduped
    r3 = es.add(ts=1002.0, kind="risk_triad", symbols=["AAPL"], stance="neutral", session_id="sess2")
    assert r3["id"] != r1["id"]
    assert len(es._load()) == 2


def test_episode_store_cap(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    for i in range(305):
        es.add(ts=float(1000 + i), kind="debate", symbols=[f"SYM{i}"], session_id=f"s{i}")
    items = es._load()
    assert len(items) == 300
    # oldest (s0) should have been dropped, newest preserved
    ids = {r["session_id"] for r in items}
    assert "s0" not in ids
    assert "s304" in ids


def test_episode_store_context_empty_and_case_insensitive(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    assert es.context_block(["NVDA"]) == ""
    assert es.for_symbols(["nvda"]) == []
    # add mixed case, query lower
    es.add(ts=time.time(), kind="debate", symbols=["NvDa"], session_id="s1")
    assert len(es.for_symbols(["nvda"])) == 1
    assert len(es.for_symbols(["NVDA"])) == 1
    # context limited - returns "" or contains symbol when no outcomes? should still show (no outcome yet)
    block = es.context_block(["nvda"])
    assert "NVDA" in block or "NvDa" in block or "NVDA" in block.upper()


def test_episode_store_stats_no_outcomes(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    es.add(ts=time.time(), kind="debate", symbols=["SPY"], session_id="s1")
    st = es.stats(symbols=["SPY"])
    assert st["n"] == 0
    assert st["hit_rate"] is None


def test_episode_store_risk_triad_kind(tmp_path):
    from app.agent.knowledge import EpisodeStore

    es = EpisodeStore(path=tmp_path / "episodes.json")
    rec = es.add(
        ts=time.time(),
        kind="risk_triad",
        symbols=["NVDA"],
        ideas=[{"symbol": "NVDA", "side": "long", "risk_score": 4.2, "sizing": "half"}],
        session_id="s1",
    )
    assert rec["kind"] == "risk_triad"
    assert rec["ideas"][0]["risk_score"] == 4.2
    assert rec["ideas"][0]["sizing"] == "half"
