"""Macro engine: the top-down DSGE core.

Pure functions over a plain state dict — no I/O, no LLM, no store. That is what makes
the whole model unit-testable and fast enough to run 1000 Monte Carlo paths inside a
tool call.

The equations are the spec's (§2.1), with three engineering decisions that matter more
than the algebra:

**1. Damping is applied to the state, not just the rate.** The spec's guardrail (§8.2)
asks for soft sigmoid/tanh damping so a 252-day rollout cannot explode. Doing that only
on the policy rate is not enough, because the instability lives in the *feedback loop*:
inflation raises rates, rates raise the output gap negatively, a negative gap raises
inflation further in a stagflation regime. So ``damp()`` is applied to every state
variable whose equation has positive feedback, as a smooth saturation that is
*continuous at the boundary* (an exponential tail rather than a hard clamp) so the
numerical behaviour stays differentiable and no test sees a discontinuity.

**2. The ZLB is a state, and it is reported.** When the rate is pinned at zero the
model sets ``at_zero_lower_bound`` and the Taylor rule is asked for what it *wanted*
(``shadow_rate``) versus what it could do. Without that distinction, a ZLB period looks
identical to an accommodative one, and the agent would conclude the central bank has
room when it does not.

**3. Every function returns what changed, not only the new level.** The narrator and
the tools need deltas; recomputing them by differencing snapshots is how sign errors
hide. ``step_bloc`` returns both levels and deltas from one pass.

Sign conventions are stated at each equation and pinned by tests, because the FX carry
term and the output-gap term in the Phillips curve are both easy to invert and would
silently produce a plausible, backwards world.
"""

from __future__ import annotations

import math

import numpy as np

from .params import (
    BLOC_POLICY,
    CreditParams,
    CurveParams,
    FxParams,
    PhillipsParams,
    TENOR_LABELS,
    TENORS,
)

# --------------------------------------------------------------------------- #
# Numeric helpers
# --------------------------------------------------------------------------- #


def damp(value: float, soft_limit: float, hard_limit: float) -> float:
    """Saturate ``value`` smoothly beyond ``soft_limit``, never exceeding ``hard_limit``.

    Inside the soft limit the value passes through untouched. Beyond it, the excess is
    compressed through a ``tanh`` that approaches ``hard_limit`` asymptotically, so the
    function is continuous and monotone everywhere — including at the boundary, which a
    naive ``np.clip`` is not (it introduces a kink that makes a rollout's response to a
    shock discontinuous and a monotonicity test unreliable).

    Used on inflation, output gaps, spreads and prices.
    """
    if soft_limit <= 0:
        return float(np.clip(value, -hard_limit, hard_limit))
    magnitude = abs(value)
    if magnitude <= soft_limit:
        return float(value)
    excess = magnitude - soft_limit
    room = max(hard_limit - soft_limit, 1e-9)
    compressed = soft_limit + room * math.tanh(excess / room)
    return float(math.copysign(compressed, value))


def clamp(value: float, lo: float, hi: float) -> float:
    """Hard bound, for quantities with a genuine physical limit (a price cannot be <0)."""
    return float(min(max(value, lo), hi))


def _safe_div(a: float, b: float, default: float = 0.0) -> float:
    return float(a / b) if b else default


# --------------------------------------------------------------------------- #
# Monetary policy: inertia-smoothed Taylor rule with a ZLB
# --------------------------------------------------------------------------- #


def taylor_target(bloc: str, st: dict[str, float], *, params_override: dict | None = None) -> float:
    """The *desired* policy rate before smoothing, i.e. the shadow rate.

    ``r* + pi + phi_pi*(pi - pi*) + phi_y*gap + phi_e*depreciation``

    Note this is the spec's formulation, where the nominal rate is built from the
    natural *real* rate plus realised inflation — not the textbook ``r* + pi* +
    phi_pi*(pi-pi*)``. It is kept as specified so the two documents agree, and because
    the difference is a constant that gets absorbed by calibration.
    """
    pol = BLOC_POLICY[bloc]
    t = pol.taylor if params_override is None else params_override
    infl = st["cpi_core_yoy"]
    gap = st["output_gap"]
    depreciation = st.get("fx_depreciation_yoy", 0.0)  # + means the domestic currency fell

    target = (
        pol.natural_rate
        + infl
        + t.phi_pi * (infl - pol.inflation_target)
        + t.phi_y * gap
        + t.phi_e * depreciation
    )
    return float(target)


