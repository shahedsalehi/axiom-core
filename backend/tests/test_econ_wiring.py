"""Wiring the economic simulator into the debate and the research loop.

The integration rule this file enforces: **an optional context block must never be able to
break the pipeline it is injected into.** Both the debate and the research loop are
user-triggered, expensive and time-bounded, so every assertion here is about degradation
rather than about content:

* the block appears, and appears *identically* in every place it is injected, so a debate
  cannot have the bull and the bear disagreeing about what the model said;
* it says it is simulated, because a plausible-looking number is exactly what gets
  misread as released data;
* it is bounded, because the debate already carries a report, a brief, a trade plan and 14
  tool steps;
* and when the simulator is unavailable, the caller gets an empty string and carries on.

The performance assertion is also a correctness one: `macro_block` must not reach the
network, because an uncached FRED fetch is 75 seconds and would blow the morning
snapshot's hard build timeout.
"""

from __future__ import annotations

import time

import pytest

from app.agent import debate as debate_mod
from app.agent.morning import MORNING_BRIEF, WEEKLY_BRIEF, _economy_model_block
from app.agent.prompts import active_body, builtin_catalogue
from app.core import db
from app.econ import brief as B


@pytest.fixture(autouse=True)
def econ_env(tmp_path, monkeypatch):
    db.init_db(str(tmp_path / "econ.db"))
    db.init_db(None)
    B.reset_block_cache()
    yield
    B.reset_block_cache()


# ============================================================= macro_block


def test_macro_block_is_built_without_a_model_or_the_network():
    calls = {"n": 0}

    def spy(*_a, **_k):
        calls["n"] += 1
        raise AssertionError("macro_block must not reach the network")

    import sys

    monkeypatch_target = "app.data.fred.macro_snapshot"
    mod = sys.modules.get("app.data.fred")
    if mod is not None:
        import unittest.mock as mock

        with mock.patch(monkeypatch_target, spy):
            out = B.macro_block(use_cache=False)
    else:
        out = B.macro_block(use_cache=False)
    assert out, "the block must be produced without a provider"
    assert calls["n"] == 0


def test_macro_block_is_fast_enough_for_a_prompt_pipeline():
    B.reset_block_cache()
    t0 = time.perf_counter()
    B.macro_block(use_cache=False)
    cold = time.perf_counter() - t0
    t0 = time.perf_counter()
    B.macro_block()
    warm = time.perf_counter() - t0
    assert cold < 5.0, f"a cold build took {cold:.2f}s"
    assert warm < 0.01, f"a cached build took {warm:.4f}s"


def test_macro_block_is_cached_and_stable():
    """Every caller in one session must see byte-identical text."""
    first = B.macro_block()
    second = B.macro_block()
    assert first == second
    assert first  # non-empty


def test_macro_block_labels_itself_as_simulated():
    block = B.macro_block()
    assert "MODEL OUTPUT" in block
    assert "not observed data" in block


def test_macro_block_is_bounded():
    """The debate already carries a report, a brief, a plan and 14 steps."""
    block = B.macro_block()
    assert len(block) < 2500, f"the injected block is {len(block)} chars"


def test_macro_block_never_raises(monkeypatch):
    """Returns "" rather than propagating, whatever breaks."""
    def boom(*_a, **_k):
        raise RuntimeError("calibration exploded")

    monkeypatch.setattr("app.econ.calibrate.calibrate_cached", boom)
    assert B.macro_block(use_cache=False) == ""


# ================================================================== debate


def test_the_debate_evidence_carries_the_economy_section():
    section = debate_mod._economy_section()
    assert section
    assert "ECONOMIC MODEL STATE" in section
    assert "not observed data" in section


def test_the_debate_section_is_short():
    # ~1 KB against the multi-thousand-character brief it sits beside.
    assert len(debate_mod._economy_section()) < 2500


def test_all_three_debaters_receive_the_same_economy_text():
    """Bull, bear and manager share one evidence block on purpose.

    Giving each persona its own copy would let them debate *what the model said* rather
    than what to do about it.
    """
    evidence = debate_mod._evidence_block(
        report="A report.",
        brief={"title": "t"},
        steps=[],
        trade_plan=[{"symbol": "AAPL", "side": "long", "entry": 1, "stop": 0.9, "target": 1.2}],
    )
    bull = debate_mod._persona_user(evidence, "", "", "bull", 1)
    bear = debate_mod._persona_user(evidence, "", "", "bear", 1)
    marker = B.macro_block()
    assert marker in bull
    assert marker in bear
    assert marker in debate_mod._manager_user(evidence, {}, {}, "", 1)


def test_a_debate_survives_an_unavailable_simulator(monkeypatch):
    monkeypatch.setattr("app.econ.brief.macro_block", lambda *a, **k: "")
    evidence = debate_mod._evidence_block("r", {}, [], None)
    assert evidence, "the evidence block must still be produced"
    assert "ECONOMIC MODEL STATE" not in evidence, "an empty block must not add a bare heading"


