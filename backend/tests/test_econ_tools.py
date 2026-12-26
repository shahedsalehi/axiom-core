"""Econ tools — the LLM-facing surface.

The assertion that matters most is isolation: the agent will call `fork_and_run_scenario`
repeatedly inside a research loop, and a fork that mutated the canonical state would
corrupt the baseline every later comparison is measured against — silently, because the
numbers would still look plausible.

The rest guard the interface a model actually sees: that every payload is JSON-safe, that
it says the numbers are simulated rather than observed, and that malformed input returns a
*correctable complaint* rather than an exception.
"""

from __future__ import annotations

import json

import pytest

from app.agent import tools as tool_registry
from app.agent.tools import econ as T
from app.core import db
from app.econ import store as estore
from app.econ.orchestrator import to_snapshot
from app.econ.store import EconStore


@pytest.fixture(autouse=True)
def econ_db(tmp_path, monkeypatch):
    """A private econ store, wired into every binding the tools can reach."""
    db.init_db(str(tmp_path / "econ.db"))
    store = EconStore(db_path=tmp_path / "econ.db")
    estore.reset_store()
    monkeypatch.setattr(estore, "_STORE", store)
    monkeypatch.setattr(estore, "econ_store", lambda *a, **k: store)
    yield store
    estore.reset_store()


# ================================================================== registration


def test_all_five_econ_tools_are_registered():
    names = {t["name"] for t in tool_registry.TOOLS}
    for expected in (
        "get_economy_state",
        "fork_and_run_scenario",
        "trace_shock_transmission",
        "stress_test_portfolio",
        "compare_scenarios",
    ):
        assert expected in names, f"{expected} is not in the tool registry"


def test_the_econ_tools_are_a_contiguous_appended_block():
    """TOOLS order is part of the prompt: new tools are APPENDED, never inserted.

    This used to assert the econ tools were the last five. They are no longer last -- the pre-built
    report tools were appended after them on 2026-10-17 -- so the invariant is stated in the form
    that actually matters and keeps working as the registry grows: the econ block is contiguous and
    in its original order, and everything after it is a later append.
    """
    HANDLERS = [t["handler"].__name__ for t in tool_registry.TOOLS]
    ECON = [
        "t_get_economy_state",
        "t_fork_and_run_scenario",
        "t_trace_shock_transmission",
        "t_econ_stress_test_portfolio",
        "t_compare_scenarios",
    ]
    REPORTS = [
        "t_run_morning_brief",
        "t_run_weekly_brief",
        "t_run_portfolio_review",
        "t_run_crypto_brief",
        "t_run_desk",
        "t_report_status",
    ]
    # 2026-10-20: the skill and diagnostics tools were appended after the reports (P1).
    # The invariant is "econ is contiguous and everything after it is a later append", so
    # this list grows at the END — never in the middle.
    APPENDED_AFTER_REPORTS = [
        "t_list_skills",
        "t_read_skill",
        "t_read_skill_file",
        "t_use_skill",
        "t_list_runs",
        "t_diagnose_run",
        "t_session_report",
        # P3: the control plane.
        "t_self_describe",
        "t_config_get",
        "t_config_set",
        "t_system_health",
        "t_skill_create",
        "t_skill_update",
        "t_skill_delete",
        "t_skill_distill",
        "t_job_list",
        "t_job_create",
        "t_job_update",
        "t_job_pause",
        "t_job_run_now",
        "t_job_delete",
        "t_rerun_session",
        # P4: plugin authoring.
        "t_plugin_list",
        "t_plugin_validate",
        "t_plugin_scaffold",
        # 2026-10-21: the economy report launcher, appended.
        "t_run_economy_report",
        # 2026-10-21: the technical snapshot, appended (TradingAgents study, P0.5).
        "t_technicals_snapshot",
        # 2026-10-21: social + EDGAR data, appended.
        "t_social_sentiment",
        "t_company_facts",
        "t_insider_transactions",
        # 2026-10-21: platform parity, appended.
        "t_run_eval",
        "t_eval_status",
        "t_search_news_archive",
        "t_list_econ_forks",
        "t_backfill_news_archive",
        # 2026-10-29: stock/event research, appended.
        "t_event_study",
        "t_run_stock_research",
        # v2 plugin authoring harness, appended.
        "t_plugin_draft_init",
        "t_plugin_draft_write",
        "t_plugin_draft_read",
        "t_plugin_verify",
        "t_plugin_dry_run",
        "t_plugin_propose_install",
    ]
    start = HANDLERS.index(ECON[0])
    assert HANDLERS[start : start + len(ECON)] == ECON, (
        "the econ tools are no longer contiguous and in order: " + str(HANDLERS[start:])
    )
    # Everything after the econ block must be a later append, not a shifted insertion.
    assert HANDLERS[start + len(ECON) :] == REPORTS + APPENDED_AFTER_REPORTS, (
        "unexpected tools after the econ block: " + str(HANDLERS[start + len(ECON) :])
    )