def step_policy_rate(
    bloc: str,
    st: dict[str, float],
    *,
    shock: float = 0.0,
) -> dict[str, float]:
    """Advance the policy rate one day.

    Returns ``{policy_rate, shadow_rate, at_zlb, policy_delta_bps, policy_impulse}``.

    ``policy_impulse`` is what the *economy* feels: the realised change in the policy
    rate. During a ZLB episode the shadow rate can be deeply negative while the impulse
    is zero, which is exactly the information a naive model loses.
    """
    pol = BLOC_POLICY[bloc]
    prev = st["policy_rate"]
    shadow = taylor_target(bloc, st)

    desired = pol.taylor.rho * prev + (1.0 - pol.taylor.rho) * shadow + shock
    # The ZLB is a floor, not a clip on the shadow rate: the shadow rate keeps the
    # information about how much further the rule wanted to go.
    rate = max(0.0, desired)
    rate = clamp(rate, 0.0, 30.0)
    return {
        "policy_rate": rate,
        "shadow_rate": float(shadow),
        "at_zlb": 1.0 if rate <= 1e-9 else 0.0,
        "policy_delta_bps": (rate - prev) * 100.0,
        "policy_impulse": rate - prev,
    }


# --------------------------------------------------------------------------- #
# Yield curve: Nelson-Siegel-Svensson with dynamic factors
# --------------------------------------------------------------------------- #


def nss_loadings(tau: float, lam1: float, lam2: float) -> tuple[float, float, float]:
    """The three NSS factor loadings at tenor ``tau`` (years).

    Level is 1. Slope decays from 1 to 0. Curvature is the Svensson (two-lambda) form,
    which is what lets the belly of the curve move independently of both ends — the
    feature that makes a hiking cycle's flattening visible.
    """
    tau = max(float(tau), 1e-6)
    x1 = lam1 * tau
    x2 = lam2 * tau
    f1 = (1.0 - math.exp(-x1)) / x1
    f2 = (1.0 - math.exp(-x2)) / x2
    level = 1.0
    slope = f1
    curvature = (f1 - math.exp(-x1)) + (f2 - math.exp(-x2))
    return level, slope, curvature


def nss_rate(
    tau: float,
    level: float,
    slope: float,
    curv: float,
    *,
    params: CurveParams,
    term_premium_bps: float = 0.0,
) -> float:
    """The curve value at one tenor, in percent."""
    b0, b1, b2 = nss_loadings(tau, params.lambda1, params.lambda2)
    rate = level * b0 + slope * b1 + curv * b2 + term_premium_bps / 100.0
    return clamp(rate, params.min_rate, params.max_rate)


def term_premium_bps(tau: float, primary_deficit_pct_gdp: float, params: CurveParams) -> float:
    """A small, positive, tenor-scaling premium that widens with the fiscal position.

    Scaling with tenor is what produces the empirical fact that a fiscal deterioration
    steepens the curve rather than shifting it.
    """
    tenor_scale = math.sqrt(max(tau, 0.25) / 10.0)
    base = params.term_premium_base_bps * tenor_scale
    fiscal = params.term_premium_debt_sensitivity_bps * max(primary_deficit_pct_gdp, 0.0)
    return float(max(base + fiscal, 0.0))


def build_curve(
    *,
    level: float,
    slope: float,
    curv: float,
    policy_rate: float,
    primary_deficit_pct_gdp: float,
    params: CurveParams,
) -> dict[str, float]:
    """Assemble the six-tenor curve from the factors, with two structural guards.

    **Near-end anchoring.** A three-month bill *is* the policy rate for practical
    purposes; a curve fitted purely from level/slope/curvature factor loadings can drift
    its front point away from the actual overnight rate, which would be a nonsense the
    agent would then reason over ("the market expects no cuts" when it plainly does).
    So the short tenors are blended toward the policy rate with a weight that decays
    with maturity (half-life ~1.5y), and the factors take over beyond ~2y.

    **Monotonicity guard.** At extreme slopes the raw NSS form can put the 30-year
    *below* the 10-year, an inversion of the term structure at the long end that no
    real sovereign market delivers (it would be an arbitrage). The long end is therefore
    floored at the previous tenor plus a small positive carry, which is economically
    true and keeps the curve interpretable at any slope.
    """
    raw: list[float] = []
    for tau in TENORS:
        nss = nss_rate(
            tau, level, slope, curv,
            params=params,
            term_premium_bps=term_premium_bps(tau, primary_deficit_pct_gdp, params),
        )
        # Blend toward the policy rate at the front of the curve.
        w = math.exp(-tau / max(params.near_end_half_life_years, 1e-6))
        blended = w * policy_rate + (1.0 - w) * nss
        raw.append(clamp(blended, params.min_rate, params.max_rate))

    # Enforce a non-decreasing long end from 2Y out, keeping the front free to invert.
    for i in range(1, len(raw)):
        tau = TENORS[i]
        if tau >= 2.0:
            floor = raw[i - 1] + 0.01
            if raw[i] < floor:
                raw[i] = floor

    return {f"tenor_{lab.lower()}": v for lab, v in zip(TENOR_LABELS, raw)}


