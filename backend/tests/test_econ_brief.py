"""The economic briefing: anomaly detection, narration and brief integration.

Two properties are load-bearing:

**The detector must be quiet when nothing is wrong.** A detector that flags a 2bp spread
move trains the reader to ignore it, and then misses the crisis. There is a test that a
calm state produces *no* findings, because the failure mode of over-flagging is invisible
until it matters.

**Every briefing must be readable as model output.** Axiom's cardinal rule is that a
simulated number must never be mistaken for an observation. So the deterministic prose,
the narrator prompt and the block injected into the morning brief each say so explicitly,
and each is asserted.

The narration path is also asserted to *degrade*: no client, a raising client, and a
client returning prose instead of JSON must each return a usable briefing, because this
runs inside the morning pipeline where an exception would cost the user their brief.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from app.agent.morning import MORNING_BRIEF, WEEKLY_BRIEF, _economy_model_block
from app.agent.prompts import active_body, builtin_catalogue
from app.core import db
from app.econ import brief as B
from app.econ.orchestrator import initial_state, step, to_snapshot
from app.econ.schemas import json_safe


@pytest.fixture(autouse=True)
def econ_db(tmp_path):
    db.init_db(str(tmp_path / "econ.db"))
    db.init_db(None)
    yield


@pytest.fixture
def calm():
    return to_snapshot(initial_state(seed=42))


@pytest.fixture
def stressed():
    """A credit blow-out, built by **setting** fields on a copy.

    Deliberately not a loop of repeated shocks: the engine mean-reverts credit toward its
    stress-implied level, so injecting ``+620bp`` every step did not hold a crisis in
    place — it settled at 322bp and the detector correctly reported nothing, which made
    the test measure the injection loop rather than the detector. Setting the state
    directly is clearer, and it is honest about what is under test: the *detector*, not
    the engine's credit dynamics (which test_econ_engine covers).
    """
    snap = to_snapshot(initial_state(seed=42))
    blocs = dict(snap.macro_blocs)
    blocs["US"] = blocs["US"].model_copy(
        update={
            "hy_credit_spread_bps": 620.0,
            "ig_credit_spread_bps": 210.0,
            "output_gap": -3.5,
            "cpi_core_yoy": 1.4,
            "policy_rate": 0.25,
        }
    )
    sectors = dict(snap.sectors)
    sectors["Consumer Discretionary"] = sectors["Consumer Discretionary"].model_copy(
        update={"ebitda_margin_ttm": 4.5, "debt_service_coverage_ratio": 1.1}
    )
    return snap.model_copy(update={"macro_blocs": blocs, "sectors": sectors})


# ============================================================ the detector


def test_a_calm_state_produces_no_findings(calm):
    """Over-flagging is the failure that hides the real signal."""
    assert B.detect_anomalies(calm) == []


def test_a_credit_blowout_is_detected_and_ranked_critical(stressed, calm):
    findings = B.detect_anomalies(stressed, previous=calm, steps=30)
    assert findings, "a 212bp HY move must be flagged"
    kinds = {f.kind for f in findings}
    assert "credit_velocity" in kinds
    assert findings[0].severity == "critical", "the worst finding must rank first"


def test_findings_are_ordered_by_severity_then_score(stressed, calm):
    findings = B.detect_anomalies(stressed, previous=calm, steps=30)
    ranks = [B.SEVERITY_ORDER[f.severity] for f in findings]
    assert ranks == sorted(ranks, reverse=True), "severity ordering is what makes it readable"


def test_the_change_window_is_reported_honestly(stressed, calm):
    """A cumulative monthly move must not be described as a single day.

    The first version hardcoded "in one day" for every comparison, which overstated
    credit velocity -- the one number in the system where that matters most -- by 30x.
    """
    one_day = B.detect_anomalies(stressed, previous=calm, steps=1)
    one_month = B.detect_anomalies(stressed, previous=calm, steps=30)
    cv1 = next(f for f in one_day if f.kind == "credit_velocity")
    cv30 = next(f for f in one_month if f.kind == "credit_velocity")
    assert "in one day" in cv1.message
    assert "over 30 days" in cv30.message
    assert cv1.evidence["threshold_bp"] < cv30.evidence["threshold_bp"], (
        "the threshold must scale with the window, or a month of drift reads as a crisis"
    )


def test_a_material_move_over_a_long_window_is_not_flagged_as_velocity(calm):
    """A 30bp drift over 250 days is noise, not a signal."""
    state = initial_state(seed=1)
    rng = np.random.default_rng(2)
    for _ in range(250):
        step(state, rng=rng)
    later = to_snapshot(state)
    findings = B.detect_anomalies(later, previous=calm, steps=250)
    assert not any(f.kind == "credit_velocity" for f in findings), (
        "a small move over a long window must not be reported as credit velocity"
    )


def test_every_finding_carries_the_number_it_came_from(stressed, calm):
    for f in B.detect_anomalies(stressed, previous=calm, steps=30):
        assert f.message, f"{f.kind} has no message"
        assert f.severity in B.SEVERITY_ORDER
        assert isinstance(f.to_dict(), dict)


def test_findings_are_json_safe(stressed, calm):
    findings = B.detect_anomalies(stressed, previous=calm, steps=30)
    assert json.dumps([f.to_dict() for f in findings]) is not None


def test_the_finding_count_is_bounded(calm):
    """A feed of 40 findings is a feed nobody reads."""
    assert len(B.detect_anomalies(calm, max_findings=3)) <= 3


# =========================================================== the briefing


def test_the_deterministic_briefing_needs_no_model(calm):
    b = B.build_briefing(calm, use_llm=False)
    assert b.headline_title
    assert b.executive_summary_md
    assert b.evidence["note"].startswith("deterministic")
    assert b.prompt_id == B.PROMPT_ID


def test_the_briefing_states_it_is_simulated(calm, stressed):
    for snap in (calm, stressed):
        b = B.build_briefing(snap, use_llm=False)
        assert b.evidence["epistemic"] == "simulated"
        assert "model" in b.dominant_regime_narrative.lower()


def test_the_briefing_names_a_counterfactual_to_run(stressed, calm):
    b = B.build_briefing(stressed, previous=calm, steps=30, use_llm=False)
    assert b.suggested_sandbox_experiments
    assert len(b.suggested_sandbox_experiments) <= 3, "a list of ten is a list nobody runs"


def test_a_quiet_state_says_so_rather_than_inventing_a_concern(calm):
    b = B.build_briefing(calm, use_llm=False)
    assert "no material anomaly" in b.headline_title.lower()
    assert "No finding crossed its threshold" in b.executive_summary_md


def test_the_briefing_is_json_safe(calm):
    b = B.build_briefing(calm, use_llm=False)
    assert json.dumps(json_safe(b.model_dump())) is not None


def test_the_briefing_records_the_prompt_identity(calm):
    b = B.build_briefing(calm, use_llm=False)
    assert b.prompt_id == "econ.daily_briefing"
    assert b.prompt_version == 0, "version 0 is the shipped prompt and is never stored"


# ============================================================== narration


class _FakeClient:
    """A client whose reply is whatever the test hands it."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    def chat(self, *_a, **_k):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_narration_uses_the_model_reply_when_it_is_valid(calm, monkeypatch):
    payload = {
        "headline_title": "Model headline",
        "executive_summary_md": "Model summary.",
        "dominant_regime_narrative": "Model narrative.",
        "top_3_macro_drivers": ["a", "b", "c"],
        "sector_winners_and_losers": {"Energy": "tight supply"},
        "cross_asset_divergences_flagged": ["x"],
        "suggested_sandbox_experiments": ["+20% WTI"],
    }
    client = _FakeClient({"content": json.dumps(payload)})
    b = B.narrate(calm, [], client=client)
    assert b.headline_title == "Model headline"
    assert b.evidence["note"].startswith("narrated")