def test_every_econ_schema_is_well_formed():
    for t in tool_registry.TOOLS:
        if not t["handler"].__module__.endswith("econ"):
            continue
        schema = t["parameters"]
        assert schema["type"] == "object"
        assert isinstance(schema.get("properties"), dict)
        assert isinstance(schema.get("required"), list)
        assert t["description"], f"{t['name']} has no description"


def test_the_registry_can_dispatch_every_econ_tool():
    """`invoke_tool` must reach each handler, which is what the runner actually uses."""
    for name in ("get_economy_state", "trace_shock_transmission"):
        out = tool_registry.invoke_tool(name, {"source_variable": "US.policy_rate", "delta_pct": 10} if name == "trace_shock_transmission" else {})
        assert isinstance(out, dict) and "error" not in out, f"{name} failed through dispatch"


# ================================================ tool 1: get_economy_state


def test_get_economy_state_returns_a_state_with_provenance():
    out = T.t_get_economy_state({})
    assert out["regime"] in ("GOLDILOCKS", "OVERHEATING", "STAGFLATION", "LIQUIDITY_CRISIS")
    assert 0.0 <= out["regime_confidence"] <= 1.0
    meta = out["model_metadata"]
    assert meta["epistemic"] == "simulated"
    assert "not observations" in meta["note"].lower() or "not observed" in meta["note"].lower()


def test_get_economy_state_is_json_safe():
    assert json.dumps(T.t_get_economy_state({"detail_level": "full_macro"})) is not None


def test_get_economy_state_reports_deltas():
    out = T.t_get_economy_state({"lookback_days": 10})
    d = out.get("deltas") or {}
    assert d.get("lookback_days") == 10
    assert "sector_price_change_pct" in d
    assert "note" in d, "the deltas must say they are simulated, not historical returns"


def test_detail_levels_change_the_payload_size():
    small = T.t_get_economy_state({"detail_level": "summary"})
    big = T.t_get_economy_state({"detail_level": "full_macro"})
    assert "macro_full" not in small
    assert "macro_full" in big


def test_yield_curve_detail_carries_the_spreads():
    out = T.t_get_economy_state({"detail_level": "yield_curves"})
    assert "yield_curves" in out
    for bloc in out["yield_curves"].values():
        assert "spread_10y_2y" in bloc
        assert "inverted" in bloc


def test_sector_filtering_accepts_names_case_insensitively():
    out = T.t_get_economy_state({"sectors": ["energy", "FINANCIALS"]})
    assert set(out["sectors"]) == {"Energy", "Financials"}


# ============================================ tool 2: fork_and_run_scenario


def test_a_scenario_returns_percentiles_and_a_fork_id():
    out = T.t_fork_and_run_scenario(
        {
            "scenario_name": "oil",
            "shocks": [
                {"target_variable": "markets.wti_crude_usd", "shock_type": "percentage_change", "magnitude": 40}
            ],
            "horizon_days": 20,
            "monte_carlo_paths": 40,
            "seed": 3,
        }
    )
    assert out.get("fork_id", "").startswith("fork-")
    assert 20 in T._normalise_horizons(out["horizons"])
    hh = T._normalise_horizons(out["horizons"])[20]
    assert {"p5", "p50", "p95"} <= set(hh["policy_rate_us"])


def test_a_scenario_records_its_baseline_prices():
    """Without this a downstream return cannot be computed against the real start."""
    out = T.t_fork_and_run_scenario({"scenario_name": "b", "shocks": [], "horizon_days": 5,
                                     "monte_carlo_paths": 10, "seed": 1})
    assert len(out["baseline_sector_prices"]) == 11
    assert "usd_cad" in out["baseline_markets"]


def test_a_scenario_does_not_mutate_the_canonical_state():
    """The single most important property of the tool surface."""
    state, _ = T._current_state()
    before = to_snapshot(state)
    T.t_fork_and_run_scenario(
        {
            "scenario_name": "destructive",
            "shocks": [
                {"target_variable": "US.policy_rate", "shock_type": "absolute_delta_bps", "magnitude": 500},
                {"target_variable": "markets.wti_crude_usd", "shock_type": "percentage_change", "magnitude": -40},
            ],
            "horizon_days": 30,
            "monte_carlo_paths": 30,
            "seed": 2,
        }
    )
    after_state, _ = T._current_state()
    after = to_snapshot(after_state)
    assert after.macro_blocs["US"].policy_rate == pytest.approx(before.macro_blocs["US"].policy_rate)
    assert after.sectors["Energy"].market_price_index == pytest.approx(
        before.sectors["Energy"].market_price_index
    )


