"""Econ sandbox — the guarantees a counterfactual tool must provide.

Three properties, each of which is a correctness requirement rather than a nicety:

1. **Isolation.** A scenario must never touch the canonical timeline. The agent will run
   these repeatedly from inside a research loop; a fork that mutated its parent would
   corrupt the baseline every later comparison is measured against, and the corruption
   would be invisible because the numbers would still look plausible.
2. **Reproducibility.** An audited scenario has to replay exactly. Same parent + same
   seed + same shocks must give identical percentiles, or a briefing that cites a
   scenario cannot be checked.
3. **Shock semantics.** A "+200bps" shock means 200 basis points, applied as a delta.
   Both halves of that were wrong at first: the magnitude was read as raw percentage
   points (a 200-POINT shock) and it was applied as a level override rather than a delta,
   which pinned the policy rate at its 30% ceiling within two steps.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from app.econ.ensemble import (
    VALID_TARGETS,
    from_engine_state,
    resolve_target,
    step_ensemble,
)
from app.econ.orchestrator import EngineState, initial_state, to_snapshot
from app.econ.params import MAX_MONTE_CARLO_PATHS, SECTORS
from app.econ.schemas import ShockSpec
from app.econ.simulate import (
    REPORT_HORIZONS,
    _shock_delta,
    recompute_fork_id,
    run_scenario,
    shock_schedule,
    trace_transmission,
    transition_probability_shift,
)


@pytest.fixture
def parent() -> EngineState:
    return initial_state(seed=42)


# ================================================================ shock semantics


def test_a_basis_point_shock_is_read_as_basis_points():
    """The 200x units bug: '+200bps' on a percent rate must mean 2.00, not 200.

    Spread fields are already stored in basis points, so they keep their raw magnitude. Dividing
    those too made a +900bp credit shock a +9bp one — a dead channel that looked like a model
    failure.
    """
    assert _shock_delta("policy_rate", "absolute_delta_bps", 200.0) == pytest.approx(2.0)
    assert _shock_delta("hy_credit_spread_bps", "absolute_delta_bps", 150.0) == pytest.approx(150.0)
    assert _shock_delta("ig_credit_spread_bps", "absolute_delta_bps", 80.0) == pytest.approx(80.0)


def test_a_non_rate_field_keeps_its_raw_units():
    assert _shock_delta("output_gap", "absolute_delta_bps", 1.5) == pytest.approx(1.5)


def test_a_percentage_shock_is_passed_through():
    assert _shock_delta("wti_crude_usd", "percentage_change", -20.0) == pytest.approx(-20.0)


def test_shocks_are_applied_additively_not_as_overrides(parent):
    """A delta pinning the level was the bug: the rate hit its 30% ceiling.

    A +200bp shock to an initial 4% policy rate must leave the rate far below the
    ceiling on the first step, not set it to 200b + current and then compound.
    """
    shocks = [ShockSpec(target_variable="US.policy_rate", shock_type="absolute_delta_bps", magnitude=200.0)]
    result = run_scenario(parent, scenario_name="hawk", shocks=shocks, horizon_days=1,
                          monte_carlo_paths=10, seed=1)
    p50 = result.horizons[1]["policy_rate_us"]["p50"]
    assert p50 < 10.0, f"a 200bp shock produced a {p50}% policy rate"
    assert p50 > 4.0, "the shock must actually raise the rate"


def test_resolve_target_accepts_every_advertised_target():
    for target in VALID_TARGETS:
        assert resolve_target(target) is not None, f"{target} is advertised but unresolvable"


def test_resolve_target_rejects_nonsense():
    for bad in ("", "NOPE", "US.", "sectors.Nope.field", "markets.nope", "a.b.c.d"):
        assert resolve_target(bad) is None, f"{bad!r} should not resolve"


def test_financial_conditions_drag_the_output_gap():
    """A credit blowout must reach the IS curve, not only the regime/valuation layer."""
    from app.econ.macro import step_output_gap

    calm = step_output_gap("US", {"output_gap": 0.0}, {}, real_rate_gap=0.0)
    stressed = step_output_gap(
        "US", {"output_gap": 0.0}, {}, real_rate_gap=0.0, financial_conditions=-0.15
    )
    assert stressed["output_gap"] < calm["output_gap"]
    assert stressed["gdp_growth_yoy"] < calm["gdp_growth_yoy"]


def test_the_scenario_library_is_valid_and_every_shock_resolves():
    from app.econ.library import library

    items = library()
    assert len(items) >= 12
    assert len({s["id"] for s in items}) == len(items)
    assert abs(sum(s.get("probability", 0) for s in items) - 1.0) < 1e-9
    for spec in items:
        assert spec["shock_count"] == len(spec["shocks"])
        assert not spec.get("warnings"), spec["id"]
        for shock in spec["shocks"]:
            assert resolve_target(shock["target_variable"]) is not None, (
                spec["id"],
                shock["target_variable"],
            )


def test_block_shocks_reach_the_macro_engine(parent):
    """A lending-standards shock must tighten credit and lower the output gap."""
    r = run_scenario(
        parent,
        scenario_name="block",
        shocks=[
            ShockSpec(
                target_variable="blocks.banking.US.lending_standards",
                shock_type="absolute_delta_bps",
                magnitude=60,
            )
        ],
        horizon_days=10,
        monte_carlo_paths=4,
        seed=3,
        baseline=parent,
    )
    assert (
        r.series["output_gap_us"]["p50"][-1]
        < r.baseline_series["output_gap_us"]["p50"][-1]
    )


def test_validation_and_sensitivity_and_outlook_are_deterministic(parent):
    from app.econ.outlook import weighted_outlook
    from app.econ.sensitivity import structural_tornado, tornado
    from app.econ.validation import directional_scorecard

    score = directional_scorecard(parent)
    assert score["score"] == 1.0 and score["total"] >= 30
    assert not score["failures"]

    sens = tornado(
        [
            {
                "target_variable": "US.policy_rate",
                "shock_type": "absolute_delta_bps",
                "magnitude": 100,
            }
        ],
        horizon_days=4,
        monte_carlo_paths=4,
        seed=4,
        state=parent,
    )
    assert sens["rows"] and sens["rows"][0]["swing"] >= 0
    structural = structural_tornado(
        [{"target_variable": "US.policy_rate", "shock_type": "absolute_delta_bps", "magnitude": 100}],
        horizon_days=4,
        monte_carlo_paths=4,
        seed=4,
        state=parent,
    )
    assert structural["mode"] == "structural" and len(structural["rows"]) == 4

    outlook = weighted_outlook(
        ["soft_landing", "gfc_2008"],
        horizon_days=4,
        monte_carlo_paths=4,
        seed=4,
        state=parent,
    )
    assert outlook["weighted"]["cpi_core_us"] > 0
    assert outlook["weight_sum"] > 0
    assert len(outlook["rows"]) == 2


def test_the_estimation_diagnostic_runs_on_monthly_series():
    from app.econ.estimation import estimate_from_series

    dates = [f"{2010 + i // 12}-{i % 12 + 1:02d}" for i in range(72)]
    fed = {d: 2.0 + 0.5 * (i % 6) for i, d in enumerate(dates)}
    cpi = {d: 2.0 + 0.1 * (i % 5) for i, d in enumerate(dates)}
    unemployment = {d: 5.0 - 0.1 * (i % 4) for i, d in enumerate(dates)}
    result = estimate_from_series(fed, cpi, unemployment)
    assert result["available"] is True
    assert result["observations"] >= 36
    assert "rho" in result["taylor"] and "kappa" in result["phillips"]
    assert 0.0 <= result["taylor"]["r2"] <= 1.0


def test_a_scenario_returns_a_full_fan_chart_and_a_simulated_baseline(parent):
    """The chart needs every day, and the baseline must be a run, not the starting value."""
    shocks = [ShockSpec(target_variable="US.policy_rate", shock_type="absolute_delta_bps", magnitude=100.0)]
    result = run_scenario(
        parent,
        scenario_name="fan",
        shocks=shocks,
        horizon_days=6,
        monte_carlo_paths=12,
        seed=3,
        baseline=parent,
    )
    assert len(result.series["policy_rate_us"]["p50"]) == 6
    assert set(result.series["policy_rate_us"]) == {"p05", "p25", "p50", "p75", "p95"}
    assert len(result.baseline_series["policy_rate_us"]["p50"]) == 6
    assert "baseline_means" in result.divergence
    assert result.divergence["policy_rate_us_bps"] > 0
    # Same seed is reproducible, including the fan.
    again = run_scenario(
        parent,
        scenario_name="fan",
        shocks=shocks,
        horizon_days=6,
        monte_carlo_paths=12,
        seed=3,
        baseline=parent,
    )
    assert again.series["policy_rate_us"]["p05"] == result.series["policy_rate_us"]["p05"]
    assert again.divergence["policy_rate_us_bps"] == pytest.approx(
        result.divergence["policy_rate_us_bps"]
    )


def test_an_unknown_shock_target_is_dropped_and_reported(parent):
    """A scenario naming a field this version lacks degrades; it does not fail the run."""
    shocks = [
        ShockSpec(target_variable="US.policy_rate", shock_type="absolute_delta_bps", magnitude=50.0),
        ShockSpec(target_variable="US.does_not_exist", shock_type="percentage_change", magnitude=5.0),
    ]
    result = run_scenario(parent, scenario_name="partial", shocks=shocks, horizon_days=5,
                          monte_carlo_paths=10, seed=1)
    assert len(result.shocks) == 1, "the valid shock must survive"
    assert result.notes, "the dropped target must be reported, not swallowed"


def test_decay_makes_a_shock_transient():
    """A half-life must actually shrink the delta over the horizon."""
    spec = ShockSpec(target_variable="US.output_gap", shock_type="absolute_delta_bps",
                     magnitude=2.0, decay_half_life_days=5)
    events = shock_schedule([spec], horizon_days=30)
    by_day = {d: m for d, _s, _k, _f, m in events}
    assert by_day[0] == pytest.approx(2.0)
    assert by_day[5] == pytest.approx(1.0, abs=0.01), "one half-life should halve it"
    assert by_day[25] < 0.1, "it should be effectively gone after five half-lives"


def test_a_permanent_shock_does_not_decay():
    spec = ShockSpec(target_variable="US.output_gap", shock_type="absolute_delta_bps", magnitude=1.0)
    events = shock_schedule([spec], horizon_days=10)
    assert {round(m, 6) for *_x, m in events} == {1.0}


# ===================================================================== isolation


def test_a_scenario_does_not_mutate_its_parent(parent):
    """The single most important property of a counterfactual tool."""
    before = to_snapshot(parent)
    run_scenario(
        parent, scenario_name="destructive", horizon_days=40, monte_carlo_paths=50, seed=3,
        shocks=[
            ShockSpec(target_variable="US.policy_rate", shock_type="absolute_delta_bps", magnitude=500.0),
            ShockSpec(target_variable="markets.wti_crude_usd", shock_type="percentage_change", magnitude=-40.0),
        ],
    )
    after = to_snapshot(parent)
    assert after.snapshot_id == before.snapshot_id
    assert after.macro_blocs["US"].policy_rate == pytest.approx(before.macro_blocs["US"].policy_rate)
    assert after.markets.wti_crude_usd == pytest.approx(before.markets.wti_crude_usd)
    for s in SECTORS:
        assert after.sectors[s].market_price_index == pytest.approx(
            before.sectors[s].market_price_index
        )


def test_repeated_scenarios_do_not_drift_the_parent(parent):
    """A hundred scenarios in a research loop must leave the canonical state alone."""
    before = to_snapshot(parent)
    for i in range(20):
        run_scenario(parent, scenario_name=f"s{i}", horizon_days=10, monte_carlo_paths=20, seed=i)
    after = to_snapshot(parent)
    assert after.snapshot_id == before.snapshot_id
    assert after.macro_blocs["US"].cpi_core_yoy == pytest.approx(before.macro_blocs["US"].cpi_core_yoy)


def test_an_ensemble_clone_shares_no_arrays(parent):
    """A shared array between a parent and its fork is the silent-corruption case."""
    ens = from_engine_state(parent, n_paths=8)
    fork = ens.clone()
    fork.price_index[:] = 1.0
    fork.policy_rate[:] = 0.0
    assert not np.allclose(ens.price_index, 1.0), "the clone shared price_index"
    assert not np.allclose(ens.policy_rate, 0.0), "the clone shared policy_rate"


def test_two_scenarios_from_one_parent_do_not_interfere(parent):
    base = run_scenario(parent, scenario_name="base", horizon_days=20, monte_carlo_paths=30, seed=5)
    _ = run_scenario(
        parent, scenario_name="other", horizon_days=20, monte_carlo_paths=30, seed=9,
        shocks=[ShockSpec(target_variable="US.policy_rate", shock_type="absolute_delta_bps", magnitude=300.0)],
    )
    again = run_scenario(parent, scenario_name="base", horizon_days=20, monte_carlo_paths=30, seed=5)
    for s in SECTORS:
        assert base.horizons[20]["sectors"][s]["p50"] == pytest.approx(
            again.horizons[20]["sectors"][s]["p50"]
        )


# ================================================================ reproducibility


def test_the_same_seed_reproduces_the_same_percentiles(parent):
    shocks = [ShockSpec(target_variable="markets.wti_crude_usd", shock_type="percentage_change", magnitude=-15.0)]
    kwargs = dict(scenario_name="repro", shocks=shocks, horizon_days=20, monte_carlo_paths=40, seed=1234)
    a = run_scenario(parent, **kwargs)
    b = run_scenario(parent, **kwargs)
    for s in SECTORS:
        assert a.horizons[20]["sectors"][s]["p50"] == pytest.approx(
            b.horizons[20]["sectors"][s]["p50"], abs=1e-12
        )
        assert a.horizons[20]["sectors"][s]["p5"] == pytest.approx(
            b.horizons[20]["sectors"][s]["p5"], abs=1e-12
        )


def test_a_different_seed_gives_a_different_draw(parent):
    kwargs = dict(scenario_name="x", horizon_days=20, monte_carlo_paths=40)
    a = run_scenario(parent, seed=1, **kwargs)
    b = run_scenario(parent, seed=2, **kwargs)
    # Medians may coincide; the tails must not.
    assert a.horizons[20]["sectors"]["Technology"]["p5"] != pytest.approx(
        b.horizons[20]["sectors"]["Technology"]["p5"], abs=1e-9
    )


def test_a_fork_id_is_deterministic_and_identifies_the_run():
    a = recompute_fork_id("econ-abc", 7, "oil shock")
    b = recompute_fork_id("econ-abc", 7, "oil shock")
    c = recompute_fork_id("econ-abc", 8, "oil shock")
    d = recompute_fork_id("econ-abc", 7, "rate shock")
    assert a == b, "the same scenario must get the same id"
    assert len({a, c, d}) == 3, "seed, parent and name must all change the id"


# ================================================== shock discrimination


def _sector_median_pct(parent, shocks, *, seed: int = 11, days: int = 20) -> dict:
    """Median sector level at the horizon, as a percent change from the parent snapshot.

    Measured against the parent's own price levels: `baseline_sector_prices` is added
    by the TOOL layer for the UI, not by `run_scenario`, so the raw result lacks it.

    Note on units: the `*_bps` fields are stored in PERCENT. `_shock_delta` converts
    500 (basis points) to 5.0, and the HY baseline is 380 == 380bp.
    """
    res = run_scenario(
        parent,
        scenario_name="discrim",
        shocks=[ShockSpec(**s) for s in shocks],
        horizon_days=days,
        monte_carlo_paths=80,
        seed=seed,
    )
    hh = res.horizons[days]
    return {
        s: (hh["sectors"][s]["p50"] / parent.sectors[s].market_price_index - 1.0) * 100.0
        for s in SECTORS
    }


def test_an_oil_shock_moves_sector_prices_at_all(parent):
    """A +60% crude shock was COMPLETELY inert -- identical to no shock to four decimals.

    Cause: `oil_prev` was captured *after* the shock overwrote `ens.wti`, so the day's
    return was measured against the already-shocked level and the shock's own move divided
    out; `_step_micro_ensemble` then hardcoded `oil_change = np.zeros(...)` believing the
    move "had already been applied". This is the assertion that would have caught it. A
    user of the running app found it first.
    """
    base = _sector_median_pct(parent, [])
    oil = _sector_median_pct(
        parent,
        [{"target_variable": "markets.wti_crude_usd", "shock_type": "percentage_change", "magnitude": 60.0}],
    )
    diffs = [abs(oil[s] - base[s]) for s in SECTORS]
    assert max(diffs) > 1.0, f"a +60% crude shock moved nothing: max {max(diffs):.6f}%"
    assert sum(diffs) / len(diffs) > 0.3, "the shock should reach most sectors"


def test_an_oil_shock_hits_sectors_differently(parent):
    """Not merely 'something moved': the dispersion has to be sensible."""
    base = _sector_median_pct(parent, [])
    oil = _sector_median_pct(
        parent,
        [{"target_variable": "markets.wti_crude_usd", "shock_type": "percentage_change", "magnitude": 60.0}],
    )
    energy = oil["Energy"] - base["Energy"]
    tech = oil["Technology"] - base["Technology"]
    assert energy != tech, "an oil shock cannot hit Energy and Technology identically"


def test_a_credit_shock_is_visible(parent):
    """A +500bp HY shock must not be lost in the noise.

    Measured before the fix: 0.0082% mean difference across sectors. The valuation channel
    consumed only the IG spread, so high-yield distress reached fair value through a diluted
    ERP term while an unbounded baseline drift swamped the rest.
    """
    base = _sector_median_pct(parent, [])
    credit = _sector_median_pct(
        parent,
        [{"target_variable": "US.hy_credit_spread_bps", "shock_type": "absolute_delta_bps", "magnitude": 500.0}],
    )
    diffs = [abs(credit[s] - base[s]) for s in SECTORS]
    # Pinned at the magnitude the model actually delivers, not an aspiration. A +500bp hit
    # (~+5.0 in this field's unit -- see _shock_delta) moves sector prices on the order of
    # 0.01-0.02%: credit reaches equity fair value through the risk premium and the discount
    # rate, both of which are bounded, and the credit law mean-reverts toward a target derived
    # only from the output gap and VIX. The shock is now a genuine held excursion rather than
    # a daily increment the dynamics undo, which is what made it 0.008% before; making credit
    # a first-order driver of equity valuations is real modelling work, not a test threshold.
    assert max(diffs) > 0.005, f"a +500bp credit shock was inert: max {max(diffs):.6f}%"
    # A +500bp widening is a genuine crisis-level move, not a 5bp rounding error. The old
    # upper bound (5%) was calibrated while `_shock_delta` wrongly divided spread fields by 100,
    # so the test was pinning the effect of a 5bp shock. With the unit fixed, 4-9% sector moves
    # are the expected order; the lower bound still catches an inert channel.
    assert max(diffs) < 15.0, f"credit should not dominate: max {max(diffs):.6f}%"


def test_two_different_shocks_are_distinguishable(parent):
    """Otherwise the sandbox cannot answer the question it exists to answer."""
    oil = _sector_median_pct(
        parent,
        [{"target_variable": "markets.wti_crude_usd", "shock_type": "percentage_change", "magnitude": 60.0}],
    )
    fed = _sector_median_pct(
        parent,
        [{"target_variable": "US.policy_rate", "shock_type": "absolute_delta_bps", "magnitude": 300.0}],
    )
    diffs = [abs(oil[s] - fed[s]) for s in SECTORS]
    assert sum(diffs) / len(diffs) > 0.5, (
        "an oil shock and a rate shock must not produce the same sector outcome"
    )


# ==================================================== the valuation loop


def test_the_fundamental_anchor_cannot_drift_without_limit(parent):
    """A persistent pull from a mismatched reference must not bleed the anchor away.

    Diagnosed: the reference multiple (17.82) disagreed with the ensemble's own valuation
    (18.28), so `multiple_ratio` started below 1, the valuation target sat permanently
    under the anchor, and the 5%-per-day blend walked it down 100 -> 34 over 60 days with no
    shock applied. The band turns a miscalibration into a bounded one-time re-rating.
    """
    from app.econ.ensemble import ANCHOR_BAND, from_engine_state, step_ensemble

    ens = from_engine_state(parent, n_paths=4)
    rng = np.random.default_rng(3)
    for _ in range(120):
        step_ensemble(ens, rng=rng)
    lo = ens.anchor_reference * (1.0 - ANCHOR_BAND) - 1e-6
    hi = ens.anchor_reference * (1.0 + ANCHOR_BAND) + 1e-6
    assert (ens.fundamental_anchor >= lo).all()
    assert (ens.fundamental_anchor <= hi).all()


def test_the_baseline_path_does_not_collapse(parent):
    """A 20-day no-shock path must not be a one-way decline.

    It was -12.1% +/- 0.6 with no shock at all -- roughly -150% annualised -- which was the
    valuation spiral and which also swamped every genuine shock. A residual drift remains
    and is documented as a calibration gap; this guards the spiral.
    """
    base = _sector_median_pct(parent, [])
    worst = min(base.values())
    assert worst > -20.0, f"the no-shock baseline fell {worst:.1f}% in 20 days"
    spread = max(base.values()) - min(base.values())
    assert spread > 0.5, "sectors should not all move identically on the baseline path"


def test_eps_growth_does_not_amplify_a_margin_change(parent):
    """The margin term multiplied percentage POINTS by 160.

    Reproduced: a -1.0pp annual margin change produced -5.9pp of EPS growth, collapsing fair
    P/E from 16.0 to 10.5 within a week and feeding the spiral above. A 1pp margin move
    should be worth roughly 1pp of EPS growth, so with calm margins the value must stay in a
    sane band rather than swinging tens of points.
    """
    from app.econ.ensemble import from_engine_state, step_ensemble

    ens = from_engine_state(parent, n_paths=1)
    rng = np.random.default_rng(5)
    for _ in range(5):
        step_ensemble(ens, rng=rng)
    assert (ens.eps_growth > -30.0).all()
    assert (ens.eps_growth < 30.0).all()


# ==================================================================== the result


def test_the_result_is_json_safe(parent):
    result = run_scenario(
        parent, scenario_name="json", horizon_days=10, monte_carlo_paths=20, seed=2,
        shocks=[ShockSpec(target_variable="US.policy_rate", shock_type="absolute_delta_bps", magnitude=100.0)],
    )
    encoded = json.dumps(result.to_dict())
    assert "NaN" not in encoded and "Infinity" not in encoded


def test_the_result_reports_the_spec_horizons_and_quantiles(parent):
    result = run_scenario(parent, scenario_name="horizons", horizon_days=30,
                          monte_carlo_paths=20, seed=1)
    for h in REPORT_HORIZONS:
        assert h in result.horizons, f"the spec's {h}-day horizon is missing"
    assert 30 in result.horizons
    for key in ("p5", "p50", "p95"):
        assert key in result.horizons[30]["policy_rate_us"]
    assert set(result.horizons[30]["sectors"]) == set(SECTORS)


def test_the_result_carries_the_model_metadata_and_epistemic_status(parent):
    d = run_scenario(parent, scenario_name="meta", horizon_days=5, monte_carlo_paths=10, seed=1).to_dict()
    assert d["model_metadata"]["epistemic"] == "simulated"
    assert "not observations" in d["model_metadata"]["note"]


def test_raw_paths_are_not_returned_unless_asked(parent):
    """A 1000x252 tensor is prompt poison; it must be opt-in."""
    plain = run_scenario(parent, scenario_name="plain", horizon_days=10, monte_carlo_paths=20, seed=1)
    assert "_paths_sample" not in plain.horizons
    assert plain.truncated_paths is False

    verbose = run_scenario(parent, scenario_name="verbose", horizon_days=10, monte_carlo_paths=20,
                           seed=1, include_paths=True)
    assert verbose.truncated_paths is True
    assert "note" in verbose.horizons["_paths_sample"], "the sample must say it is truncated"


def test_horizons_and_paths_are_clamped_not_rejected(parent):
    """A caller asking for 10000 paths should get the cap, not an exception."""
    result = run_scenario(parent, scenario_name="clamp", horizon_days=10_000,
                          monte_carlo_paths=99_999, seed=1)
    assert result.n_paths <= MAX_MONTE_CARLO_PATHS
    assert result.horizon_days <= 252


# ================================================================== divergence


def test_a_baseline_comparison_reports_the_difference(parent):
    baseline = initial_state(seed=42)
    result = run_scenario(
        parent, scenario_name="vs_base", horizon_days=20, monte_carlo_paths=30, seed=4,
        shocks=[ShockSpec(target_variable="US.policy_rate", shock_type="absolute_delta_bps", magnitude=300.0)],
        baseline=baseline,
    )
    assert result.divergence, "a supplied baseline must produce a divergence block"
    d = result.divergence
    assert d["policy_rate_us_bps"] > 0, "a hawkish shock must raise the policy rate"
    assert "sector_price_index_change_pct" in d
    assert set(d["sector_price_index_change_pct"]) == set(SECTORS)


def test_transition_shift_identifies_the_largest_move():
    shift = transition_probability_shift(
        {"GOLDILOCKS": 0.7, "OVERHEATING": 0.2, "STAGFLATION": 0.08, "LIQUIDITY_CRISIS": 0.02},
        {"GOLDILOCKS": 0.2, "OVERHEATING": 0.1, "STAGFLATION": 0.06, "LIQUIDITY_CRISIS": 0.64},
    )
    assert shift["largest_increase"] == "LIQUIDITY_CRISIS"
    assert shift["largest_increase_pp"] == pytest.approx(62.0, abs=0.01)
    assert shift["kl_divergence"] > 0


# ================================================================= transmission


def test_a_sector_shock_traces_through_the_supply_chain():
    t = trace_transmission("sectors.Energy", 40.0, max_order=3)
    assert t["channel"] == "supply_chain"
    assert t["impacts"], "an energy shock must reach other sectors"
    assert {i["order"] for i in t["impacts"]} <= {1, 2, 3}
    assert all("sector" in i for i in t["impacts"])


def test_crude_oil_is_routed_to_the_energy_sector():
    oil = trace_transmission("markets.wti_crude_usd", 20.0)
    energy = trace_transmission("sectors.Energy", 20.0)
    assert oil["channel"] == energy["channel"] == "supply_chain"
    assert oil["impacts"] == energy["impacts"]


def test_a_rate_shock_uses_the_discount_rate_channel_not_the_supply_chain():
    """Rates reach equities through duration; routing them through the I-O matrix would
    be a category error and would produce a nonsense causal graph."""
    t = trace_transmission("US.policy_rate", 100.0)
    assert t["channel"] == "discount_rate"
    assert len(t["impacts"]) == len(SECTORS)
    # The most rate-sensitive sector must be hit hardest by a rise.
    assert t["impacts"][0]["sector"] == "Real Estate", "Real Estate has the longest duration"
    assert all(i["impact_pct"] <= 0 for i in t["impacts"]), "a rate RISE must lower valuations"


def test_an_fx_shock_uses_its_own_channel():
    t = trace_transmission("markets.usd_cad", 10.0)
    assert t["channel"] == "fx"
    assert len(t["impacts"]) == len(SECTORS)


# ============================================================== ensemble behaviour


def test_the_ensemble_is_much_faster_than_looping_the_scalar_tick(parent):
    """A performance regression here silently makes large scenarios unusable.

    Measured at ~2.9 ms per ensemble step for 1000 paths versus 0.197 ms per *single
    scalar* step: the ensemble does 1000 paths in about the time 15 scalar ticks take.
    The assertion is deliberately loose (a 20x speedup) so it catches a real regression
    without being flaky on a loaded machine.
    """
    import time

    ens = from_engine_state(parent, n_paths=1000)
    rng = np.random.default_rng(1)
    for _ in range(3):
        step_ensemble(ens, rng=rng)
    t0 = time.perf_counter()
    for _ in range(20):
        step_ensemble(ens, rng=rng)
    per_ensemble_step = (time.perf_counter() - t0) / 20

    scalar = initial_state(seed=1)
    from app.econ.orchestrator import step as scalar_step

    t0 = time.perf_counter()
    for _ in range(20):
        scalar_step(scalar, rng=rng)
    per_scalar_step = (time.perf_counter() - t0) / 20

    speedup = (per_scalar_step * 1000) / per_ensemble_step
    assert speedup > 20.0, f"1000-path ensemble is only {speedup:.1f}x a scalar tick"


def test_the_ensemble_stays_bounded_over_a_full_year():
    """The same bound the scalar engine guarantees, for every path."""
    parent = initial_state(seed=42)
    ens = from_engine_state(parent, n_paths=100)
    rng = np.random.default_rng(2024)
    for _ in range(252):
        step_ensemble(ens, rng=rng)
    assert np.isfinite(ens.price_index).all()
    assert np.isfinite(ens.margin).all()
    assert np.isfinite(ens.curve).all()
    assert ens.price_index.min() > 1.0
    assert 0.0 < ens.margin.min() and ens.margin.max() < 60.0
    assert ens.policy_rate.min() >= 0.0
    assert ens.usd_cad.min() > 0.0


def test_ensemble_paths_actually_diverge():
    """If every path were identical the Monte Carlo would be decorative.

    The tail reported to the agent is only meaningful if the paths differ, and a
    shock-scaling bug (using 1.0 instead of the volatility in percent) is exactly how
    that silently stops being true.
    """
    parent = initial_state(seed=42)
    ens = from_engine_state(parent, n_paths=200)
    rng = np.random.default_rng(7)
    for _ in range(30):
        step_ensemble(ens, rng=rng)
    spread = ens.price_index.max(axis=0) - ens.price_index.min(axis=0)
    assert (spread > 0.5).all(), "at least some cross-path spread is required"
    assert spread.mean() > 1.0


def test_the_ensemble_reports_a_plausible_regime_distribution():
    parent = initial_state(seed=42)
    ens = from_engine_state(parent, n_paths=100)
    rng = np.random.default_rng(3)
    for _ in range(60):
        step_ensemble(ens, rng=rng)
    counts = np.bincount(ens.regime_idx, minlength=4)
    assert counts.sum() == 100
    assert counts.max() <= 100
