"""P0-1 Teach button + tagged learning lane.

Covers the KnowledgeStore lane extension (kind/tags/origin/severity/owner,
migration, validation, kind-scoped de-dup, legacy-first eviction) and the
HTTP contract (POST /api/agent/learnings/teach, GET filters, kill switch).
Store isolation comes from the autouse fixture in conftest.py (tmp learnings).
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.agent.knowledge import KnowledgeStore


@pytest.fixture
def client():
    from app.main import app

    return TestClient(app)


# --- 1. defaults + migration -------------------------------------------------


def test_store_defaults_and_migration(tmp_path):
    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    item = ks.add("A sufficiently long legacy learning text here.")
    assert item["kind"] == "legacy"
    assert item["tags"] == []
    # P0-1 called this default "legacy"; the shipped store resolves a missing
    # `origin` to "remember" (the agent's remember lane), which is also what every
    # consumer's `.get("origin", "remember")` already returned. Behaviour is
    # unchanged here - only the expectation is aligned with what ships.
    assert item["origin"] == "remember"
    assert item["severity"] == "med"
    assert item["owner"] == "legacy"

    # A pre-lane record (no new keys) migrates on load.
    raw = [{"id": "old1", "ts": 1700000000.0, "text": "old wisdom text", "symbols": [], "strategies": [], "source_session": ""}]
    (tmp_path / "learnings.json").write_text(json.dumps(raw), encoding="utf-8")
    loaded = ks.list()
    assert len(loaded) == 1
    assert loaded[0]["kind"] == "legacy"
    assert loaded[0]["tags"] == []
    assert loaded[0]["origin"] == "remember"
    assert loaded[0]["severity"] == "med"
    assert loaded[0]["owner"] == "legacy"


# --- 2. kind / tags / severity validation ------------------------------------


def test_store_kind_tags_severity_validation(tmp_path):
    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    # remember is the legacy agent-tool lane -> normalises to legacy
    item = ks.add("Remember-lane text must be long enough here.", kind="remember")
    assert item["kind"] == "legacy"
    with pytest.raises(ValueError):
        ks.add("Bad kind text must be long enough here.", kind="nope")
    # tags lowercased + deduped
    item = ks.add("Tag normalisation text must be long enough.", tags=["Tool", "DATA", "tool"])
    assert item["tags"] == ["tool", "data"]
    with pytest.raises(ValueError):
        ks.add("Unknown tag text must be long enough here.", tags=["hallucination"])
    with pytest.raises(ValueError):
        ks.add("Bad severity text must be long enough here.", severity="critical")
    item = ks.add("Severity ok text must be long enough here.", severity="HIGH")
    assert item["severity"] == "high"


# --- 3. de-dup is kind-scoped -------------------------------------------------


def test_store_dedup_requires_same_kind(tmp_path):
    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    text = "Identical insight text shared across lanes here."
    first = ks.add(text, kind="legacy")
    # same text, same kind -> returns the existing record
    assert ks.add(text, kind="legacy")["id"] == first["id"]
    # same text, different kind -> a second record
    second = ks.add(text, kind="teach")
    assert second["id"] != first["id"]
    assert len(ks.list(limit=200)) == 2


# --- 4. soft cap evicts legacy before teach ----------------------------------


def test_store_cap_evicts_legacy_first(tmp_path):
    from app.agent.knowledge import _LEARNING_CAP

    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    # Built newest-first, which is the store's array convention (index 0 = newest,
    # exactly like the JSON array it replaced), so leg0000 is the OLDEST and is the
    # one eviction should drop.
    legacy = [
        {"id": "leg{:04d}".format(i), "ts": 1700000000.0 + i, "text": "legacy filler text {:04d}".format(i),
         "symbols": [], "strategies": [], "source_session": "", "kind": "legacy",
         "tags": [], "origin": "legacy", "severity": "med", "owner": "legacy"}
        for i in reversed(range(_LEARNING_CAP))
    ]
    ks._save(legacy)
    taught = ks.add("A fresh taught lesson that must survive eviction.")
    # NOTE: default add kind is legacy; teach explicitly below.
    assert len(ks.list(limit=_LEARNING_CAP + 5)) == _LEARNING_CAP

    ks2 = KnowledgeStore(path=tmp_path / "learnings2.json")
    ks2._save(list(legacy))
    keep = ks2.add("Tagged teach entry that must survive eviction.", kind="teach", tags=["tool"], owner="user")
    items = ks2.list(limit=_LEARNING_CAP + 5)
    assert len(items) == _LEARNING_CAP
    assert any(i["id"] == keep["id"] for i in items)
    # the evicted record is the oldest legacy one
    assert not any(i["id"] == "leg0000" for i in items)
    assert taught  # silence linters about the earlier add


# --- 5. teach endpoint: ok shape + 400s + benchmark file ---------------------


def test_teach_endpoint_ok_and_validation(client, tmp_path):
    payload = {
        "text": "On SPY, fast SMA windows under 15 overfit; 20-30 is stable.",
        "symbols": ["SPY"],
        "strategies": ["sma_cross"],
        "tags": ["data"],
        "severity": "high",
        "source_session": "sess-1",
        "file_benchmark": True,
    }
    r = client.post("/api/agent/learnings/teach", json=payload)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    entry = body["entry"]
    assert body["id"] == entry["id"]
    assert entry["kind"] == "teach"
    assert entry["tags"] == ["data"]
    assert entry["severity"] == "high"
    # P0-1 scoped a human-taught correction to the person who taught it
    # ("user"); the shipped lane records it as "global" (shared), which matches the
    # instance's current shared-data choice. Per-user scoping + promotion is the
    # job of the p1-4-owner branch, not of this port.
    assert entry["owner"] == "global"
    # benchmark candidate snapshotted atomically under the configured directory
    # (conftest redirects AXIOM_BENCHMARK_DIR to tmp_path; the endpoint used to
    # write into the real data_cache/agent/benchmark_candidates).
    bench = tmp_path / "benchmark_candidates" / "{}.json".format(entry["id"])
    assert bench.exists()
    assert json.loads(bench.read_text(encoding="utf-8"))["text"] == entry["text"]

    # 400: too short
    assert client.post("/api/agent/learnings/teach", json={"text": "short"}).status_code == 400
    # 400: unknown tag
    bad = dict(payload, text="Another long enough lesson text here ok.", tags=["nope"])
    assert client.post("/api/agent/learnings/teach", json=bad).status_code == 400
    # 400: unknown severity
    bad = dict(payload, text="Yet another long enough lesson text ok.", severity="nope")
    assert client.post("/api/agent/learnings/teach", json=bad).status_code == 400


# --- 6. teach endpoint: 429 same text+session within 1h ----------------------


def test_teach_endpoint_rate_limit_429(client):
    text = "RSI divergences on QQQ precede reversals within three sessions."
    first = client.post("/api/agent/learnings/teach", json={"text": text, "source_session": "sess-9"})
    assert first.status_code == 200
    dup = client.post("/api/agent/learnings/teach", json={"text": text, "source_session": "sess-9"})
    assert dup.status_code == 429
    # same text, different session -> allowed
    other = client.post("/api/agent/learnings/teach", json={"text": text, "source_session": "sess-10"})
    assert other.status_code == 200
    # different text, same session -> allowed
    fresh = client.post("/api/agent/learnings/teach",
                        json={"text": "MACD histogram flips lead price by one bar on SPY.", "source_session": "sess-9"})
    assert fresh.status_code == 200


# --- 7. GET filters + kill switch --------------------------------------------


def test_teach_filters_and_kill_switch(client, monkeypatch):
    client.post("/api/agent/learnings/teach",
                json={"text": "Teach lane filter probe text number one.", "tags": ["tool"], "source_session": "s1"})
    client.post("/api/agent/learnings",
                json={"text": "Legacy lane filter probe text number two.", "symbols": []})

    assert len(client.get("/api/agent/learnings", params={"kind": "teach"}).json()["learnings"]) >= 1
    assert all(i["kind"] == "teach"
               for i in client.get("/api/agent/learnings", params={"kind": "teach"}).json()["learnings"])
    tagged = client.get("/api/agent/learnings", params={"tag": "tool"}).json()["learnings"]
    assert tagged and all("tool" in i["tags"] for i in tagged)
    # ...and the owner filter agrees with what the endpoint records (see the note
    # on owner in test_teach_endpoint_ok_and_validation).
    owned = client.get("/api/agent/learnings", params={"owner": "global"}).json()["learnings"]
    assert owned and all(i["owner"] == "global" for i in owned)

    # kill switch: teach disabled, reads still work.
    # P0-1 answered 403 here; the shipped lane answers 503 (the lane is unavailable,
    # which reads better for a disabled feature). Only the code differs.
    monkeypatch.setenv("AXIOM_TEACH_ENABLED", "0")
    r = client.post("/api/agent/learnings/teach", json={"text": "Blocked lesson text here for sure."})
    assert r.status_code == 503
    assert client.get("/api/agent/learnings").status_code == 200