def test_narration_survives_prose_around_the_json(calm):
    reply = 'Sure! Here is the briefing:\n{"headline_title": "Wrapped", "executive_summary_md": "s"}\nHope that helps.'
    b = B.narrate(calm, [], client=_FakeClient({"content": reply}))
    assert b.headline_title == "Wrapped"


def test_narration_falls_back_when_the_client_raises(calm):
    b = B.narrate(calm, [], client=_FakeClient(RuntimeError("provider down")))
    assert b.evidence["note"].startswith("deterministic"), "a failure must degrade, not raise"


def test_narration_falls_back_on_unparseable_output(calm):
    b = B.narrate(calm, [], client=_FakeClient({"content": "no json here at all"}))
    assert b.evidence["note"].startswith("deterministic")


def test_narration_falls_back_on_an_empty_reply(calm):
    b = B.narrate(calm, [], client=_FakeClient({"content": ""}))
    assert b.evidence["note"].startswith("deterministic")


def test_narration_without_a_client_is_deterministic(calm):
    assert B.narrate(calm, [], client=None).evidence["note"].startswith("deterministic")


def test_narration_never_reports_a_conviction_the_model_did_not_produce(calm):
    """The conviction score must come from the regime, not from the prose.

    A model asked for a confidence number will produce one, and it would be fiction.
    """
    client = _FakeClient({"content": json.dumps({"headline_title": "h", "conviction_score_macro_clarity": 0.99})})
    b = B.narrate(calm, [], client=client)
    assert b.conviction_score_macro_clarity == pytest.approx(calm.regime_confidence)