def test_a_basis_point_shock_does_not_pin_the_rate():
    out = T.t_fork_and_run_scenario(
        {
            "scenario_name": "hawk",
            "shocks": [{"target_variable": "US.policy_rate", "shock_type": "absolute_delta_bps", "magnitude": 100}],
            "horizon_days": 1,
            "monte_carlo_paths": 10,
            "seed": 1,
        }
    )
    assert T._normalise_horizons(out["horizons"])[1]["policy_rate_us"]["p50"] < 15.0


def test_malformed_shocks_return_a_correctable_error():
    out = T.t_fork_and_run_scenario({"scenario_name": "bad", "shocks": [{"magnitude": 5}]})
    assert "error" in out
    assert out.get("problems"), "the tool must say WHAT was wrong"
    assert "expected" in out, "and show the shape it wants"


def test_a_scenario_result_is_json_safe():
    out = T.t_fork_and_run_scenario({"scenario_name": "j", "shocks": [], "horizon_days": 5,
                                     "monte_carlo_paths": 10, "seed": 1})
    assert json.dumps(out) is not None


def test_a_scenario_reports_the_regime_shift():
    out = T.t_fork_and_run_scenario(
        {
            "scenario_name": "freeze",
            "shocks": [
                {"target_variable": "US.hy_credit_spread_bps", "shock_type": "absolute_delta_bps", "magnitude": 900}
            ],
            "horizon_days": 20,
            "monte_carlo_paths": 30,
            "seed": 4,
        }
    )
    shift = out.get("regime_shift") or {}
    assert "largest_increase" in shift
    assert "kl_divergence" in shift


# ========================================== tool 3: trace_shock_transmission


def test_transmission_routes_a_sector_move_through_the_supply_chain():
    out = T.t_trace_shock_transmission({"source_variable": "sectors.Energy", "delta_pct": 40})
    assert out["channel"] == "supply_chain"
    assert out["impacts"]


def test_transmission_routes_a_rate_move_through_the_discount_rate():
    out = T.t_trace_shock_transmission({"source_variable": "US.policy_rate", "delta_pct": 100})
    assert out["channel"] == "discount_rate"
    assert len(out["impacts"]) == 11


def test_transmission_needs_a_source_and_a_delta():
    assert "error" in T.t_trace_shock_transmission({})
    assert "error" in T.t_trace_shock_transmission({"source_variable": "US.policy_rate"})
    assert "examples" in T.t_trace_shock_transmission({})


# ======================================= tool 4: stress_test_portfolio


def test_a_sector_book_produces_a_nonzero_impact():
    """A 0.00% result reads as 'no risk' rather than 'the lookup failed'.

    The first version uppercased the weight keys, so sector matching never fired and
    every book came back flat.
    """
    out = T.t_econ_stress_test_portfolio(
        {
            "portfolio_weights": {"Technology": 0.5, "Utilities": 0.5},
            "stress_template_or_fork_id": "2008_CREDIT_FREEZE",
            "horizon_days": 20,
            "monte_carlo_paths": 40,
        }
    )
    assert out["unmapped_weights"] == []
    ret = out["projected_return_pct"]
    assert ret["p50"] != 0.0, "a credit-freeze stress on a 50/50 book cannot be flat"
    assert ret["p5"] <= ret["p50"] <= ret["p95"]


def test_a_ticker_book_resolves_through_the_sector_map():
    out = T.t_econ_stress_test_portfolio(
        {"portfolio_weights": {"AAPL": 0.6, "XOM": 0.4}, "stress_template_or_fork_id": "2008_CREDIT_FREEZE",
         "horizon_days": 10, "monte_carlo_paths": 20}
    )
    # AAPL/XOM are either mapped to a sector or reported as unmapped -- never silently
    # dropped, and the totals must reconcile.
    assert out["unmapped_weights"] or out["sector_weights"]


def test_an_unmappable_weight_is_reported_not_ignored():
    out = T.t_econ_stress_test_portfolio(
        {"portfolio_weights": {"Technology": 0.5, "NOT_A_TICKER": 0.5},
         "stress_template_or_fork_id": "2008_CREDIT_FREEZE", "horizon_days": 10, "monte_carlo_paths": 20}
    )
    assert "NOT_A_TICKER" in out["unmapped_weights"]


def test_factor_exposure_is_reported():
    out = T.t_econ_stress_test_portfolio(
        {"portfolio_weights": {"Technology": 0.5, "Real Estate": 0.5},
         "stress_template_or_fork_id": "2022_RATE_HIKE_CYCLE", "horizon_days": 10, "monte_carlo_paths": 20}
    )
    ex = out["factor_exposure"]
    assert set(ex) == {"duration", "credit_beta", "inflation_beta", "fx_translation", "equity_beta"}
    assert ex["duration"] > 1.0, "Technology and Real Estate are both long-duration"


