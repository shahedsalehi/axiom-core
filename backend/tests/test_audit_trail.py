"""Audit trail (research IDs + evidence links) — AGENT-2 plan tests."""

from __future__ import annotations

import json


# ---------- id schemes ----------


def test_id_schemes():
    from app.agent.store import make_idea_id, make_step_id

    assert make_step_id("ses_abcdef123456", 1) == "R-ses_abcd-1"
    assert make_step_id("short", 7) == "R-short-7"
    assert make_idea_id("plan0123456789", 2) == "I-plan0123-2"


def test_steps_with_ids_derives_for_old_sessions():
    from app.agent.store import steps_with_ids

    old = {
        "id": "ses_abcdef123456",
        "steps": [
            {"time": 1.0, "tool": "backtest", "args": {"symbol": "SPY"}, "ok": True},
            {"time": 2.0, "tool": "sweep", "args": {}, "ok": False},
        ],
    }
    out = steps_with_ids(old)
    assert [s["step_id"] for s in out] == ["R-ses_abcd-1", "R-ses_abcd-2"]
    assert [s["index"] for s in out] == [1, 2]
    # original untouched (read-only view)
    assert "step_id" not in old["steps"][0]


def test_steps_with_ids_keeps_stamped():
    from app.agent.store import steps_with_ids

    sess = {
        "id": "ses_abcdef123456",
        "steps": [
            {"time": 1.0, "tool": "backtest", "args": {}, "ok": True, "step_id": "R-abcdef12-9"},
        ],
    }
    out = steps_with_ids(sess)
    assert out[0]["step_id"] == "R-abcdef12-9"  # stamped id kept verbatim


# ---------- source extraction ----------


def test_step_sources_extracts_and_dedupes():
    from app.agent.store import step_sources

    st = {
        "args": {"url": "https://example.com/a", "symbol": "SPY"},
        "summary": 'saw https://example.com/b and again https://example.com/a',
    }
    assert step_sources(st) == ["https://example.com/a", "https://example.com/b"]


def test_step_sources_limit_and_no_urls():
    from app.agent.store import step_sources

    st = {"args": {}, "summary": "no links here"}
    assert step_sources(st) == []
    many = {"summary": " ".join(f"https://x{i}.com" for i in range(20))}
    assert len(step_sources(many, limit=3)) == 3


# ---------- idea <-> step linking ----------


def _steps():
    return [
        {
            "step_id": "R-abcdef12-1",
            "tool": "backtest",
            "args": {"symbol": "SPY"},
            "ok": True,
            "duration_s": 3.4,
            "summary": '{"sharpe": 1.2}',
        },
        {
            "step_id": "R-abcdef12-2",
            "tool": "web_search",
            "args": {"query": "SPY outlook"},
            "ok": True,
            "duration_s": 0.5,
            "summary": 'news at https://example.com/spy',
        },
        {
            "step_id": "R-abcdef12-3",
            "tool": "backtest",
            "args": {"symbol": "QQQ"},
            "ok": False,
            "duration_s": 1.0,
            "summary": "boom",
        },
    ]


def test_link_idea_evidence_matches_symbol_whole_word():
    from app.agent.store import link_idea_evidence

    links = link_idea_evidence({"symbol": "SPY"}, _steps())
    assert [row["step_id"] for row in links] == ["R-abcdef12-1", "R-abcdef12-2"]
    # first source url of the matching step is carried through
    assert links[1]["source_url"] == "https://example.com/spy"
    assert links[0]["source_url"] == ""
    assert "backtest ok in 3s" == links[0]["note"]


def test_link_idea_evidence_no_partial_symbol_match():
    from app.agent.store import link_idea_evidence

    # SPY must not match inside a longer ticker like SPYX
    steps = _steps() + [
        {"step_id": "R-abcdef12-4", "tool": "backtest", "args": {"symbol": "SPYX"}, "ok": True, "summary": ""},
    ]
    links = link_idea_evidence({"symbol": "SPY"}, steps)
    assert all(row["step_id"] != "R-abcdef12-4" for row in links)


def test_link_idea_evidence_empty_symbol_and_limit():
    from app.agent.store import link_idea_evidence

    assert link_idea_evidence({}, _steps()) == []
    steps = [
        {"step_id": f"R-abcdef12-{i}", "tool": "t", "args": {"symbol": "SPY"}, "ok": True, "summary": ""}
        for i in range(5)
    ]
    assert len(link_idea_evidence({"symbol": "SPY"}, steps, limit=2)) == 2


# ---------- annotate_ideas (idempotent, copy semantics) ----------


def test_annotate_ideas_stamps_and_links():
    from app.agent.store import annotate_ideas

    ideas = [{"symbol": "SPY", "side": "long"}, {"symbol": "QQQ"}]
    out = annotate_ideas(ideas, "ses_abcdef123456", _steps())
    assert [i["idea_id"] for i in out] == ["I-ses_abcd-1", "I-ses_abcd-2"]
    assert len(out[0]["evidence"]) == 2
    assert out[1]["evidence"][0]["step_id"] == "R-abcdef12-3"
    # originals untouched
    assert "idea_id" not in ideas[0] and "evidence" not in ideas[0]


def test_annotate_ideas_keeps_existing_ids_and_evidence():
    from app.agent.store import annotate_ideas

    ideas = [
        {"symbol": "SPY", "idea_id": "I-custom-1", "evidence": [{"step_id": "R-x-9", "tool": "t"}]},
        "not-a-dict",
    ]
    out = annotate_ideas(ideas, "scope01234567", _steps())
    assert len(out) == 1
    assert out[0]["idea_id"] == "I-custom-1"
    assert out[0]["evidence"][0]["step_id"] == "R-x-9"


