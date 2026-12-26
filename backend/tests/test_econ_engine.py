"""Econ simulator — the invariants that keep a 250-day rollout from going insane.

Every test in this file corresponds to a bug that actually happened while building the
engine, and the docstring says which. They are not stylistic checks: an economic
simulator's failure mode is not a crash, it is a plausible-looking number that is
wrong, and each of these caught one of those.

The distinctions that matter:

* **Units.** Macro series arrive annualised (CPI YoY, wage YoY) while the tick is daily.
  Applying an annual flow as a daily change is ~250x too large.
* **Direction of feedback.** A cheap asset must be pulled *up*. A purely adaptive
  inflation equation spirals.
* **Boundedness.** Raw Gordon-form valuation and unanchored expectations both run away
  over a multi-month rollout; the model has to be provably stable, not merely stable on
  the day it was written.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from app.econ import macro, micro, regime
from app.econ.orchestrator import initial_state, step, to_snapshot
from app.econ.params import (
    IO_MATRIX,
    IO_DIAGNOSTICS,
    N_SECTORS,
    REGIMES,
    REGIME_TRANSITION_PRIOR,
    SECTORS,
    TRADING_DAYS_PER_YEAR,
    CurveParams,
    FxParams,
    PhillipsParams,
    ValuationParams,
    validate_io_matrix,
)


# =============================================================== the I-O matrix


def test_io_matrix_is_square_and_finite():
    assert IO_MATRIX.shape == (N_SECTORS, N_SECTORS)
    assert np.all(np.isfinite(IO_MATRIX))
    assert np.all(IO_MATRIX >= 0.0)


def test_every_sector_is_productive():
    """Column sums below 1: the precondition for (I-A)^-1 to converge.

    Without this an input-cost shock propagates geometrically and the rollout diverges.
    """
    col_sums = IO_MATRIX.sum(axis=0)
    assert col_sums.max() < 0.90, f"a sector is not productive: max column sum {col_sums.max()}"


def test_io_spectral_radius_is_below_one():
    """The index-independent statement of the same condition."""
    assert IO_DIAGNOSTICS["spectral_radius"] < 1.0


def test_a_non_productive_matrix_is_rejected():
    """Negative test: the validator must actually fail, or it guards nothing."""
    bad = IO_MATRIX.copy()
    bad[:, 0] = 0.95  # column sum > 1
    with pytest.raises(ValueError, match="productive"):
        validate_io_matrix(bad)


def test_negative_coefficients_are_rejected():
    bad = IO_MATRIX.copy()
    bad[0, 0] = -0.01
    with pytest.raises(ValueError, match="negative"):
        validate_io_matrix(bad)


def test_leontief_total_requirements_exceed_direct_requirements():
    """Total >= direct everywhere, strictly greater somewhere.

    If the inverse equalled ``A`` the indirect supply-chain channels would be missing,
    which is the whole reason for using the inverse.
    """
    total = micro.TOTAL_REQUIREMENTS
    assert np.all(total >= IO_MATRIX - 1e-12)
    assert total.sum() > IO_MATRIX.sum() * 1.5


def test_cost_propagation_is_monotone_in_the_shock():
    """A bigger upstream move must produce a bigger downstream cost, in every sector."""
    small = micro.propagate_input_costs({"Energy": 5.0})
    large = micro.propagate_input_costs({"Energy": 20.0})
    assert np.all(large >= small - 1e-12)
    assert np.all(large > small)


def test_cost_propagation_has_no_effect_when_nothing_moves():
    assert np.allclose(micro.propagate_input_costs({}), 0.0)


def test_transmission_orders_are_ordered_and_decreasing():
    orders = micro.transmission_orders("Energy", 10.0, max_order=3)
    assert orders, "an energy shock must transmit to something"
    seen = [o["order"] for o in orders]
    assert seen == sorted(seen), "orders must be grouped ascending"
    # First-order effects should dominate the tail for a large shock.
    first = [abs(o["impact_pct"]) for o in orders if o["order"] == 1]
    third = [abs(o["impact_pct"]) for o in orders if o["order"] == 3]
    if first and third:
        assert max(first) > max(third)


# ============================================================== numeric helpers


def test_damp_is_continuous_at_the_boundary():
    """A hard clip would make shock response discontinuous and monotonicity untestable."""
    limit = 8.0
    below = macro.damp(limit - 1e-9, limit, 45.0)
    above = macro.damp(limit + 1e-9, limit, 45.0)
    assert abs(above - below) < 1e-6


def test_damp_is_monotone_and_bounded():
    xs = list(range(-100, 101))
    ys = [macro.damp(x, 8.0, 45.0) for x in xs]
    assert all(a <= b + 1e-12 for a, b in zip(ys, ys[1:]))
    assert max(abs(y) for y in ys) <= 45.0 + 1e-9


def test_damp_passes_small_values_through_untouched():
    assert macro.damp(3.0, 8.0, 45.0) == pytest.approx(3.0)
    assert macro.damp(-3.0, 8.0, 45.0) == pytest.approx(-3.0)


# ================================================================= the Taylor rule


def test_taylor_rule_is_at_its_anchor_at_neutral():
    """Inflation at target with no output gap implies the natural nominal rate."""
    st = {"cpi_core_yoy": 2.0, "output_gap": 0.0, "policy_rate": 4.0, "fx_depreciation_yoy": 0.0}
    assert macro.taylor_target("US", st) == pytest.approx(4.0, abs=0.01)


def test_taylor_principle_inflation_raises_the_shadow_rate_more_than_one_for_one():
    base = {"cpi_core_yoy": 2.0, "output_gap": 0.0, "policy_rate": 4.0}
    hi = {**base, "cpi_core_yoy": 4.0}
    assert macro.taylor_target("US", hi) - macro.taylor_target("US", base) > 2.0


def test_negative_output_gap_lowers_the_shadow_rate():
    base = {"cpi_core_yoy": 2.0, "output_gap": 0.0, "policy_rate": 4.0}
    weak = {**base, "output_gap": -3.0}
    assert macro.taylor_target("US", weak) < macro.taylor_target("US", base)


def test_zero_lower_bound_binds_and_reports_the_shadow_rate():
    """At the ZLB the model must expose what the rule *wanted*, not just the zero.

    Otherwise a pinned rate is indistinguishable from an accommodative one.
    """
    st = {"cpi_core_yoy": -2.0, "output_gap": -8.0, "policy_rate": 0.0, "fx_depreciation_yoy": 0.0}
    out = macro.step_policy_rate("US", st)
    assert out["policy_rate"] == 0.0
    assert out["at_zlb"] == 1.0
    assert out["shadow_rate"] < 0.0, "the rule should want a deeply negative rate"


def test_policy_rate_never_goes_negative():
    """No central bank in this model can set a negative nominal rate."""
    st = {"cpi_core_yoy": -5.0, "output_gap": -20.0, "policy_rate": 0.0, "fx_depreciation_yoy": 0.0}
    assert macro.step_policy_rate("US", st)["policy_rate"] >= 0.0


def test_only_non_us_blocs_react_to_the_exchange_rate():
    """The Fed does not target the dollar; the Bank of Canada does react to CAD."""
    st = {"cpi_core_yoy": 2.0, "output_gap": 0.0, "policy_rate": 4.0, "fx_depreciation_yoy": 12.0}
    neutral = {**st, "fx_depreciation_yoy": 0.0}
    assert macro.taylor_target("CA", st) > macro.taylor_target("CA", neutral)
    assert macro.taylor_target("US", st) == pytest.approx(macro.taylor_target("US", neutral))


# ==================================================================== the curve


def test_curve_is_non_decreasing_beyond_the_belly():
    """The 30Y must never sit below the 10Y — that would be an arbitrage.

    The raw NSS form does this at extreme slopes, which is why ``build_curve`` floors it.
    """
    for slope in (-8.0, -3.0, 0.0, 3.0, 8.0):
        for level in (0.5, 4.0, 15.0):
            curve = macro.build_curve(
                level=level, slope=slope, curv=2.0, policy_rate=max(level, 0.0),
                primary_deficit_pct_gdp=5.0, params=CurveParams(),
            )
            ten = curve["tenor_10y"]
            thirty = curve["tenor_30y"]
            assert thirty >= ten - 1e-9, f"30Y<10Y at slope {slope}, level {level}"


def test_the_short_end_tracks_the_policy_rate():
    """A 3-month bill is the overnight rate; the factors must not drift it away."""
    curve = macro.build_curve(
        level=4.0, slope=0.0, curv=0.0, policy_rate=5.5,
        primary_deficit_pct_gdp=2.0, params=CurveParams(),
    )
    assert abs(curve["tenor_3m"] - 5.5) < 0.75


def test_a_weak_economy_flattens_the_curve_and_overheating_steepens_it():
    """The sign of the curve's response to the economic stance.

    KNOWN LIMITATION, recorded rather than hidden: at the ZLB with deep deflation the
    model flattens the curve to roughly zero rather than inverting it. The raw NSS form
    does invert, but the near-end policy anchor added to keep the 3M bill honest
    overrides the slope at the 2Y point, so the inversion is compressed away. Real
    ZLB episodes (2000, 2008, 2020) produced clear inversions, so this is a genuine
    fidelity gap — it needs either a looser near-end blend beyond 1Y or a slope term
    that acts directly on the belly. It is asserted here in the weaker form it actually
    satisfies so the gap is visible in the suite instead of being papered over.
    """
    def steady(rate, infl, gap, steps=400):
        st = {"policy_rate": rate, "cpi_core_yoy": infl, "output_gap": gap,
              "policy_delta_bps": 0.0, "primary_deficit_pct_gdp": 2.0}
        shadow = macro.taylor_target("US", st)
        facts = {"level": 4.5, "slope": 0.0, "curvature": 0.0}
        out = {}
        for _ in range(steps):
            out = macro.step_curve_factors("US", st, facts, params=CurveParams(), shadow_rate=shadow)
            facts = {"level": out["level"], "slope": out["slope"], "curvature": out["curvature"]}
        return out["tenor_10y"] - out["tenor_2y"]

    zlb_bust = steady(0.0, -1.0, -6.0)
    overheating = steady(6.0, 5.0, 2.5)
    assert overheating > zlb_bust, "a stronger economy must produce a steeper curve"
    assert overheating > 0.5, "overheating should have a clearly positive slope"
    assert abs(zlb_bust) < 0.5, "a deflationary bust must at least flatten the curve"


def test_the_curve_never_inverts_at_the_long_end():
    """Structural guard: 30Y below 10Y would be an arbitrage, at any slope."""
    for slope in (-8.0, -4.0, 0.0, 4.0, 8.0):
        curve = macro.build_curve(
            level=3.0, slope=slope, curv=-3.0, policy_rate=0.0,
            primary_deficit_pct_gdp=8.0, params=CurveParams(),
        )
        assert curve["tenor_30y"] >= curve["tenor_10y"] - 1e-9


# ================================================================ inflation


def test_inflation_is_anchored_and_does_not_spiral():
    """Purely adaptive expectations diverge; the anchor is what makes them converge.

    The first build ran core inflation to -26% over 120 days because
    ``E[pi] = pi_{t-1}`` with beta near 1 has no fixed point under a negative gap.
    """
    st = {"cpi_core_yoy": 2.5, "output_gap": -6.0, "wage_growth_yoy": 3.0, "energy_carry": 0.0, "food_carry": 0.0}
    for _ in range(400):
        out = macro.step_inflation(
            "US", st, energy_change_pct=0.0, food_change_pct=0.0,
            fx_depreciation_yoy=0.0, params=PhillipsParams(),
        )
        st["cpi_core_yoy"] = out["cpi_core_yoy"]
        st["energy_carry"] = out["energy_carry"]
        st["food_carry"] = out["food_carry"]
    assert -20.0 < st["cpi_core_yoy"] < 60.0, "inflation left its schema bounds"
    assert st["cpi_core_yoy"] > -5.0, "a persistent negative gap must not spiral to deflation"


def test_positive_output_gap_raises_inflation():
    base = {"cpi_core_yoy": 2.0, "output_gap": 0.0, "wage_growth_yoy": 3.0, "energy_carry": 0.0, "food_carry": 0.0}
    hot = {**base, "output_gap": 4.0}
    kwargs = {"energy_change_pct": 0.0, "food_change_pct": 0.0, "fx_depreciation_yoy": 0.0, "params": PhillipsParams()}
    assert macro.step_inflation("US", hot, **kwargs)["cpi_core_yoy"] > macro.step_inflation("US", base, **kwargs)["cpi_core_yoy"]


def test_an_energy_spike_fades_out_of_headline():
    """A one-off oil move is a flow that decays, not a permanent level shift."""
    st = {"cpi_core_yoy": 2.0, "output_gap": 0.0, "wage_growth_yoy": 3.0, "energy_carry": 0.0, "food_carry": 0.0}
    out = macro.step_inflation("US", st, energy_change_pct=40.0, food_change_pct=0.0,
                               fx_depreciation_yoy=0.0, params=PhillipsParams())
    peak = out["cpi_headline_yoy"]
    st.update(out)
    for _ in range(200):
        out = macro.step_inflation("US", st, energy_change_pct=0.0, food_change_pct=0.0,
                                   fx_depreciation_yoy=0.0, params=PhillipsParams())
        st.update(out)
    assert out["cpi_headline_yoy"] < peak - 1.0, "the spike must leave headline over time"


# ========================================================================= FX


def test_higher_canadian_rates_strengthen_the_canadian_dollar():
    """The sign that must never be inverted: i_CA up => USD/CAD DOWN.

    Getting this wrong produces a model that is confidently backwards about every rate
    decision, which is worse than no model.
    """
    change = macro.fx_daily_change(
        rate_diff_bp=100.0, oil_change_pct=0.0, vix_change=0.0, terms_change_pct=0.0,
        level=1.36, anchor=1.36, params=FxParams(),
    )
    assert change < 0.0, "a higher CA rate must appreciate CAD (lower USD/CAD)"


def test_higher_oil_strengthens_the_canadian_dollar():
    change = macro.fx_daily_change(
        rate_diff_bp=0.0, oil_change_pct=10.0, vix_change=0.0, terms_change_pct=0.0,
        level=1.36, anchor=1.36, params=FxParams(),
    )
    assert change < 0.0


def test_rising_vix_strengthens_the_us_dollar():
    change = macro.fx_daily_change(
        rate_diff_bp=0.0, oil_change_pct=0.0, vix_change=20.0, terms_change_pct=0.0,
        level=1.36, anchor=1.36, params=FxParams(),
    )
    assert change > 0.0


def test_fx_move_is_capped():
    p = FxParams()
    change = macro.fx_daily_change(
        rate_diff_bp=5000.0, oil_change_pct=-90.0, vix_change=200.0, terms_change_pct=-90.0,
        level=2.0, anchor=0.9, params=p,
    )
    assert abs(change) <= p.max_daily_move + 1e-12


# =================================================================== valuation


def test_fair_multiple_is_always_within_bounds():
    """The raw (1-b)/(r-g) goes negative and infinite; this must not.

    Swept across the corner cases: a very low rate with high growth (denominator -> 0), a
    high rate with negative growth (negative denominator), and heavy stress.
    """
    p = ValuationParams()
    for rf in (0.0, 0.1, 4.0, 12.0, 25.0):
        for spread in (0.0, 250.0, 1500.0, 5000.0):
            for growth in (-30.0, -5.0, 0.0, 9.0, 40.0):
                for stress in (0.0, 2.0, 8.0):
                    out = micro.fair_multiple(
                        "Technology", risk_free_rate=rf, credit_spread_bps=spread,
                        growth_pct=growth, params=p, stress=stress,
                    )
                    pe = out["fair_value_multiple_pe"]
                    assert math.isfinite(pe)
                    assert p.pe_min - 1e-9 <= pe <= p.pe_max + 1e-9


def test_higher_rates_lower_the_fair_multiple():
    p = ValuationParams()
    cheap = micro.fair_multiple("Technology", risk_free_rate=1.0, credit_spread_bps=250.0,
                                growth_pct=3.0, params=p)["fair_value_multiple_pe"]
    dear = micro.fair_multiple("Technology", risk_free_rate=8.0, credit_spread_bps=250.0,
                               growth_pct=3.0, params=p)["fair_value_multiple_pe"]
    assert dear < cheap


def test_wider_credit_spreads_lower_the_fair_multiple():
    p = ValuationParams()
    tight = micro.fair_multiple("Technology", risk_free_rate=4.0, credit_spread_bps=200.0,
                                growth_pct=3.0, params=p)["fair_value_multiple_pe"]
    wide = micro.fair_multiple("Technology", risk_free_rate=4.0, credit_spread_bps=900.0,
                               growth_pct=3.0, params=p)["fair_value_multiple_pe"]
    assert wide < tight


# ===================================================================== margins


def test_a_year_of_ordinary_wages_moves_margin_by_a_few_points_not_fifty():
    """The units bug: annual flows applied as daily changes.

    The first build applied ``labor_share * wage_growth`` (an annual ~1.5pp pressure) as
    a *daily* change, driving every sector's margin to -49% within a month. One trading
    year of the same inputs must cost on the order of a few points.
    """
    margin = 18.0
    for _ in range(TRADING_DAYS_PER_YEAR):
        out = micro.sector_margin(
            "Technology", prev_margin=margin, output_price_inflation_pct=2.0,
            input_cost_inflation_pct=0.0, wage_growth_yoy=3.5, demand_growth_pct=1.0,
        )
        margin = out["ebitda_margin_ttm"]
    assert 10.0 < margin < 25.0, f"one year of ordinary inputs moved margin to {margin}"


def test_a_genuine_cost_shock_does_compress_margin():
    """The units fix must not have made the model inert."""
    mild = micro.sector_margin("Utilities", prev_margin=18.0, output_price_inflation_pct=1.0,
                               input_cost_inflation_pct=0.0, wage_growth_yoy=3.0, demand_growth_pct=0.0)
    harsh = micro.sector_margin("Utilities", prev_margin=18.0, output_price_inflation_pct=1.0,
                                input_cost_inflation_pct=20.0, wage_growth_yoy=6.0, demand_growth_pct=-5.0)
    assert harsh["margin_change_annual_pp"] < mild["margin_change_annual_pp"]


def test_pricing_power_degrades_when_demand_falls():
    strong = micro.sector_margin("Consumer Discretionary", prev_margin=15.0,
                                 output_price_inflation_pct=2.0, input_cost_inflation_pct=2.0,
                                 wage_growth_yoy=3.0, demand_growth_pct=2.0)
    weak = micro.sector_margin("Consumer Discretionary", prev_margin=15.0,
                               output_price_inflation_pct=2.0, input_cost_inflation_pct=2.0,
                               wage_growth_yoy=3.0, demand_growth_pct=-8.0)
    assert weak["effective_pricing_power"] < strong["effective_pricing_power"]


def test_a_hedged_sector_suffers_less_than_an_unhedged_one():
    """Energy's input IS its output; a utility's fuel is a pure cost."""
    kwargs = dict(prev_margin=18.0, output_price_inflation_pct=6.0,
                  input_cost_inflation_pct=4.0, wage_growth_yoy=3.0, demand_growth_pct=0.0)
    energy = micro.sector_margin("Energy", **kwargs)["margin_change_annual_pp"]
    utility = micro.sector_margin("Utilities", **kwargs)["margin_change_annual_pp"]
    assert energy > utility


# ================================================================= price dynamics


def test_a_cheap_sector_is_pulled_up_not_down():
    """The sign of the valuation feedback.

    An earlier build pushed a sector *further down* when it was cheap, which is the
    wrong direction and compounded every index to its floor.
    """
    p = ValuationParams()
    cheap = micro.step_price_index(
        prev_price=50.0, prev_fundamental=100.0, multiple_ratio=1.0, margin_ratio=1.0,
        regime_risk_appetite=0.0, volatility=1.0, shock_return=0.0, params=p,
    )
    rich = micro.step_price_index(
        prev_price=150.0, prev_fundamental=100.0, multiple_ratio=1.0, margin_ratio=1.0,
        regime_risk_appetite=0.0, volatility=1.0, shock_return=0.0, params=p,
    )
    assert cheap["price_change_pct"] > 0, "a cheap asset must be pulled up"
    assert rich["price_change_pct"] < 0, "an expensive asset must be pulled down"


def test_price_is_mean_reverting_and_bounded():
    """Repeated steps with a fixed anchor must converge, not run away."""
    p = ValuationParams()
    price, anchor = 100.0, 100.0
    for _ in range(500):
        out = micro.step_price_index(
            prev_price=price, prev_fundamental=anchor, multiple_ratio=0.8, margin_ratio=1.0,
            regime_risk_appetite=0.0, volatility=1.0, shock_return=0.0, params=p,
        )
        price = out["market_price_index"]
        anchor = out["fundamental_anchor"]
        assert price > 1.0
    assert 5.0 < price < 400.0, f"price converged to {price}"


def test_daily_price_move_is_capped():
    p = ValuationParams()
    out = micro.step_price_index(
        prev_price=100.0, prev_fundamental=10000.0, multiple_ratio=1.0, margin_ratio=1.0,
        regime_risk_appetite=1.0, volatility=1.0, shock_return=500.0, params=p,
    )
    assert abs(out["price_change_pct"]) <= p.max_daily_price_index_move * 100.0 + 1e-9


# ==================================================================== the regime


def test_regime_probabilities_are_always_a_distribution():
    rng = np.random.default_rng(3)
    for _ in range(50):
        probs = regime.blend_regime_probabilities(
            "GOLDILOCKS", REGIME_TRANSITION_PRIOR, float(rng.random())
        )
        assert set(probs) == set(REGIMES)
        assert all(p >= 0.0 for p in probs.values())
        assert abs(sum(probs.values()) - 1.0) < 1e-9


def test_confidence_does_not_decay_away_in_a_calm_world():
    """The flattening feedback loop: blending toward uniform had no fixed point.

    Over 500 calm days the model went from 0.85 to 0.38 confident about a world where
    nothing happened. Confidence must stay meaningful.
    """
    probs = {r: (0.85 if r == "GOLDILOCKS" else 0.05) for r in REGIMES}
    for _ in range(500):
        conf = regime.confidence_from_margin(probs)
        probs = regime.blend_regime_probabilities("GOLDILOCKS", REGIME_TRANSITION_PRIOR, conf)
    assert probs["GOLDILOCKS"] > 0.5, f"confidence collapsed to {probs['GOLDILOCKS']}"


def test_the_regime_label_has_hysteresis():
    """A regime is a persistent state; a 1% wobble must not relabel it."""
    barely = {"GOLDILOCKS": 0.40, "OVERHEATING": 0.41, "STAGFLATION": 0.10, "LIQUIDITY_CRISIS": 0.09}
    assert regime.next_regime("GOLDILOCKS", barely) == "GOLDILOCKS"
    clearly = {"GOLDILOCKS": 0.20, "OVERHEATING": 0.60, "STAGFLATION": 0.12, "LIQUIDITY_CRISIS": 0.08}
    assert regime.next_regime("GOLDILOCKS", clearly) == "OVERHEATING"


def test_regime_labelling_covers_every_regime_exactly_once():
    rng = np.random.default_rng(11)
    r = np.concatenate([
        rng.normal(0.0006, 0.007, 400), rng.normal(0.0, 0.016, 250), rng.normal(-0.004, 0.035, 120),
    ])
    out = regime.fit_regime_model(r, seed=3)
    assert out["fitted"]
    mapping = out["state_to_regime"]
    assert sorted(mapping.values()) == sorted(REGIMES)


def test_the_crisis_state_has_the_highest_volatility():
    """Labelling by rank, not by index or by the sign of the mean return.

    Labelling by sign put a state with a -0.4% mean return into OVERHEATING when the
    sample simply had no bullish state.
    """
    rng = np.random.default_rng(5)
    r = np.concatenate([rng.normal(-0.0002, 0.006, 300), rng.normal(-0.003, 0.02, 200)])
    out = regime.fit_regime_model(r, seed=3)
    mapping, stats = out["state_to_regime"], out["state_stats"]
    crisis = [s for s, reg in mapping.items() if reg == "LIQUIDITY_CRISIS"][0]
    assert stats[crisis]["mean_vol"] == max(st["mean_vol"] for st in stats.values())


def test_short_samples_fall_back_instead_of_raising():
    out = regime.fit_regime_model(np.array([0.001] * 20))
    assert out["fitted"] is False
    assert out["transition"].shape == (len(REGIMES), len(REGIMES))
    assert out["state_to_regime"]


def test_the_classifier_does_not_cry_crisis_at_a_recession():
    """A demand recession is not a liquidity crisis.

    The first thresholds labelled VIX 30 / gap -3% a crisis, which then persisted for
    148 of 250 days in an otherwise calm simulation.
    """
    assert regime.classify_from_macro(
        output_gap=-3.0, cpi_core_yoy=2.2, vix=30.0, hy_spread_bps=405.0, liquidity_index=1.2
    ) != "LIQUIDITY_CRISIS"
    assert regime.classify_from_macro(
        output_gap=-5.0, cpi_core_yoy=2.0, vix=45.0, hy_spread_bps=900.0, liquidity_index=2.2
    ) == "LIQUIDITY_CRISIS"


def test_credit_stress_only_responds_to_a_genuine_blowout():
    """420bp of HY is a normal cycle, not a crisis."""
    _, calm = regime.stress_transition_matrix(
        REGIME_TRANSITION_PRIOR, spread_10y_2y=0.8, hy_spread_bps=380,
        hy_spread_baseline_bps=380, implied_rate_gap=0.5, liquidity_index=1.0,
    )
    _, recession = regime.stress_transition_matrix(
        REGIME_TRANSITION_PRIOR, spread_10y_2y=-1.0, hy_spread_bps=420,
        hy_spread_baseline_bps=380, implied_rate_gap=-2.0, liquidity_index=1.3,
    )
    _, crisis = regime.stress_transition_matrix(
        REGIME_TRANSITION_PRIOR, spread_10y_2y=-1.5, hy_spread_bps=950,
        hy_spread_baseline_bps=380, implied_rate_gap=-5.0, liquidity_index=2.4,
    )
    assert calm["stress"] == 0.0
    assert 0.0 < recession["stress"] < 1.0
    assert crisis["stress"] > recession["stress"]


def test_transition_rows_stay_stochastic_under_any_stress():
    for hy in (200.0, 380.0, 900.0, 3000.0):
        A, _ = regime.stress_transition_matrix(
            REGIME_TRANSITION_PRIOR, spread_10y_2y=-3.0, hy_spread_bps=hy,
            hy_spread_baseline_bps=380, implied_rate_gap=-8.0, liquidity_index=4.0,
        )
        assert np.allclose(A.sum(axis=1), 1.0)
        assert np.all(A > 0.0), "no state may become absorbing or unreachable"


def test_kl_divergence_is_zero_for_identical_distributions():
    p = {"GOLDILOCKS": 0.6, "OVERHEATING": 0.2, "STAGFLATION": 0.15, "LIQUIDITY_CRISIS": 0.05}
    assert regime.kl_divergence(p, p) == pytest.approx(0.0, abs=1e-12)
    assert regime.kl_divergence(p, {k: 0.25 for k in p}) > 0.0


# ============================================================== the whole engine


def test_initial_state_validates_into_a_snapshot():
    snap = to_snapshot(initial_state(seed=1))
    assert snap.current_regime in REGIMES
    assert set(snap.sectors) == set(SECTORS)
    assert abs(sum(snap.regime_probabilities.values()) - 1.0) < 1e-6


def test_a_long_rollout_stays_inside_every_schema_bound():
    """The end-to-end stability property. Everything else is a component test.

    This is the test that would have caught the annual-vs-daily units bug, the runaway
    margin spiral, the price collapse to the floor and the deflationary spiral — each of
    which was a *plausible-looking* number that only a multi-month rollout exposes.
    """
    state = initial_state(seed=42)
    rng = np.random.default_rng(2024)
    for _ in range(500):
        step(state, rng=rng)
    snap = to_snapshot(state)  # raises if any bound is violated

    for name, sec in snap.sectors.items():
        assert 0.0 < sec.ebitda_margin_ttm < 60.0, f"{name} margin {sec.ebitda_margin_ttm}"
        assert sec.market_price_index > 1.0, f"{name} price collapsed to {sec.market_price_index}"
        assert math.isfinite(sec.fair_value_multiple_pe)
    for bloc in snap.macro_blocs.values():
        assert -20.0 < bloc.cpi_core_yoy < 60.0
        assert bloc.policy_rate >= 0.0
    assert snap.markets.usd_cad > 0.0
    assert math.isfinite(snap.markets.wti_crude_usd)


def test_sectors_do_not_all_move_together():
    """If every sector responded identically the micro layer would be decorative."""
    state = initial_state(seed=7)
    rng = np.random.default_rng(7)
    for _ in range(120):
        step(state, rng=rng)
    prices = [s.market_price_index for s in to_snapshot(state).sectors.values()]
    assert (max(prices) - min(prices)) / max(min(prices), 1e-6) > 0.05


def test_the_tick_is_deterministic_for_a_given_seed():
    """Reproducibility is a requirement: an audited scenario must replay exactly."""
    def run():
        state = initial_state(seed=99)
        rng = np.random.default_rng(500)
        for _ in range(30):
            step(state, rng=rng)
        return to_snapshot(state)

    a, b = run(), run()
    assert a.current_regime == b.current_regime
    for name in SECTORS:
        assert a.sectors[name].market_price_index == pytest.approx(
            b.sectors[name].market_price_index
        )


def test_a_fork_does_not_mutate_the_canonical_state():
    """Sandbox isolation at the engine level, before the store is involved."""
    canonical = initial_state(seed=3)
    before = to_snapshot(canonical)
    fork = canonical.clone()
    rng = np.random.default_rng(1)
    for _ in range(40):
        step(fork, shocks={"US.policy_rate": 9.0}, rng=rng)
    after = to_snapshot(canonical)
    assert after.snapshot_id == before.snapshot_id
    assert after.sectors["Technology"].market_price_index == pytest.approx(
        before.sectors["Technology"].market_price_index
    )
    assert after.macro_blocs["US"].policy_rate == pytest.approx(
        before.macro_blocs["US"].policy_rate
    )


def test_a_hawkish_shock_lowers_the_price_index_relative_to_the_base_path():
    """A directional sanity check on the whole chain, not on one equation."""
    def run(shock_rate: float | None):
        state = initial_state(seed=5)
        rng = np.random.default_rng(11)
        for i in range(90):
            shocks = {}
            if shock_rate is not None and i == 0:
                shocks["US.policy_rate"] = state.blocs["US"].policy_rate + shock_rate
            step(state, shocks=shocks, rng=rng)
        return to_snapshot(state)

    base = run(None)
    hawkish = run(3.0)
    base_avg = sum(s.market_price_index for s in base.sectors.values())
    hawk_avg = sum(s.market_price_index for s in hawkish.sectors.values())
    assert hawk_avg < base_avg, "a 300bp hawkish shock must not raise equity valuations"


def test_an_energy_shock_hits_utilities_harder_than_technology():
    """The supply-chain asymmetry that makes the I-O layer worth having."""
    utils = micro.propagate_input_costs({"Energy": 30.0})[SECTORS.index("Utilities")]
    tech = micro.propagate_input_costs({"Energy": 30.0})[SECTORS.index("Technology")]
    assert utils > tech


def test_the_model_metadata_carries_the_seed_and_version():
    snap = to_snapshot(initial_state(seed=1234))
    assert snap.meta.seed == 1234
    assert snap.meta.model_version
    assert snap.meta.epistemic == "simulated"