def step_curve_factors(
    bloc: str,
    st: dict[str, float],
    facts: dict[str, float],
    *,
    params: CurveParams,
    shadow_rate: float | None = None,
) -> dict[str, float]:
    """Update the level / slope / curvature factors and rebuild the curve.

    The dynamics are the economically-motivated part of the NSS model, and they key off
    the **Taylor-implied (shadow) rate**, not the realised policy rate. That choice is
    what makes the curve informative rather than mechanical:

      * **Level** anchors on the neutral nominal rate with partial pass-through from the
        stance. The ten-year prices an expected path over its life, so it moves a
        fraction of the way a policy rate does.
      * **Slope** tracks ``implied_rate - neutral``. Using the *implied* rate gives the
        right asymmetry in both directions: a central bank pinned at zero while the rule
        wants -3% produces a steeply inverted curve (the market prices eventual
        reflation and a long hold), while a genuinely restrictive stance (implied above
        neutral) produces a positively-sloped curve. Driving the slope off the *actual*
        rate instead gets the ZLB case exactly backwards.
      * **Curvature** responds to the policy-rate *change*, which is why a rapid hiking
        cycle bends the belly before the long end has moved.
    """
    pol = BLOC_POLICY[bloc]
    rate = st["policy_rate"]
    neutral = pol.natural_rate + pol.inflation_target
    implied = rate if shadow_rate is None else float(shadow_rate)

    anchor_level = neutral + pol.long_end_pass_through * (implied - neutral)
    lvl = facts["level"] + params.level_persistence * 0.20 * (anchor_level - facts["level"])
    lvl = clamp(lvl, params.min_rate, params.max_rate)

    target_slope = -params.slope_policy_weight * (implied - neutral)
    slope = facts["slope"] * 0.90 + 0.10 * target_slope
    slope = damp(slope, 3.0, 8.0)

    target_curv = params.curvature_policy_weight * st.get("policy_delta_bps", 0.0) / 100.0
    curv = facts["curvature"] * 0.85 + 0.15 * target_curv
    curv = damp(curv, 2.0, 6.0)

    curve = build_curve(
        level=lvl,
        slope=slope,
        curv=curv,
        policy_rate=rate,
        primary_deficit_pct_gdp=st.get("primary_deficit_pct_gdp", 0.0),
        params=params,
    )
    return {"level": lvl, "slope": slope, "curvature": curv, **curve}


# --------------------------------------------------------------------------- #
# Inflation: sticky-core Phillips curve + headline decomposition
# --------------------------------------------------------------------------- #