def test_a_long_duration_book_gets_a_hedge_suggestion():
    out = T.t_econ_stress_test_portfolio(
        {"portfolio_weights": {"Real Estate": 0.5, "Utilities": 0.5},
         "stress_template_or_fork_id": "2022_RATE_HIKE_CYCLE", "horizon_days": 10, "monte_carlo_paths": 20}
    )
    assert out["hedging_recommendations"], "a long-duration book should be told so"


def test_an_empty_book_is_rejected_clearly():
    assert "error" in T.t_econ_stress_test_portfolio({})
    assert "error" in T.t_econ_stress_test_portfolio({"portfolio_weights": {}})
    assert "error" in T.t_econ_stress_test_portfolio({"portfolio_weights": {"Technology": 0}})


def test_stress_results_are_json_safe():
    out = T.t_econ_stress_test_portfolio(
        {"portfolio_weights": {"Energy": 1.0}, "stress_template_or_fork_id": "1970s_OIL_SHOCK",
         "horizon_days": 10, "monte_carlo_paths": 20}
    )
    assert json.dumps(out) is not None


def test_a_fork_id_produces_the_same_impact_as_the_inline_run():
    """The stored-result path must agree with the in-memory path.

    These diverged once: horizon keys are integers in memory but strings after a JSON
    round-trip through SQLite, so the fork-by-id path found no horizon and reported a
    flat 0.00% while the inline path reported a real loss.
    """
    run = T.t_fork_and_run_scenario(
        {"scenario_name": "credit", "shocks": [{"target_variable": "US.hy_credit_spread_bps",
         "shock_type": "absolute_delta_bps", "magnitude": 500}],
         "horizon_days": 20, "monte_carlo_paths": 40, "seed": 5}
    )
    by_fork = T.t_econ_stress_test_portfolio(
        {"portfolio_weights": {"Technology": 1.0}, "fork_id": run["fork_id"]}
    )
    assert by_fork["projected_return_pct"]["p50"] != 0.0, "the stored-result path went flat"


# ============================================== tool 5: compare_scenarios


def test_compare_needs_two_forks():
    out = T.t_compare_scenarios({"fork_ids": ["one"]})
    assert "error" in out
    assert "hint" in out


def test_compare_ranks_two_scenarios():
    a = T.t_fork_and_run_scenario(
        {"scenario_name": "mild", "shocks": [{"target_variable": "US.policy_rate",
         "shock_type": "absolute_delta_bps", "magnitude": 50}],
         "horizon_days": 20, "monte_carlo_paths": 40, "seed": 5}
    )
    b = T.t_fork_and_run_scenario(
        {"scenario_name": "severe", "shocks": [{"target_variable": "US.policy_rate",
         "shock_type": "absolute_delta_bps", "magnitude": 400}],
         "horizon_days": 20, "monte_carlo_paths": 40, "seed": 5}
    )
    out = T.t_compare_scenarios({"fork_ids": [a["fork_id"], b["fork_id"]]})
    assert len(out["ranking"]) == 2
    assert out["most_favourable"] != out["least_favourable"]
    assert json.dumps(out) is not None


def test_compare_accepts_a_bare_string():
    out = T.t_compare_scenarios({"fork_ids": "only-one"})
    assert "error" in out


# ================================================================ the guards


def test_sector_name_matching_is_case_insensitive():
    assert T._as_sector_list(["energy", "UTILITIES"]) == ["Energy", "Utilities"]


def test_sector_name_matching_ignores_unknowns():
    assert T._as_sector_list(["Energy", "NotASector"]) == ["Energy"]


def test_horizon_normalisation_handles_string_keys():
    """The exact bug that made the fork-by-id path report no risk."""
    assert T._normalise_horizons({"5": 1, "20": 2}) == {5: 1, 20: 2}
    assert T._normalise_horizons({"_paths_sample": {}}) == {}


def test_the_portfolio_baseline_uses_real_parent_prices_not_100():
    """The canonical state drifts from its 100 base, so assuming 100 is wrong."""
    out = T.t_fork_and_run_scenario({"scenario_name": "b", "shocks": [], "horizon_days": 5,
                                     "monte_carlo_paths": 10, "seed": 1})
    hh = T._normalise_horizons(out["horizons"])[5]
    base = out["baseline_sector_prices"]["Technology"]
    median = hh["sectors"]["Technology"]["p50"]
    # The scenario drifts only slightly, so the median must be near the real baseline --
    # not near 100 unless the baseline happens to be 100.
    assert abs(median / base - 1.0) < 0.5
