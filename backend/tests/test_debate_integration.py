"""Wave 2 integration tests: adversarial debate + risk triad wired into the
agent runner's post-report zone, episode memory linking, and brief injection.

No real LLM needed: the runner tests use a mock-api fake client (debate and
triad short-circuit deterministically for api == "mock"), and store writes are
redirected to tmp_path by the autouse conftest fixture.
"""

from __future__ import annotations

import time

from app.agent.config import AgentConfig
from app.agent.knowledge import EpisodeStore
from app.agent.plan import PlanStore
from app.agent.store import SessionStore

_PLAN_JSON = (
    "## TRADE PLAN\n```json\n"
    '{"ideas": [{"symbol": "XYZ", "instrument": "stock", "side": "long", '
    '"entry": 10, "stop": 9, "target": 12, "size": "", "risk_pct": 1.0, '
    '"expiry": null, "strike": 0, "rationale": "vibes", "confidence": "low"}]}\n'
    "```\n"
)


class FakeChat:
    """Mock-api client: the main reply is a report with a trade plan; debate
    and risk_triad see api == 'mock' and return deterministic canned output."""

    api = "mock"

    def __init__(self):
        self.calls = 0

    def chat(self, messages, tools):
        self.calls += 1
        return {"report": "# Brief\n\nSome analysis.\n\n" + _PLAN_JSON}


def _mk_runner(tmp_path, kind="morning"):
    from app.agent.runner import AgentRunner

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o", "kind": kind, "symbols": ["XYZ"]})
    r = AgentRunner(cfg, store, sid)
    r.client = FakeChat()
    return r, store, sid


def test_editorial_brief_uses_public_tools_and_cannot_save_a_trade_plan(tmp_path, monkeypatch):
    from app.agent.morning import EDITORIAL_TOOLS

    r, store, sid = _mk_runner(tmp_path)
    session = store.get(sid)
    store.update(sid, brief={**session["brief"], "editorial_draft": True, "context": (
        "## Market leads\nOpening observation\n\n"
        "## PAST CALLS & OUTCOMES\nprivate fixture marker\n\n"
        "## Your debate track record\nprivate fixture marker\n\n"
        "## Calibration (last 120 days)\nprivate fixture marker\n\n"
        "## Approved morning scenarios for review\nPublic scenario fixture"
    )})
    requested = []

    class EditorialChat(FakeChat):
        def chat(self, messages, tools):
            self.calls += 1
            assert {item["name"] for item in tools} == EDITORIAL_TOOLS
            assert "private fixture marker" not in str(messages)
            assert "Public scenario fixture" in str(messages)
            if self.calls == 1:
                return {"tool_calls": [{"name": "alpaca_positions", "args": {}},
                                       {"name": "technicals_snapshot", "args": {"symbol": "XYZ"}}]}
            return {"report": "An observation.\n\n" + _PLAN_JSON}

    def invoke(name, args):
        requested.append(name)
        return {"ok": True, "symbol": "XYZ"}

    def forbidden(*args, **kwargs):
        raise AssertionError("An editorial run cannot read private research memory.")

    monkeypatch.setattr(r, "_research_memory", forbidden)
    monkeypatch.setattr("app.agent.runner.invoke_tool", invoke)
    r.client = EditorialChat()
    assert r.run(extra_context="private fixture marker")["status"] == "done"
    saved = store.get(sid)
    assert requested == ["technicals_snapshot"]
    assert saved["prompt_id"] == "agent.editorial"
    assert saved["trade_plan"] == [] and not saved.get("plan_id")
    assert not saved.get("debate") and not saved.get("episode_id")
    assert any("alpaca_positions** withheld" in event["message"] for event in saved["events"])


# ---------------------------------------------------------------------------
# pure section renderer
# ---------------------------------------------------------------------------