def step_inflation(
    bloc: str,
    st: dict[str, float],
    *,
    energy_change_pct: float,
    food_change_pct: float,
    fx_depreciation_yoy: float,
    params: PhillipsParams,
    expected_core: float | None = None,
) -> dict[str, float]:
    """Advance core and headline inflation.

    Core follows the NKPC. Headline is a weighted core + volatile components, where the
    volatile parts decay at their own rate rather than being re-drawn — a one-off oil
    spike should *leave* headline over ~25 days, which is the behaviour that makes
    "core vs headline" a distinction worth modelling at all.

    **Expectations are anchored, not purely adaptive.** A curve that sets
    ``E[pi] = pi_{t-1}`` is dynamically unstable: with beta near 1 and a negative output
    gap it spirals, and the first version of this model ran core inflation to -26% over
    120 days. That is not a stylised fact, it is a missing equation. Real inflation
    expectations are pinned by a credible central bank, so the expectation term is a
    blend of last period's realised rate and the target. This is the standard
    "anchored expectations" NKPC and it is what makes a disinflation converge on 2%
    instead of diverging.
    """
    pol = BLOC_POLICY[bloc]
    realized = st["cpi_core_yoy"]
    if expected_core is None:
        # Credibility weight: higher where the central bank's target is believed.
        anchor_weight = params.expectation_anchor
        expected_core = (1.0 - anchor_weight) * realized + anchor_weight * pol.inflation_target

    import_effect = params.gamma_import * pol.import_pass_through * fx_depreciation_yoy
    wage_effect = params.gamma_wage * st.get("wage_growth_yoy", 0.0)
    # The gap enters with a damping so an extreme gap cannot swamp the anchor.
    gap_term = params.kappa * damp(st["output_gap"], 8.0, 16.0)
    core = params.beta * expected_core + gap_term + wage_effect + import_effect
    core = damp(core, 8.0, 45.0)

    # Volatile components carry over with their own decay, so a shock is a flow that
    # fades rather than a level that persists.
    decay = 0.5 ** (1.0 / max(params.volatile_half_life_days, 1.0))
    energy_carry = st.get("energy_carry", 0.0) * decay + energy_change_pct
    food_carry = st.get("food_carry", 0.0) * decay + food_change_pct
    energy_carry = damp(energy_carry, 15.0, 60.0)
    food_carry = damp(food_carry, 12.0, 45.0)

    headline = (
        params.w_core * core
        + params.w_energy * energy_carry
        + params.w_food * food_carry
    )
    headline = damp(headline, 10.0, 60.0)
    return {
        "cpi_core_yoy": core,
        "cpi_headline_yoy": headline,
        "energy_carry": energy_carry,
        "food_carry": food_carry,
    }


# --------------------------------------------------------------------------- #
# Real economy: output gap (IS curve) and unemployment (Okun)
# --------------------------------------------------------------------------- #


def step_output_gap(
    bloc: str,
    st: dict[str, float],
    facts: dict[str, float],
    *,
    real_rate_gap: float,
    demand_shock: float = 0.0,
    fiscal_impulse: float = 0.0,
    financial_conditions: float = 0.0,
) -> dict[str, float]:
    """Advance the output gap.

    A reduced-form IS curve: the gap is persistent, is pushed by the *real* rate gap
    (policy rate minus neutral, i.e. the stance rather than the level), and is pulled by
    fiscal impulse and any exogenous demand shock. Using the real rate gap rather than
    the nominal rate is what makes a rate cut during high inflation contractionary —
    the mechanism the whole model exists to get right.
    """
    gap = st["output_gap"]
    persistence = 0.80
    rate_sensitivity = 0.12

    new_gap = (
        persistence * gap
        - rate_sensitivity * real_rate_gap
        + fiscal_impulse
        + demand_shock
        + financial_conditions
    )
    new_gap = damp(new_gap, 6.0, 20.0)
    return {"output_gap": new_gap, "gdp_growth_yoy": _gap_to_growth(new_gap)}


def _gap_to_growth(gap: float) -> float:
    """Map an output gap onto a year-over-year growth rate.

    Trend growth of 2% plus the change the gap implies. Deliberately simple and
    monotone: growth is a *reported* quantity here, and the gap is the state that
    carries the dynamics.
    """
    return clamp(2.0 + 1.8 * gap, -25.0, 35.0)


def step_unemployment(
    st: dict[str, float],
    *,
    prev_gap: float,
    okun: float = 0.45,
) -> dict[str, float]:
    """Okun's law: unemployment falls as the gap closes, asymmetrically.

    The asymmetry is real and matters: unemployment rises faster in a contraction than
    it falls in an expansion (the ``okun_up`` multiplier). A symmetric version makes
    labour-market damage look recoverable at a rate that flatters a downturn.
    """
    gap_change = st["output_gap"] - prev_gap
    okun_effect = -okun * gap_change
    multiplier = 1.35 if gap_change < 0 else 0.85
    rate = st["unemployment_rate"] + okun_effect * multiplier
    return {"unemployment_rate": clamp(rate, 0.5, 45.0)}