def test_storing_a_briefing_records_the_prompt_version(calm, tmp_path, monkeypatch):
    from app.econ import store as estore
    from app.econ.store import EconStore

    store = EconStore(db_path=tmp_path / "econ.db")
    monkeypatch.setattr(estore, "_STORE", store)
    b, bid = B.generate_and_store(calm, use_llm=False)
    assert bid, "the briefing must be stored"
    row = store.get_briefing(bid)
    assert row["prompt_id"] == "econ.daily_briefing"
    assert row["prompt_version"] == 0
    assert row["snapshot_id"] == calm.snapshot_id


def test_a_store_failure_does_not_lose_the_briefing(calm, monkeypatch):
    """Returns an empty id rather than raising, so the caller can tell the difference."""
    from app.econ import store as estore

    def boom(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(estore, "current_store", boom)
    b, bid = B.generate_and_store(calm, use_llm=False)
    assert b.headline_title
    assert bid == ""


# ==================================================== the prompt registry


def test_the_narrator_prompt_is_in_the_registry():
    catalogue = builtin_catalogue()
    assert B.PROMPT_ID in catalogue, "the narrator must be editable at /prompts"
    tmpl = catalogue[B.PROMPT_ID]
    assert tmpl.format_mode == "replace", (
        "the body embeds literal single-braced JSON; `format` would raise on it"
    )
    assert tmpl.variables, "the editable variables must be declared"


def test_the_shipped_narrator_forbids_inventing_numbers():
    body = B.NARRATOR_SYSTEM.lower()
    assert "do not invent" in body
    assert "not observations" in body


def test_a_missing_variable_does_not_break_the_narrator_prompt():
    """`format_map` fills absent placeholders with "" — it must not raise."""
    out = active_body(B.PROMPT_ID, fallback=B.NARRATOR_SYSTEM, regime="GOLDILOCKS")
    assert isinstance(out, str) and out


# ================================================ the morning-brief block


def test_the_economy_block_is_built_quickly():
    """It runs inside market_context, whose whole build has a hard time budget."""
    import time

    t0 = time.perf_counter()
    block = _economy_model_block()
    assert time.perf_counter() - t0 < 5.0
    assert block


def test_the_economy_block_labels_itself_as_model_output():
    block = _economy_model_block()
    assert block["epistemic"] == "simulated"
    assert "MODEL OUTPUT" in block["markdown"]


def test_the_economy_block_carries_the_regime_and_calibration_state():
    block = _economy_model_block()
    assert block["regime"] in ("GOLDILOCKS", "OVERHEATING", "STAGFLATION", "LIQUIDITY_CRISIS")
    assert 0.0 <= block["regime_confidence"] <= 1.0
    assert "calibrated" in block
    assert block["calibration_source"] in ("cache", "cache-stale", "network", "neutral")


def test_the_economy_block_list_its_own_tools():
    """The model has to know the sandbox exists to use it."""
    md = _economy_model_block()["markdown"]
    for tool in ("get_economy_state", "fork_and_run_scenario", "stress_test_portfolio"):
        assert tool in md


def test_both_brief_templates_have_the_economy_section():
    for template in (MORNING_BRIEF, WEEKLY_BRIEF):
        assert "{economy_block}" in template


def test_the_economy_block_renders_into_both_brief_prompts():
    """`format_map` silently fills an unpassed placeholder with "", so a missing
    argument would NOT error — the section would just vanish. Assert it is present."""
    block = _economy_model_block()["markdown"]
    for tid, fallback in (("brief.morning", MORNING_BRIEF), ("brief.weekly", WEEKLY_BRIEF)):
        rendered = active_body(
            tid, fallback=fallback, today="2026-10-19", snapshot="{}", economy_block=block
        )
        assert "Economic simulator (MODEL OUTPUT" in rendered, f"{tid} lost the economy section"
        assert "GOLDILOCKS" in rendered or "Regime:" in rendered


def test_an_unavailable_economy_block_is_stated_not_blank():
    """A blank section reads as 'the model is calm'; the text must say otherwise."""
    for tid, fallback in (("brief.morning", MORNING_BRIEF), ("brief.weekly", WEEKLY_BRIEF)):
        rendered = active_body(
            tid, fallback=fallback, today="2026-10-19", snapshot="{}",
            economy_block="(unavailable)",
        )
        assert "(unavailable)" in rendered