def test_debate_sections_renders_both_blocks():
    from app.agent.runner import _debate_sections

    debate = {
        "rounds": 2,
        "stance": "bullish",
        "strongest_bull": "Sharpe holds OOS.",
        "strongest_bear": "Thin sample.",
        "synthesis": "Long with reduced size.",
        "confidence_delta": 0.4,
    }
    triad = [
        {"symbol": "NVDA", "risk_score": 4.2, "sizing": "half", "verdict": "ok | fine"},
        {"symbol": "BAD", "error": "boom"},
    ]
    out = _debate_sections(debate, triad)
    assert "## DEBATE" in out
    assert "**Stance:** bullish | **Tilt:** +0.4 | **Rounds:** 2" in out
    assert "**Bull (strongest):** Sharpe holds OOS." in out
    assert "**Bear (strongest):** Thin sample." in out
    assert "**Synthesis:** Long with reduced size." in out
    assert "## RISK TRIAD" in out
    assert "| NVDA | 4.2 | half | ok \\| fine |" in out
    # errored triad rows are dropped, not rendered
    assert "BAD" not in out


def test_debate_sections_empty_and_partial():
    from app.agent.runner import _debate_sections

    assert _debate_sections(None, None) == ""
    assert _debate_sections({"error": "x", "rounds": 0}, None) == ""
    # triad only -> no DEBATE header
    out = _debate_sections(None, [{"symbol": "AAPL", "risk_score": 7.5, "sizing": "quarter", "verdict": "v"}])
    assert "## DEBATE" not in out
    assert "## RISK TRIAD" in out
    assert "| AAPL | 7.5 | quarter | v |" in out
    # debate error dict must not render even with a good triad
    out2 = _debate_sections({"error": "boom"}, [{"symbol": "AAPL", "risk_score": 1.0, "sizing": "full", "verdict": "v"}])
    assert "## DEBATE" not in out2 and "## RISK TRIAD" in out2


# ---------------------------------------------------------------------------
# guarded runner methods
# ---------------------------------------------------------------------------


def test_run_debate_skips_research_kind(tmp_path):
    """Ad-hoc research sessions skip the debate (cost control): no LLM calls,
    returns None, nothing stored."""
    r, store, sid = _mk_runner(tmp_path, kind="research")
    res = r._run_debate("report text")
    assert res is None
    assert r.client.calls == 0
    stored = store.get(sid)
    assert not stored.get("debate")
    assert not [e for e in stored.get("events") or [] if e.get("type") == "debate"]


def test_run_debate_runs_for_morning_and_stores(tmp_path):
    """A morning-kind session runs the (mock) debate, stores it on the session
    and appends a debate event summarizing stance + tilt."""
    r, store, sid = _mk_runner(tmp_path, kind="morning")
    res = r._run_debate("report text")
    assert isinstance(res, dict) and res.get("rounds") == 2
    stored = store.get(sid)
    assert stored["debate"]["stance"] == "mixed"
    events = [e for e in stored.get("events") or [] if e.get("type") == "debate"]
    assert len(events) == 1
    assert "mixed" in events[0]["message"]


def test_run_debate_failure_returns_none(monkeypatch, tmp_path):
    """A raising run_debate degrades to None — never propagates."""
    import app.agent.debate as debate_mod

    r, _, _ = _mk_runner(tmp_path, kind="morning")

    def _boom(*a, **k):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(debate_mod, "run_debate", _boom)
    assert r._run_debate("report") is None


def test_run_triad_attaches_scores_and_persists(tmp_path):
    """Triad results attach onto ideas in place (case-insensitive symbol match)
    and the updated plan persists to the session."""
    r, store, sid = _mk_runner(tmp_path, kind="morning")
    ideas = [{"symbol": "xyz", "side": "long"}]  # lowercase on purpose
    res = r._run_triad(ideas, "report")
    assert isinstance(res, list) and len(res) == 1
    assert ideas[0]["risk_score"] == 5.0
    assert ideas[0]["sizing"] == "half"
    assert ideas[0]["risk_verdict"]
    assert [i["symbol"] for i in store.get(sid)["trade_plan"]] == ["xyz"]


def test_run_triad_failure_returns_none(monkeypatch, tmp_path):
    import app.agent.risk_triad as triad_mod

    r, _, _ = _mk_runner(tmp_path, kind="morning")

    def _boom(*a, **k):
        raise RuntimeError("no provider")

    monkeypatch.setattr(triad_mod, "run_risk_triad", _boom)
    assert r._run_triad([{"symbol": "XYZ"}], "report") is None