def step_wages(st: dict[str, float], *, target_inflation: float) -> dict[str, float]:
    """Wage growth: backward-looking on inflation, forward on slack.

    Wages are the slowest variable in the model and the reason a disinflation takes
    years. Tying them to *realised* inflation with high persistence reproduces that lag
    instead of assuming workers see the future.
    """
    persistence = 0.92
    wage = (
        persistence * st.get("wage_growth_yoy", 3.0)
        + (1.0 - persistence) * (target_inflation + 1.0)
        + 0.18 * (-st["unemployment_rate"] + 4.5) / 4.5
    )
    return {"wage_growth_yoy": clamp(wage, -5.0, 30.0)}


# --------------------------------------------------------------------------- #
# Credit spreads (non-linear in the cycle)
# --------------------------------------------------------------------------- #


def step_credit(
    st: dict[str, float],
    *,
    vix: float,
    vix_anchor: float,
    params: CreditParams,
) -> dict[str, float]:
    """HY/IG OAS as a convex function of stress.

    The spec asks for non-linearity and it is the single most important feature here:
    linear spread models tell you to buy credit right before it gaps. ``convexity``
    raises the stress term to a power > 1, so mild deteriorations barely move spreads
    while a genuine shock moves them violently.
    """
    gap = st["output_gap"]
    negative_gap = max(-gap, 0.0)
    vol_excess = max(vix - vix_anchor, 0.0) / max(vix_anchor, 1.0)

    stress = (negative_gap / 4.0) ** params.convexity + (vol_excess ** params.convexity)
    stress = float(min(stress, 12.0))

    # The multiplier on stress is what sets the scale of the credit response. It is 2.0
    # rather than 4.0 so an ordinary recession lands HY in the 400-600bp range and only a
    # genuine shock (deep gap AND a volatility spike) gaps it past 800bp, which is the
    # level that actually signals crisis.
    ig = params.ig_base_bps + params.ig_gap_sensitivity * stress * 2.0
    hy = params.hy_base_bps + params.hy_gap_sensitivity * stress * 2.0
    ig = clamp(ig, params.ig_min_bps, params.ig_max_bps)
    hy = clamp(hy, params.hy_min_bps, params.hy_max_bps)
    # HY can never be tighter than IG: an inverted seniority curve is a bug, not a state.
    hy = max(hy, ig + 40.0)

    # Smooth toward the target rather than jumping: spreads take days to reprice.
    return {
        "ig_credit_spread_bps": 0.75 * st.get("ig_credit_spread_bps", ig) + 0.25 * ig,
        "hy_credit_spread_bps": 0.75 * st.get("hy_credit_spread_bps", hy) + 0.25 * hy,
        "credit_stress": stress,
    }


# --------------------------------------------------------------------------- #
# FX: uncovered interest parity + commodity and risk premia
# --------------------------------------------------------------------------- #


def fx_daily_change(
    *,
    rate_diff_bp: float,
    oil_change_pct: float,
    vix_change: float,
    terms_change_pct: float,
    level: float,
    anchor: float,
    params: FxParams,
) -> float:
    """USD/CAD log change for one day.

    ``d_log(usdcad) = carry*(i_CA - i_US) + beta_oil*d_oil + beta_risk*d_vix
    + beta_terms*d_terms + mean_reversion*(anchor - level)``

    **The sign that must not be wrong:** a higher Canadian policy rate attracts capital
    into CAD, so USD/CAD *falls*. ``carry_weight`` is therefore negative against the
    ``(i_CA - i_US)`` differential. Written out and pinned by a test, because inverting
    it produces a model that is confidently backwards about every rate decision.
    """
    change = (
        params.carry_weight * (rate_diff_bp / 100.0)
        + params.beta_oil * (oil_change_pct / 100.0)
        + params.beta_risk * (vix_change / 100.0)
        + params.beta_terms * (terms_change_pct / 100.0)
        + params.mean_reversion * math.log(max(anchor, 1e-6) / max(level, 1e-6))
    )
    return float(np.clip(change, -params.max_daily_move, params.max_daily_move))


def step_fx_level(
    level: float,
    change: float,
    *,
    params: FxParams,
) -> float:
    """Apply a log change and keep the level inside a sane band."""
    new_level = level * math.exp(change)
    return clamp(new_level, params.min_level, params.max_level)


# --------------------------------------------------------------------------- #
# Liquidity stress
# --------------------------------------------------------------------------- #


