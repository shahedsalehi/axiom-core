"""Unit tests for the "Why?" explainability panel (#11).

The module is pure logic over the session/plan stores, so every test drives it
with temp-directory stores via monkeypatched singletons (no network, no HTTP).
The endpoint handlers are also exercised directly (FastAPI TestClient needs
httpx, which isn't installed here) with the same temp stores.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import app.explain as explain_mod
from app.agent.plan import PlanStore
from app.agent.store import SessionStore, steps_with_ids
from app.core import db


@pytest.fixture
def stores(tmp_path, monkeypatch):
    root = Path(tmp_path)
    sess = SessionStore(root / "sessions")
    plans = PlanStore(root / "plans")
    monkeypatch.setattr(explain_mod, "session_store", lambda: sess)
    monkeypatch.setattr(explain_mod, "plan_store", lambda: plans)
    # plan.py's create() looks up the producing session through its own import
    import app.agent.plan as plan_mod

    monkeypatch.setattr(plan_mod, "session_store", lambda: sess)
    return sess, plans


def _inject_doc(store: SessionStore, sid: str, doc) -> None:
    """Write ``doc`` straight into a session's ``doc`` column.

    Sessions are SQLite rows now, so the old "drop a corrupt/hand-edited JSON
    file next to the others" injection is a direct UPDATE of the blob column.
    """
    payload = doc if isinstance(doc, str) else json.dumps(doc)
    with db.connect(store.db_path) as conn:
        conn.execute(
            "UPDATE agent_sessions SET doc = :doc WHERE id = :id",
            {"doc": payload, "id": sid},
        )


def _make_session(sess: SessionStore, with_steps: bool = True) -> str:
    """A research session carrying one trade-plan idea for AAPL with steps."""
    sid = sess.create({"title": "AAPL research", "objective": "Is AAPL a buy?"})
    if with_steps:
        sess.append_step(
            sid,
            {
                "tool": "backtest",
                "args": {"symbol": "AAPL", "strategy": "momentum"},
                "summary": "sharpe 1.42, max_drawdown -0.08",
                "ok": True,
                "duration_s": 2.5,
            },
        )
        sess.append_step(
            sid,
            {
                "tool": "news",
                "args": {"symbol": "AAPL"},
                "summary": "article at https://example.com/aapl-earnings",
                "ok": True,
                "duration_s": 1.1,
            },
        )
    sess.update(
        sid,
        trade_plan=[
            {
                "symbol": "AAPL",
                "side": "long",
                "entry": 190.5,
                "target": 210.0,
                "stop": 180.0,
                "confidence": "HIGH",
                "rationale": "Momentum + earnings beat with strong backtest sharpe.",
            }
        ],
    )
    sess.set_status(sid, "done", provider="mock")
    return sid


# ---------- empty / graceful states ----------


def test_explain_list_empty(stores):
    sess, plans = stores
    r = explain_mod.explain_list()
    assert r["items"] == []
    assert r["n"] == 0
    assert r["n_with_evidence"] == 0
    assert r["n_missing_evidence"] == 0


def test_explain_missing_id_never_raises(stores):
    r = explain_mod.explain("I-DOES-NOT-EXIST")
    assert r["found"] is False
    assert r["reasoning_chain"] == []
    assert r["cited_sources"] == []
    assert r["has_evidence"] is False


def test_explain_empty_id(stores):
    r = explain_mod.explain("")
    assert r["found"] is False


# ---------- populated evidence ----------


def test_explain_list_flags_evidence(stores):
    sess, plans = stores
    _make_session(sess)
    r = explain_mod.explain_list()
    assert r["n"] == 1
    assert r["n_with_evidence"] == 1
    assert r["n_missing_evidence"] == 0
    item = r["items"][0]
    assert item["symbol"] == "AAPL"
    assert item["side"] == "long"
    assert item["has_evidence"] is True
    assert item["n_sources"] == 1
    assert item["n_steps"] == 2
    assert item["idea_id"].startswith("I-")
    assert item["source_type"] == "session"


def test_explain_populated_evidence(stores):
    sess, plans = stores
    _make_session(sess)
    listing = explain_mod.explain_list()
    idea_id = listing["items"][0]["idea_id"]

    r = explain_mod.explain(idea_id)
    assert r["found"] is True
    assert r["symbol"] == "AAPL"
    assert "Momentum" in r["claim"]
    assert r["has_evidence"] is True
    # reasoning chain = the two captured tool steps in order
    assert len(r["reasoning_chain"]) == 2
    assert r["reasoning_chain"][0]["tool"] == "backtest"
    assert r["reasoning_chain"][1]["tool"] == "news"
    # cited sources dedupe + label
    assert any("example.com/aapl-earnings" in s["source_url"] for s in r["cited_sources"])
    assert all(s["source_url"] for s in r["cited_sources"])
    # snapshot pins what was known / when
    assert r["snapshot"]["status"] == "done"
    assert r["snapshot"]["provider"] == "mock"
    assert r["snapshot"]["n_steps"] == 2
    assert r["snapshot"]["created_at"] is not None
    # evidence links carry stable ids
    assert all(item.get("step_id") for item in r["evidence"])


def test_explain_plan_source(stores):
    sess, plans = stores
    sid = _make_session(sess)
    plans.create(
        "Weekly Plan",
        "Market report text",
        trade_plan=[{"symbol": "AAPL", "side": "long", "confidence": "MED", "rationale": "Trend continuation."}],
        session_id=sid,
    )
    r = explain_mod.explain_list()
    # the plan and its producing session share the same scope, so the plan's
    # idea id mirrors the session's — it is listed once, as the plan source.
    assert r["n"] == 1
    assert r["n_with_evidence"] == 1
    plan_idea = r["items"][0]
    assert plan_idea["source_type"] == "plan"
    assert plan_idea["has_evidence"] is True
    detail = explain_mod.explain(plan_idea["idea_id"])
    assert detail["found"] is True
    assert detail["source_type"] == "plan"
    assert detail["source_title"] == "Weekly Plan"
    assert len(detail["reasoning_chain"]) == 2


# ---------- missing evidence ----------


def test_explain_list_missing_evidence_flag(stores):
    sess, plans = stores
    sid = sess.create({"title": "no-evidence session"})
    sess.update(sid, trade_plan=[{"symbol": "MSFT", "side": "short", "rationale": "No steps behind this."}])
    r = explain_mod.explain_list()
    assert r["n"] == 1
    assert r["n_with_evidence"] == 0
    assert r["n_missing_evidence"] == 1
    item = r["items"][0]
    assert item["has_evidence"] is False
    assert item["n_sources"] == 0
    assert item["n_steps"] == 0

    detail = explain_mod.explain(item["idea_id"])
    assert detail["found"] is True
    assert detail["has_evidence"] is False
    assert detail["reasoning_chain"] == []
    assert detail["cited_sources"] == []


def test_explain_non_json_values_are_cleaned(stores):
    sess, plans = stores
    sid = _make_session(sess)
    # a step with NaN/inf-like values must not break JSON-safety
    sess.append_step(
        sid,
        {
            "tool": "correlation",
            "args": {"symbol": "AAPL", "value": float("nan")},
            "summary": "inf check",
            "ok": True,
        },
    )
    listing = explain_mod.explain_list()
    detail = explain_mod.explain(listing["items"][0]["idea_id"])
    assert detail["found"] is True
    import json

    json.dumps(detail)  # must not raise on NaN


# ---------- endpoints (handlers called directly) ----------


def test_api_explain_list_endpoint(stores):
    import app.main as main

    sess, plans = stores
    _make_session(sess)
    r = main.api_explain_list()
    assert r["n"] == 1
    assert r["n_with_evidence"] == 1
    idea_id = r["items"][0]["idea_id"]
    d = main.api_explain_detail(idea_id)
    assert d["found"] is True
    assert len(d["reasoning_chain"]) == 2


def test_api_explain_detail_missing_endpoint(stores):
    import app.main as main

    d = main.api_explain_detail("I-NOPE")
    assert d["found"] is False
    assert d["reasoning_chain"] == []


# ---------- robustness (D2/D3): corrupt stores never block explain ----------


def test_session_store_get_corrupt_doc_degrades_safely(tmp_path):
    """A stored session whose ``doc`` blob is not JSON must still read back —
    degraded to an empty remainder, never raising JSONDecodeError — and an
    unknown id still reads as absent (None)."""
    store = SessionStore(tmp_path / "sessions")
    sid = store.create({"title": "t"})
    assert store.get(sid)["brief"] == {"title": "t"}  # readable before the damage
    _inject_doc(store, sid, "{ corrupt !!!")
    doc = store.get(sid)  # never raises JSONDecodeError
    assert doc is not None
    assert doc["id"] == sid
    assert doc["brief"] == {}  # the unreadable remainder degrades to empty
    assert store.get("x") is None  # unknown ids read as absent, as before


def test_corrupt_session_never_blocks_explain(stores):
    sess, plans = stores
    sid = _make_session(sess)
    # the fixture session really does carry a collectable idea before the damage
    assert sess.get(sid)["trade_plan"]
    _inject_doc(sess, sid, "{ corrupt !!!")
    r = explain_mod.explain_list()
    assert r["n"] == 0
    assert explain_mod.explain("I-anything")["found"] is False


def test_session_steps_not_a_list_is_skipped(stores):
    sess, plans = stores
    sid = sess.create({"title": "weird steps"})
    doc = {
        "id": sid,
        "created_at": 1_700_000_000.0,
        "updated_at": 1_700_000_000.0,
        "status": "done",
        "brief": {"title": "t", "kind": "research"},
        "report": "",
        "steps": {"not": "a list"},
        "trade_plan": [{"symbol": "AAPL", "side": "long", "rationale": "x"}],
    }
    _inject_doc(sess, sid, doc)
    # D3 guard itself: a document whose steps is not a list yields no steps
    # (the row's step log is materialised from the child table, so the malformed
    # blob value is skipped rather than surfaced).
    assert steps_with_ids({"id": sid, "steps": {"not": "a list"}}) == []
    r = explain_mod.explain_list()
    assert r["n"] == 1
    detail = explain_mod.explain(r["items"][0]["idea_id"])
    assert detail["found"] is True
    assert detail["reasoning_chain"] == []
    assert detail["cited_sources"] == []


# ---------- D10: secret keys redacted case-insensitively ----------


def test_secret_keys_redacted_broadly(stores):
    sess, plans = stores
    sid = _make_session(sess)
    sess.append_step(
        sid,
        {
            "tool": "fetch",
            "args": {
                "url": "https://example.com",
                "token": "tok-secret",
                "authorization": "auth-secret",
                "apikey": "key-secret",
                "password": "pw-secret",
                "credential": "cred-secret",
            },
            "summary": "ok",
            "ok": True,
        },
    )
    r = explain_mod.explain_list()
    detail = explain_mod.explain(r["items"][0]["idea_id"])
    blob = json.dumps(detail)
    for secret in ("tok-secret", "auth-secret", "key-secret", "pw-secret", "cred-secret"):
        assert secret not in blob


# ---------- D11: cited sources restricted to http(s), control chars stripped ----------


def test_cited_sources_only_http(stores):
    sess, plans = stores
    sid = _make_session(sess)
    sess.append_step(
        sid,
        {
            "tool": "news",
            "args": {"symbol": "AAPL", "url": "ftp://bogus.example"},
            "summary": "source javascript:alert(1) and https://ok.example/x",
            "ok": True,
        },
    )
    r = explain_mod.explain_list()
    detail = explain_mod.explain(r["items"][0]["idea_id"])
    urls = [s["source_url"] for s in detail["cited_sources"]]
    assert urls
    assert all(u.startswith(("http://", "https://")) for u in urls)
    assert "https://ok.example/x" in urls


# ---------- D16: session dates rendered with the UTC rule ----------


def test_session_date_uses_utc(stores):
    sess, plans = stores
    sid = sess.create({"title": "utc test"})
    # read/write through the store's public API (no JSON file to edit any more)
    sess.update(
        sid,
        created_at=1_700_000_000.0,
        trade_plan=[{"symbol": "AAPL", "side": "long", "rationale": "x"}],
    )
    assert sess.get(sid)["created_at"] == 1_700_000_000.0
    r = explain_mod.explain_list()
    expected = datetime.fromtimestamp(1_700_000_000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    assert r["items"][0]["date"] == expected


# ---------- D18: collection cached until the store changes ----------


def test_explain_caches_until_store_changes(tmp_path, monkeypatch):
    root = Path(tmp_path)
    sess = SessionStore(root / "sessions")
    plans = PlanStore(root / "plans")
    monkeypatch.setattr(explain_mod, "session_store", lambda: sess)
    monkeypatch.setattr(explain_mod, "plan_store", lambda: plans)
    import app.agent.plan as plan_mod

    monkeypatch.setattr(plan_mod, "session_store", lambda: sess)

    _make_session(sess)
    calls = {"n": 0}
    orig_list = sess.list

    def _counting_list():
        calls["n"] += 1
        return orig_list()

    monkeypatch.setattr(sess, "list", _counting_list)

    explain_mod.explain_list()
    first = calls["n"]
    explain_mod.explain_list()
    assert calls["n"] == first  # second call served from the cache

    _make_session(sess)  # new session -> database fingerprint change -> invalidated
    explain_mod.explain_list()
    assert calls["n"] > first


def test_explain_reflects_new_store_after_invalidation(stores):
    sess, plans = stores
    assert explain_mod.explain_list()["n"] == 0
    _make_session(sess)
    r = explain_mod.explain_list()
    assert r["n"] == 1
    d = explain_mod.explain(r["items"][0]["idea_id"])
    assert d["found"] is True


def test_plan_only_write_invalidates_the_explain_cache(stores):
    """A plan write must bust the Explain cache on its own.

    Explain fingerprints *both* stores. When PlanStore moved to SQLite it gained
    a ``db_path``, so the generic database probe — which can only read the
    session table — matched it too, and a plan-only write left the Ideas cache
    stale: new plans would not appear on the Explain page until some session
    happened to change. ``PlanStore.fingerprint()`` is what keeps this honest.
    """
    _sess, plans = stores
    assert explain_mod.explain_list()["n"] == 0

    plans.create(
        "Plan A",
        report="report A",
        trade_plan=[{"symbol": "AAPL", "side": "long", "entry": 10, "stop": 9, "target": 12}],
    )
    assert explain_mod.explain_list()["n"] == 1

    # No session changes here, so only the plan store's own fingerprint can
    # invalidate the cache.
    plans.create(
        "Plan B",
        report="report B",
        trade_plan=[{"symbol": "MSFT", "side": "short", "entry": 20, "stop": 22, "target": 18}],
    )
    assert explain_mod.explain_list()["n"] == 2