# ---------------------------------------------------------------------------
# end-to-end: report sections, plan sync, episode recording
# ---------------------------------------------------------------------------


def test_runner_appends_debate_sections_and_episode(monkeypatch, tmp_path):
    """Morning run end-to-end: ## DEBATE + ## RISK TRIAD land in the stored
    report AND the auto-published plan; ideas carry risk fields; an episode is
    recorded with sizing info. Stores are already tmp-isolated by conftest."""
    import app.agent.runner as runner_mod

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: FakeChat())

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Morning Brief", "objective": "o", "kind": "morning", "symbols": ["XYZ"]})
    res = runner_mod.run_agent(cfg, store, sid)
    assert res["status"] == "done"

    report = store.get(sid)["report"]
    assert "## DEBATE" in report
    assert "**Stance:** mixed" in report
    assert "## RISK TRIAD" in report
    assert "| XYZ | 5.0 | half |" in report

    tp = store.get(sid)["trade_plan"]
    assert tp and tp[0].get("risk_score") == 5.0 and tp[0].get("sizing") == "half"

    episodes = EpisodeStore(path=tmp_path / "episodes.json")
    eps_rows = episodes.for_symbols(["XYZ"])
    assert len(eps_rows) == 1
    ep = eps_rows[0]
    assert str(ep.get("session_id") or "") == sid
    assert ep["ideas"] and ep["ideas"][0]["sizing"] == "half"
    assert store.get(sid).get("episode_id") == ep["id"]

    # published plan carries the enriched report + idea scores too
    ps = PlanStore(root=tmp_path / "plans")
    plans = ps.list()
    assert len(plans) == 1
    pdoc = ps.get(plans[0]["id"])
    assert "## DEBATE" in pdoc["report"]
    assert pdoc["trade_plan"][0].get("risk_score") == 5.0


def test_runner_research_kind_no_debate_but_triad(monkeypatch, tmp_path):
    """Ad-hoc research sessions skip the debate (kind gate) but still get the
    per-idea triad when they produce a trade plan; no episode is recorded."""
    import app.agent.runner as runner_mod

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: FakeChat())
    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Research", "objective": "o", "kind": "research"})
    res = runner_mod.run_agent(cfg, store, sid)
    assert res["status"] == "done"
    stored = store.get(sid)
    assert "## DEBATE" not in stored["report"]
    assert not stored.get("debate")
    assert not stored.get("episode_id")
    # triad is not kind-gated: any session with a parsed trade plan gets scored
    assert "## RISK TRIAD" in stored["report"]
    assert stored["trade_plan"][0].get("risk_score") == 5.0
    # ...but it never leaks into episode memory (brief-kind sessions only)
    assert EpisodeStore(path=tmp_path / "episodes.json").for_symbols(["XYZ"]) == []


def test_debate_failure_still_delivers_brief(monkeypatch, tmp_path):
    """If the debate pass explodes, the morning brief still delivers — just
    without the DEBATE section (degrade-to-no-op contract)."""
    import app.agent.debate as debate_mod
    import app.agent.runner as runner_mod

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: FakeChat())
    monkeypatch.setattr(debate_mod, "run_debate", lambda *a, **k: {"error": "down", "rounds": 0})

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Morning Brief", "objective": "o", "kind": "morning"})
    res = runner_mod.run_agent(cfg, store, sid)
    assert res["status"] == "done"
    report = store.get(sid)["report"]
    assert "TRADE PLAN" in report  # the deliverable survived
    assert "## DEBATE" not in report


# ---------------------------------------------------------------------------
# outcome -> episode link (plans router helper)
# ---------------------------------------------------------------------------


def test_link_outcomes_to_episode_updates_record(tmp_path):
    """The plans-router helper stores realized outcomes on this session's
    debate episode; correct follows the direction-adjusted realized sign."""
    from app.modules.plans.router import link_outcomes_to_episode

    ps = PlanStore(root=tmp_path / "plans")
    created = ps.create(
        title="Brief",
        report="r",
        trade_plan=[{"symbol": "NVDA", "side": "long"}],
        session_id="sess-abc",
    )
    eps = EpisodeStore(path=tmp_path / "episodes.json")
    rec = eps.add(ts=1234.0, kind="debate", symbols=["NVDA"], stance="bullish",
                  session_id="sess-abc")

    outcomes = [
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 3.14},
        {"symbol": "SKIP", "side": "long", "realized_return_pct": None},  # no data
    ]
    assert link_outcomes_to_episode(created["id"], outcomes) is True
    got = eps.for_symbols(["NVDA"])[0]
    assert got["id"] == rec["id"]
    assert got["outcomes"] == [
        {"symbol": "NVDA", "side": "long", "realized_return_pct": 3.14,
         "correct": True, "hit": True}
    ]