def step_liquidity(
    st: dict[str, float],
    *,
    vix: float,
    vix_anchor: float,
    hy_spread_bps: float,
) -> dict[str, float]:
    """Systemic funding stress, 1.0 == normal.

    Driven by equity vol and by HY spread *velocity* (not level), because a funding
    squeeze is about the speed of repricing. Moves toward 1.0 with a half-life so stress
    decays rather than latching.
    """
    vol_component = max(vix - vix_anchor, 0.0) / max(vix_anchor, 1.0)
    prev_spread = st.get("hy_credit_spread_bps", hy_spread_bps)
    spread_velocity = max(hy_spread_bps - prev_spread, 0.0) / 100.0
    target = 1.0 + 0.85 * vol_component + 0.35 * spread_velocity
    current = st.get("systemic_liquidity_index", 1.0)
    blended = 0.80 * current + 0.20 * target
    return {"systemic_liquidity_index": clamp(blended, 0.5, 8.0)}


# --------------------------------------------------------------------------- #
# Consumers
# --------------------------------------------------------------------------- #


def step_sentiment(
    st: dict[str, float],
    *,
    real_income_growth: float,
    equity_return_pct: float,
) -> dict[str, float]:
    """Consumer sentiment: anchored to real income, jolted by the equity market.

    The asymmetry (bad news weighs more than good) is intentional and matches the
    survey literature, and it is why a market drawdown feeds through to spending faster
    than a rally does.
    """
    baseline = 72.0
    asym = 1.5 if equity_return_pct < 0 else 0.8
    target = (
        baseline
        + 4.0 * (real_income_growth - 1.5)
        + 0.55 * equity_return_pct * asym
        + 6.0 * st["output_gap"]
    )
    current = st.get("consumer_sentiment_index", baseline)
    blended = 0.90 * current + 0.10 * clamp(target, 10.0, 140.0)
    return {"consumer_sentiment_index": clamp(blended, 5.0, 160.0)}


def step_pmi(st: dict[str, float], *, liquidity: float, lead_gap: float) -> dict[str, float]:
    """Manufacturing and services PMI, centred on 50.

    Uses the *lagged* gap as the leading indicator, which is what a PMI is: a survey of
    intentions taken before the activity it predicts.
    """
    mfg_target = 50.0 + 6.0 * lead_gap - 4.0 * max(liquidity - 1.0, 0.0)
    svc_target = 50.0 + 5.0 * lead_gap - 3.0 * max(liquidity - 1.0, 0.0)
    mfg = 0.85 * st.get("pmi_manufacturing", 50.0) + 0.15 * mfg_target
    svc = 0.85 * st.get("pmi_services", 50.0) + 0.15 * svc_target
    return {
        "pmi_manufacturing": clamp(mfg, 25.0, 75.0),
        "pmi_services": clamp(svc, 25.0, 75.0),
    }


# --------------------------------------------------------------------------- #
# Cohort consumption (the MPC asymmetry)
# --------------------------------------------------------------------------- #


def cohort_consumption_impulse(
    *,
    mpc: float,
    income_change_pct: float,
    wealth_change_pct: float,
    excess_savings_months: float,
) -> float:
    """Consumption impulse for one cohort, in percent of baseline spend.

    A cohort spends ``mpc`` of an income change and a smaller share of a wealth change;
    excess savings are drawn down only when income falls (a buffer that cushions a
    shock but does not amplify a boom). This asymmetry is why the model's answer to
    "rate cut vs transfer" is not the same, which is a genuinely useful thing for the
    agent to be able to ask.
    """
    income_effect = mpc * income_change_pct
    wealth_effect = 0.12 * mpc * wealth_change_pct
    buffer = 0.0
    if income_change_pct < 0 and excess_savings_months > 0:
        drawdown = min(excess_savings_months, 0.5)
        buffer = -income_change_pct * mpc * drawdown / 12.0
    return float(income_effect + wealth_effect + buffer)


__all__ = [
    "clamp",
    "cohort_consumption_impulse",
    "damp",
    "fx_daily_change",
    "nss_loadings",
    "nss_rate",
    "step_credit",
    "step_curve_factors",
    "step_fx_level",
    "step_inflation",
    "step_liquidity",
    "step_output_gap",
    "step_pmi",
    "step_policy_rate",
    "step_sentiment",
    "step_unemployment",
    "step_wages",
    "taylor_target",
    "term_premium_bps",
]