# ---------- SessionStore integration ----------


def test_session_store_stamps_steps_and_annotates_trade_plan(tmp_path):
    from app.agent.store import SessionStore

    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    store.append_step(sid, {"time": 1.0, "tool": "backtest", "args": {"symbol": "SPY"}, "ok": True, "duration_s": 2.0, "summary": '{"sharpe": 1}'})
    store.append_step(sid, {"time": 2.0, "tool": "web_search", "args": {"query": "SPY news"}, "ok": True, "duration_s": 0.4, "summary": 'see https://example.com/spy-news'})

    d = store.get(sid)
    assert [s["step_id"] for s in d["steps"]] == [f"R-{sid[:8]}-1", f"R-{sid[:8]}-2"]

    store.update(sid, trade_plan=[{"symbol": "SPY", "side": "long"}])
    d = store.get(sid)
    idea = d["trade_plan"][0]
    assert idea["idea_id"] == f"I-{sid[:8]}-1"
    assert [row["step_id"] for row in idea["evidence"]] == [f"R-{sid[:8]}-1", f"R-{sid[:8]}-2"]
    assert idea["evidence"][1]["source_url"] == "https://example.com/spy-news"

    # idempotent: re-saving the same plan keeps ids/links
    store.update(sid, trade_plan=d["trade_plan"])
    d = store.get(sid)
    assert d["trade_plan"][0]["idea_id"] == f"I-{sid[:8]}-1"
    assert len(d["trade_plan"][0]["evidence"]) == 2


def test_session_store_old_step_without_step_id(tmp_path):
    from app.agent.store import SessionStore, steps_with_ids

    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    # simulate a pre-audit-trail session: raw step with no stamped id
    d = store._load(sid)
    d["steps"] = [{"time": 1.0, "tool": "backtest", "args": {"symbol": "SPY"}, "ok": True}]
    store._save(d)

    out = steps_with_ids(store.get(sid))
    assert out[0]["step_id"] == f"R-{sid[:8]}-1"


# ---------- PlanStore integration ----------


def test_plan_create_links_research_and_evidence(tmp_path, monkeypatch):
    from app.agent import plan as planmod
    from app.agent.plan import PlanStore
    from app.agent.store import SessionStore

    sstore = SessionStore(root=tmp_path / "sessions")
    sid = sstore.create({"title": "t", "objective": "o"})
    sstore.append_step(sid, {"time": 1.0, "tool": "backtest", "args": {"symbol": "SPY"}, "ok": True, "duration_s": 2.0, "summary": '{"sharpe": 1}'})
    monkeypatch.setattr(planmod, "session_store", lambda: sstore)

    pstore = PlanStore(root=tmp_path / "plans")
    plan = pstore.create(
        title="T", report="r", trade_plan=[{"symbol": "SPY", "side": "long"}], session_id=sid
    )
    assert plan["research_ids"] == [sid]
    idea = plan["trade_plan"][0]
    assert idea["idea_id"] == f"I-{sid[:8]}-1"
    assert idea["evidence"][0]["step_id"] == f"R-{sid[:8]}-1"

    # persisted + reloadable (backward-compatible shape: plain JSON)
    reloaded = pstore.get(plan["id"])
    assert json.loads(json.dumps(reloaded))["research_ids"] == [sid]


def test_plan_create_standalone_uses_plan_id_scope(tmp_path, monkeypatch):
    from app.agent import plan as planmod
    from app.agent.plan import PlanStore

    monkeypatch.setattr(planmod, "session_store", lambda: None)  # no session store at all
    pstore = PlanStore(root=tmp_path / "plans")
    plan = pstore.create(title="T", report="r", trade_plan=[{"symbol": "SPY"}])
    assert plan["research_ids"] == []
    assert plan["trade_plan"][0]["idea_id"] == f"I-{plan['id'][:8]}-1"
    assert plan["trade_plan"][0]["evidence"] == []


def test_plan_research_ids_falls_back_to_legacy_session_id():
    from app.agent.plan import plan_idea_scope, plan_research_ids

    old = {"id": "p123456789", "session_id": "ses_old000000"}  # pre-audit-trail plan
    assert plan_research_ids(old) == ["ses_old000000"]
    assert plan_idea_scope(old) == "ses_old000000"

    new = {"id": "p123456789", "session_id": "s1", "research_ids": ["s1", "s2"]}
    assert plan_research_ids(new) == ["s1", "s2"]

    none = {"id": "p123456789"}
    assert plan_research_ids(none) == []
    assert plan_idea_scope(none) == "p123456789"


# ---------- endpoint payload shape (JSON safety) ----------


def test_evidence_step_payload_is_json_safe():
    from app.main import _evidence_step

    st = {
        "step_id": "R-abcdef12-1",
        "index": 1,
        "time": 1700000000.5,
        "tool": "backtest",
        "ok": True,
        "duration_s": 3.456,
        "args": {"symbol": "SPY", "api_key": "secret-value"},
        "summary": "x" * 2000 + " https://example.com/a",
    }
    out = _evidence_step(st)
    text = json.dumps(out)  # must not raise; no NaN/Inf allowed downstream either
    assert len(out["result_summary"]) <= 800
    assert len(out["args_summary"]) <= 300
    assert "secret-value" not in text  # redacted
    assert out["sources"] == ["https://example.com/a"]
    assert out["duration_s"] == 3.46