def test_a_debate_survives_the_simulator_raising(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("simulator down")

    monkeypatch.setattr("app.econ.brief.macro_block", boom)
    assert debate_mod._economy_section() == ""


# ================================================ research loop system prompt


def test_the_agent_system_prompt_declares_the_economy_block():
    catalogue = builtin_catalogue()
    assert "economy_block" in catalogue["agent.system"].variables


def test_the_agent_system_prompt_renders_the_economy_block():
    from app.agent.runner import SYSTEM_PROMPT

    text = active_body(
        "agent.system",
        fallback=SYSTEM_PROMPT,
        max_rounds=12,
        today="2026-10-19",
        learnings_block="",
        economy_block="ECON-MARKER",
    )
    assert "ECON-MARKER" in text
    assert "{economy_block}" not in text


def test_the_agent_system_prompt_renders_without_the_economy_block():
    """`format` would raise on a missing placeholder, so the fallback must supply it."""
    from app.agent.runner import SYSTEM_PROMPT

    text = SYSTEM_PROMPT.format(
        max_rounds=12, today="2026-10-19", learnings_block="", economy_block="",
        skills_block="",
    )
    assert text
    assert "{economy_block}" not in text


def test_the_runner_helper_degrades_to_empty(monkeypatch):
    from app.agent.runner import AgentRunner

    def boom(*_a, **_k):
        raise RuntimeError("nope")

    monkeypatch.setattr("app.econ.brief.macro_block", boom)
    assert AgentRunner._economy_block() == ""


def test_the_runner_helper_returns_the_shared_block():
    from app.agent.runner import AgentRunner

    assert AgentRunner._economy_block() == B.macro_block()


# ==================================================== one block, four callers


def test_the_morning_brief_and_the_debate_receive_identical_text():
    """Four call sites, one builder — otherwise the summaries drift apart.

    This is the reason `macro_block` exists rather than each site building its own
    summary: a reader comparing the morning brief with a debate held the same day should
    not find two different accounts of the model's state.
    """
    morning = _economy_model_block()["markdown"]
    assert morning == B.macro_block()
    assert B.macro_block() in debate_mod._economy_section()


def test_both_brief_templates_render_the_shared_block():
    block = B.macro_block()
    for tid, fallback in (("brief.morning", MORNING_BRIEF), ("brief.weekly", WEEKLY_BRIEF)):
        rendered = active_body(
            tid, fallback=fallback, today="2026-10-19", snapshot="{}", economy_block=block
        )
        assert "MODEL OUTPUT" in rendered
        assert block in rendered


# ================================================== export / audit provenance


def test_the_bundle_carries_forks_and_briefings(tmp_path, monkeypatch):
    """A reviewer must be able to reconstruct what the desk was reasoning from.

    A fork is a counterfactual that can move a position and a briefing is prose that can
    move a position, so the bundle has to show the shocks, the seed, the parent snapshot
    and the exact prompt version — not only what the model said.
    """
    import json
    import zipfile

    monkeypatch.setenv("AXIOM_EXPORT_DIR", str(tmp_path / "exports"))
    from app.audit import exporter
    from app.econ import store as estore
    from app.econ.store import EconStore

    store = EconStore(db_path=tmp_path / "econ.db")
    monkeypatch.setattr(estore, "_STORE", store)
    monkeypatch.setattr(estore, "econ_store", lambda *a, **k: store)

    store.record_fork(
        fork_id="fork-export-1",
        parent_snapshot_id="econ-parent",
        shocks=[{"target_variable": "US.policy_rate", "magnitude": 200.0}],
        result={"horizons": {"20": {"policy_rate_us": {"p50": 6.0}}}},
        label="exported scenario",
        seed=11,
        horizon_days=20,
        n_paths=100,
        model_version="econsim-1.0.0",
    )
    from datetime import date as _date

    from app.econ.schemas import DailyMacroBriefing

    store.save_briefing(
        DailyMacroBriefing(
            sim_date=_date(2026, 10, 20),
            headline_title="exported briefing",
            executive_summary_md="text",
            dominant_regime_narrative="n",
            conviction_score_macro_clarity=0.6,
            prompt_id="econ.daily_briefing",
            prompt_version=4,
        ),
        snapshot_id="econ-parent",
        regime="GOLDILOCKS",
    )

    out = exporter.build_bundle(scope="all")
    path = out.get("path")
    assert path, "the bundle was not written"
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        assert "econ_forks.json" in names
        assert "econ_briefings.json" in names
        manifest = json.loads(z.read("manifest.json"))
        assert manifest["counts"]["econ_forks"] >= 1
        assert manifest["counts"]["econ_briefings"] >= 1
        forks = json.loads(z.read("econ_forks.json"))
        assert forks and forks[0]["fork_id"] == "fork-export-1"
        assert forks[0]["seed"] == 11
        assert forks[0]["shocks"], "the shocks must be in the bundle"
        assert forks[0]["result"], "the full result must be in the bundle"
        briefs = json.loads(z.read("econ_briefings.json"))
        assert briefs and briefs[0]["prompt_version"] == 4, (
            "the exact prompt version is what makes a briefing reproducible"
        )


def test_the_econ_appendix_is_fail_soft(monkeypatch):
    """A missing simulator appendix must not cost the reviewer the whole bundle."""
    from app.audit import exporter

    def boom(*_a, **_k):
        raise RuntimeError("econ store unavailable")

    monkeypatch.setattr("app.econ.store.current_store", boom)
    forks, briefings = exporter._bundle_econ("all", [])
    assert forks == [] and briefings == []


def test_the_econ_appendix_is_bounded(monkeypatch):
    """A research loop can generate hundreds of forks; an unbounded bundle is unusable."""
    from app.audit import exporter

    captured: dict[str, int] = {}

    class _Fake:
        def list_forks(self, limit=50, session_id=""):
            captured["fork_limit"] = limit
            return []

        def list_briefings(self, limit=50):
            captured["brief_limit"] = limit
            return []

        def get_fork(self, _fid):
            return None

        def get_briefing(self, _bid):
            return None

    monkeypatch.setattr("app.econ.store.current_store", lambda: _Fake())
    exporter._bundle_econ("all", [])
    assert captured["fork_limit"] <= 500
    assert captured["brief_limit"] <= 200
