"""The investigative economy report: a bounded agent loop over the econ tools.

This is the only place in the simulator where a model chooses its own actions, so the
tests are about the loop's *boundaries* rather than its prose:

* it stops. A round cap and a per-round call cap, because a user is waiting on a button.
* it degrades. No provider, a provider that returns prose, a provider that raises, a tool
  that fails, and a budget exhausted with no report each produce a usable outcome or a
  clear error — never an exception and never a silent empty string.
* it shows its working. Every tool call is in the trace, because a report whose evidence
  is invisible is a claim, not a finding.
* it is honest. The prompt forbids presenting simulated levels as observed data, the
  trace is returned alongside the prose, and the payload says so.
"""

from __future__ import annotations

import json

import pytest

from app.core import db
from app.econ import report as R
from app.econ import store as estore
from app.econ.store import EconStore


@pytest.fixture(autouse=True)
def econ_env(tmp_path, monkeypatch):
    db.init_db(str(tmp_path / "econ.db"))
    db.init_db(None)
    store = EconStore(db_path=tmp_path / "econ.db")
    estore.reset_store()
    monkeypatch.setattr(estore, "_STORE", store)
    monkeypatch.setattr(estore, "econ_store", lambda *a, **k: store)
    yield store
    estore.reset_store()


class Scripted:
    """A client that returns a queue of replies and records what it was asked."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[dict] = []

    def chat(self, messages, tools=None):
        self.calls.append({"n_messages": len(messages), "n_tools": len(tools or [])})
        if not self.replies:
            return {"content": "{}"}
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return {"content": reply, "id": f"call-{len(self.calls)}"}


def _state_call() -> str:
    return json.dumps({"tool_calls": [{"name": "get_economy_state", "args": {}}]})


# ================================================================== the loop


def test_the_loop_calls_tools_then_writes_the_report():
    client = Scripted(
        [
            _state_call(),
            json.dumps({"title": "Credit is the risk", "report": "# Credit is the risk\n\nBody."}),
        ]
    )
    res = R.generate_report(client=client)
    assert res.ok
    assert res.title == "Credit is the risk"
    assert "# Credit is the risk" in res.report_md
    assert [t["tool"] for t in res.tool_calls] == ["get_economy_state"]
    assert res.stopped_reason == "report_written"
    assert res.rounds == 2


def test_the_loop_offers_the_tools_to_the_model():
    client = Scripted([json.dumps({"title": "t", "report": "# t"})])
    R.generate_report(client=client)
    assert client.calls[0]["n_tools"] == len(R.REPORT_TOOLS)


def test_the_loop_feeds_tool_results_back():
    """The model must see the results, or it is writing from nothing."""
    client = Scripted(
        [_state_call(), json.dumps({"title": "t", "report": "# t\n\nok"})]
    )
    R.generate_report(client=client)
    assert client.calls[1]["n_messages"] > client.calls[0]["n_messages"]


def test_every_tool_call_is_recorded_in_the_trace():
    client = Scripted(
        [
            _state_call(),
            json.dumps(
                {
                    "tool_calls": [
                        {"name": "trace_shock_transmission", "args": {"source_variable": "sectors.Energy", "delta_pct": 30}}
                    ]
                }
            ),
            json.dumps({"title": "t", "report": "# t"}),
        ]
    )
    res = R.generate_report(client=client)
    tools = [t["tool"] for t in res.tool_calls]
    assert tools == ["get_economy_state", "trace_shock_transmission"]
    assert all("summary" in t and "round" in t for t in res.tool_calls)
    assert all(t["ok"] for t in res.tool_calls)


def test_the_report_is_bounded_by_max_rounds():
    client = Scripted([_state_call()] * 20)
    res = R.generate_report(client=client, max_rounds=2)
    assert res.rounds <= 2
    assert not res.ok
    assert res.stopped_reason == "round_budget_exhausted"
    assert "without writing a report" in res.error


def test_max_rounds_is_hard_capped():
    """A caller asking for 50 rounds gets the cap: a user is waiting on a button."""
    client = Scripted([_state_call()] * 50)
    res = R.generate_report(client=client, max_rounds=50)
    assert res.rounds <= R.MAX_ROUNDS


def test_calls_per_round_are_capped():
    client = Scripted(
        [
            json.dumps(
                {"tool_calls": [{"name": "get_economy_state", "args": {}} for _ in range(10)]}
            ),
            json.dumps({"title": "t", "report": "# t"}),
        ]
    )
    res = R.generate_report(client=client)
    per_round = [t for t in res.tool_calls if t["round"] == 1]
    assert len(per_round) <= R.MAX_CALLS_PER_ROUND


def test_only_the_econ_tools_are_available():
    """The report must not be able to reach the broker or the filesystem."""
    assert set(R.REPORT_TOOLS) == {
        "get_economy_state",
        "fork_and_run_scenario",
        "trace_shock_transmission",
        "stress_test_portfolio",
        "compare_scenarios",
    }
    out = R._invoke("place_order", {"symbol": "AAPL"})
    assert "error" in out


# ============================================================ degradation


def test_no_provider_is_a_clear_error_not_an_empty_report():
    res = R.generate_report(client=None)
    assert not res.ok
    assert res.stopped_reason == "no_provider"
    assert "provider" in res.error.lower()


def test_a_raising_provider_is_caught():
    client = Scripted([RuntimeError("provider exploded")])
    res = R.generate_report(client=client)
    assert not res.ok
    assert res.stopped_reason == "llm_error"
    assert "provider exploded" in res.error


def test_a_long_prose_reply_is_treated_as_the_report():
    """Models often just write the report. Retrying for JSON would burn the whole budget."""
    client = Scripted(["# My report\n\n" + "Sentence. " * 80])
    res = R.generate_report(client=client)
    assert res.ok
    assert "My report" in res.report_md
    assert res.rounds == 1


def test_a_short_unusable_reply_stops_with_a_reason():
    client = Scripted(["nope"])
    res = R.generate_report(client=client)
    assert not res.ok
    assert res.stopped_reason == "no_progress"
    assert "tool calls or a report" in res.error


def test_a_failing_tool_does_not_abort_the_loop():
    client = Scripted(
        [
            json.dumps({"tool_calls": [{"name": "fork_and_run_scenario", "args": {"scenario_name": "bad"}}]}),
            json.dumps({"title": "t", "report": "# t\n\nRecovered."}),
        ]
    )
    res = R.generate_report(client=client)
    assert res.ok, "a tool error is a fact for the model, not a fatal condition"


def test_an_empty_reply_queue_terminates():
    res = R.generate_report(client=Scripted([]))
    assert not res.ok
    assert res.rounds <= R.MAX_ROUNDS


def test_the_report_payload_is_json_safe():
    client = Scripted([json.dumps({"title": "t", "report": "# t\n\nbody"})])
    res = R.generate_report(client=client)
    assert json.dumps(res.to_dict()) is not None
    assert res.to_dict()["model_metadata"]["epistemic"] == "simulated"


# ==================================================== the tool-call budget


def test_the_default_tool_call_budget_is_thirty():
    assert R.DEFAULT_MAX_TOOL_CALLS == 30


def test_the_budget_is_reported_on_the_result():
    client = Scripted([_state_call(), json.dumps({"title": "t", "report": "# t"})])
    res = R.generate_report(client=client, max_tool_calls=7)
    assert res.tool_call_budget == 7
    assert res.to_dict()["tool_call_budget"] == 7


def test_the_loop_stops_calling_tools_once_the_budget_is_spent():
    """The user asked for a limit in TOOL CALLS, not rounds.

    Rounds and calls are different quantities -- the loop allows up to 3 calls per round -- so a
    round cap silently means something else. This asserts the CALL count is what is enforced.
    """
    client = Scripted([_state_call()] * 40)
    res = R.generate_report(client=client, max_tool_calls=4, max_rounds=10)
    assert len(res.tool_calls) <= 4 + R.MAX_CALLS_PER_ROUND, (
        f"the budget was exceeded: {len(res.tool_calls)} calls for a budget of 4"
    )
    assert not res.ok
    assert res.stopped_reason == "tool_budget_exhausted"


def test_the_budget_error_tells_the_user_where_to_change_it():
    client = Scripted([_state_call()] * 40)
    res = R.generate_report(client=client, max_tool_calls=2, max_rounds=10)
    assert "Settings" in res.error, "the error must say where to raise the limit"


def test_a_spent_budget_still_allows_a_report_to_be_written():
    """'Stop calling tools' alone can leave a model with nothing to say.

    After the budget is spent the loop grants a short window, so the report is written from the
    evidence already gathered rather than the run ending empty.
    """
    calls = [_state_call()] * 4
    client = Scripted(calls + [json.dumps({"title": "late", "report": "# late\n\nWritten anyway."})])
    res = R.generate_report(client=client, max_tool_calls=2, max_rounds=8)
    assert res.ok
    assert res.title == "late"
    assert len(res.tool_calls) >= 2


def test_a_generous_budget_lets_the_report_run_on():
    client = Scripted([_state_call()] * 5 + [json.dumps({"title": "t", "report": "# t\n\nDone."})])
    res = R.generate_report(client=client, max_tool_calls=30, max_rounds=10)
    assert res.ok
    assert len(res.tool_calls) == 5


def test_the_budget_warns_before_it_runs_out():
    """The model must be told, or it is cut off mid-investigation with nothing written."""
    client = Scripted([_state_call()] * 3 + [json.dumps({"title": "t", "report": "# t"})])
    R.generate_report(client=client, max_tool_calls=4, max_rounds=10)
    assert len(client.calls) >= 2, "the loop should have fed the budget back"


def test_the_settings_field_is_clamped_not_trusted():
    """A typo in a number field must not let a report run for an hour."""
    import pathlib as _pathlib
    import tempfile

    from app.agent.config import AgentConfig

    cfg = AgentConfig(path=_pathlib.Path(tempfile.mkdtemp()) / "agent.json")
    assert cfg.econ_report_max_tool_calls() == 30, "the default is 30"
    cfg.update({"econ_report_max_tool_calls": 99999})
    assert cfg.econ_report_max_tool_calls() <= 200
    cfg.update({"econ_report_max_tool_calls": 0})
    assert cfg.econ_report_max_tool_calls() >= 1
    cfg.update({"econ_report_max_tool_calls": "not a number"})
    assert cfg.econ_report_max_tool_calls() == 30, "a bad value falls back to the default"


# ============================================================ parse_step


def test_parse_step_reads_a_tool_calls_object():
    out = R.parse_step(json.dumps({"tool_calls": [{"name": "get_economy_state", "args": {}}]}))
    assert out["calls"][0]["name"] == "get_economy_state"


def test_parse_step_reads_the_single_tool_form():
    out = R.parse_step(json.dumps({"tool": {"name": "get_economy_state", "args": {}}}))
    assert out["calls"][0]["name"] == "get_economy_state"


def test_parse_step_reads_a_fenced_json_block():
    out = R.parse_step('```json\n{"tool_calls": [{"name": "get_economy_state"}]}\n```')
    assert out["calls"][0]["name"] == "get_economy_state"


def test_parse_step_reads_json_wrapped_in_prose():
    out = R.parse_step('Sure, here you go:\n{"report": "the report"}\nHope that helps.')
    assert out["report"] == "the report"


def test_parse_step_accepts_the_final_report_alias():
    out = R.parse_step(json.dumps({"final_report": "text"}))
    assert out["report"] == "text"


def test_parse_step_rejects_short_junk():
    assert R.parse_step("nope") == {}
    assert R.parse_step("") == {}


def test_parse_step_treats_long_prose_as_a_report():
    assert R.parse_step("x" * 600).get("report")


def test_parse_step_survives_malformed_json():
    assert R.parse_step('{"tool_calls": [oops}') == {}


# ======================================================= the prompt


def test_the_report_prompt_is_registered_and_editable():
    from app.agent.prompts import builtin_catalogue

    cat = builtin_catalogue()
    assert R.PROMPT_ID in cat, "the report prompt must be editable at /prompts"
    assert set(cat[R.PROMPT_ID].variables) == {"today", "max_rounds", "portfolio_note", "focus"}
    assert cat[R.PROMPT_ID].body, "the prompt must carry a body"


def test_the_report_prompt_renders_its_variables():
    from app.agent.prompts import active_body
    from app.econ.brief import REPORT_SYSTEM

    body = active_body(
        R.PROMPT_ID,
        fallback=REPORT_SYSTEM,
        today="2026-10-20",
        max_rounds=6,
        portfolio_note="(none)",
        focus="energy",
    )
    assert "2026-10-20" in body and "energy" in body
    assert "{today}" not in body
    # `format` mode collapses the doubled braces, leaving JSON the model can copy.
    assert '"tool_calls"' in body
    assert "{{" not in body


def test_the_report_prompt_forbids_presenting_simulation_as_data():
    from app.econ.brief import REPORT_SYSTEM

    body = REPORT_SYSTEM.lower()
    assert "never write" in body
    assert "simulation" in body
    # The exact instruction that stops a model filling a gap with a plausible number.
    assert "do not" in body and "invent" in body


def test_the_report_prompt_requires_us_and_canada():
    from app.econ.brief import REPORT_SYSTEM

    assert "canada" in REPORT_SYSTEM.lower()


def test_the_report_prompt_explains_the_shock_units():
    """`absolute_delta_bps` meaning basis points was a real bug once; the prompt says so."""
    from app.econ.brief import REPORT_SYSTEM

    assert "absolute_delta_bps" in REPORT_SYSTEM
    assert "+200bp" in REPORT_SYSTEM or "200 means" in REPORT_SYSTEM


# ====================================================== prompt vs briefing


def test_the_report_prompt_and_the_briefing_prompt_are_distinct():
    """They answer different questions: one narrates, one investigates."""
    from app.agent.prompts import builtin_catalogue

    cat = builtin_catalogue()
    assert "econ.daily_briefing" in cat
    assert "econ.research_report" in cat
    assert cat["econ.daily_briefing"].body != cat["econ.research_report"].body


# =========================================== filing the report on the research page


def _result(**over):
    base = dict(
        report_md="# Credit is the risk\n\nThe model places HY at 380bp.",
        title="Credit is the risk",
        rounds=3,
        elapsed_ms=1500.0,
        prompt_id=R.PROMPT_ID,
        prompt_version=2,
        tool_calls=[
            {"round": 1, "tool": "get_economy_state", "args": {}, "ok": True, "summary": "regime GOLDILOCKS"},
            {"round": 2, "tool": "fork_and_run_scenario", "args": {}, "ok": True, "summary": "fork x"},
        ],
        call_ids=["c1", "c2"],
    )
    base.update(over)
    return R.ReportResult(**base)


def test_a_report_is_filed_as_an_agent_session():
    """The research page lists sessions, so a report has to be one to appear there."""
    from app.agent.store import session_store

    sid = R.store_as_session(_result(), focus="credit")
    assert sid, "the report must be filed"
    assert any(s["id"] == sid for s in session_store().list())


def test_the_session_is_readable_by_both_list_and_get():
    """list() reads the brief mirror; get() rebuilds from columns and does not.

    Without writing the title as a session field too, the list row was titled and the
    detail pane was blank — two views of the same record disagreeing.
    """
    from app.agent.store import session_store

    sid = R.store_as_session(_result())
    detail = session_store().get(sid)
    row = next(s for s in session_store().list() if s["id"] == sid)
    assert detail["title"] == row["title"]
    assert detail["title"].startswith("Economy: ")
    assert detail["report"], "the report body must be readable in the detail pane"
    assert row["report_preview"], "and previewed in the list"


def test_the_tool_transcript_becomes_the_session_events():
    """The research page renders events as the session's working.

    Filing the tool calls there puts the investigation beside the conclusions, so a reader
    can see which scenario drove which claim without re-running anything.
    """
    from app.agent.store import session_store

    sid = R.store_as_session(_result())
    events = session_store().get(sid).get("events") or []
    kinds = [e.get("type") for e in events]
    assert "assistant" in kinds and "tool" in kinds
    tools = [e for e in events if e.get("type") == "tool"]
    assert len(tools) == 2
    assert "get_economy_state" in tools[0]["message"]


def test_the_session_is_complete_not_queued():
    """There is no run to wait on, so filing it queued would show a permanent spinner."""
    from app.agent.store import session_store

    sid = R.store_as_session(_result())
    assert session_store().get(sid)["status"] == "complete"
    assert session_store().list()[0]["status"] != "running"


def test_the_session_carries_the_prompt_provenance():
    from app.agent.store import session_store

    sid = R.store_as_session(_result())
    econ = session_store().get(sid).get("econ") or {}
    assert econ.get("prompt_id") == R.PROMPT_ID
    assert econ.get("prompt_version") == 2
    assert econ.get("tool_calls") == 2


def test_filing_is_skipped_without_a_report():
    assert R.store_as_session(_result(report_md="")) == ""


def test_filing_never_raises(monkeypatch):
    """Storage is useful, never load-bearing: a failure must not lose the report."""

    def boom(*_a, **_k):
        raise RuntimeError("session store unavailable")

    monkeypatch.setattr("app.agent.store.session_store", boom)
    assert R.store_as_session(_result()) == ""


def test_the_session_kind_is_distinct_from_research_and_brief():
    assert R.SESSION_KIND == "economy"
    from app.agent.store import session_store

    store = session_store()
    sid = R.store_as_session(_result())
    assert store.get(sid)["kind"] == "economy"