def test_link_outcomes_to_episode_guards(tmp_path):
    """Wrong session / missing session_id / empty outcomes -> no update."""
    from app.modules.plans.router import link_outcomes_to_episode

    ps = PlanStore(root=tmp_path / "plans")
    created = ps.create(title="B", report="r", session_id="sess-right")
    eps = EpisodeStore(path=tmp_path / "episodes.json")
    eps.add(ts=1.0, kind="debate", symbols=["TSLA"], session_id="sess-other")

    # episode belongs to another session -> untouched
    assert link_outcomes_to_episode(created["id"], [{"symbol": "TSLA", "realized_return_pct": -2.0}]) is False
    # plan without session link -> no-op
    orphan = ps.create(title="O", report="r")
    assert link_outcomes_to_episode(orphan["id"], [{"symbol": "TSLA", "realized_return_pct": 1.0}]) is False
    assert all(not e.get("outcomes") for e in eps.for_symbols(["TSLA"]))
    # short with POSITIVE direction-adjusted return is a HIT (outcomes.py
    # already flips the sign for shorts, so +return == correct call)
    hit = ps.create(title="S", report="r", session_id="sess-short")
    eps.add(ts=2.0, kind="debate", symbols=["QQQ"], stance="bearish", session_id="sess-short")
    assert link_outcomes_to_episode(hit["id"], [{"symbol": "QQQ", "side": "short", "realized_return_pct": 4.0}]) is True
    row = eps.for_symbols(["QQQ"])[0]["outcomes"][0]
    assert row["correct"] is True


# ---------------------------------------------------------------------------
# morning brief track-record injection
# ---------------------------------------------------------------------------


def test_morning_extra_context_includes_track_record(tmp_path):
    """morning_extra_context surfaces past debate calls when episodes exist."""
    from app.agent.morning import enrich_snapshot, morning_extra_context

    eps = EpisodeStore(path=tmp_path / "episodes.json")
    eps.add(
        ts=time.time(),
        kind="debate",
        symbols=["NVDA"],
        stance="bullish",
        ideas=[{"symbol": "NVDA", "side": "long", "sizing": "half"}],
        session_id="old",
    )
    ctx = morning_extra_context(["NVDA"])
    assert "## Your debate track record" in ctx
    assert "NVDA" in ctx
    assert "(no outcome yet)" in ctx

    # enrich_snapshot appends it to a snapshot string; empty store -> unchanged
    snap = enrich_snapshot("SNAP", ["NVDA"])
    assert snap.startswith("SNAP") and "Your debate track record" in snap
    assert enrich_snapshot("SNAP", ["NOPE"]) == "SNAP"


# ---------------------------------------------------------------------------
# weekly scorecard stats plumbing
# ---------------------------------------------------------------------------


def test_episode_stats_feed_scorecard(tmp_path):
    """EpisodeStore.stats() returns the shape the weekly scorecard formats."""
    eps = EpisodeStore(path=tmp_path / "episodes.json")
    st = eps.stats(days=90)
    assert st == {"n": 0, "hits": 0, "misses": 0, "hit_rate": None}
    eps.add(ts=time.time(), kind="debate", symbols=["A"], session_id="s1")
    rec = eps.for_symbols(["A"])[0]
    eps.update_outcome(rec["id"], [{"symbol": "A", "correct": True, "realized_return_pct": 1.5},
                                   {"symbol": "A", "correct": False, "realized_return_pct": -1.0}])
    st2 = eps.stats(days=90)
    assert (st2["n"], st2["hits"], st2["misses"]) == (2, 1, 1)
    assert st2["hit_rate"] == 0.5
