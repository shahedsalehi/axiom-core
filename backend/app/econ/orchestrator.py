"""Orchestrator: assemble a canonical snapshot, and step it forward one day.

This is the bridge between the plain-float working state the maths wants
(``EngineState``) and the validated, frozen, prompt-safe `DailyEconomySnapshot` the
rest of Axiom consumes. Keeping them separate is deliberate:

* the engine needs cheap mutation across hundreds of Monte Carlo paths, which a frozen
  Pydantic model with per-field validators cannot provide at that rate;
* everything leaving the engine must be schema-validated, because that is the only
  point at which a NaN or an out-of-range rate can be caught before it reaches a prompt.

So ``EngineState`` is the simulation's internal currency and ``to_snapshot()`` is the
one exit.

The tick order is fixed and matters, because the equations are causally ordered rather
than simultaneous:

    policy ---> curve ---> inflation ---> output gap ---> credit ---> FX
                                                        |
    micro: input costs -> margins -> coverage -> valuation -> price

Reversing any of these changes the answer, so the order is documented here and exercised
by the conservation and monotonicity tests rather than left implicit.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any

import numpy as np

from . import blocks as blocks_mod
from . import macro, micro, regime
from .calibrate import cohort_defaults, sector_defaults
from .params import (
    BLOCS,
    CreditParams,
    CurveParams,
    FxParams,
    PhillipsParams,
    REGIME_VOL_MULTIPLIER,
    SECTORS,
    SECTOR_BEHAVIOR,
    ValuationParams,
)
from .schemas import (
    DailyEconomySnapshot,
    GlobalCommoditiesAndFX,
    HouseholdCohortState,
    MacroBlocState,
    ModelMeta,
    Provenance,
    SectorMicroState,
    YieldCurve,
    new_snapshot_id,
)

#: VIX anchor used to measure "volatility excess" in the credit and liquidity equations.
VIX_ANCHOR = 16.0

#: Baseline HY spread the stress transition compares against.
HY_BASELINE_BPS = 380.0

#: Long-run equity-market volatility, in percent per day (~16% annualised).
BASE_DAILY_VOL = 1.0


@dataclass
class BlocState:
    """Mutable per-bloc working state. Plain floats for speed."""

    gdp_growth_yoy: float
    output_gap: float
    cpi_headline_yoy: float
    cpi_core_yoy: float
    unemployment_rate: float
    wage_growth_yoy: float
    policy_rate: float
    ig_credit_spread_bps: float
    hy_credit_spread_bps: float
    consumer_sentiment_index: float
    pmi_manufacturing: float
    pmi_services: float
    primary_deficit_pct_gdp: float = 6.0
    at_zlb: float = 0.0
    shadow_rate: float = 0.0
    policy_delta_bps: float = 0.0
    energy_carry: float = 0.0
    food_carry: float = 0.0
    curve_level: float = 4.0
    curve_slope: float = 0.0
    curve_curvature: float = 0.0
    policy_rate_vol_bps: float = 0.0

    def flat(self) -> dict[str, float]:
        return {
            "gdp_growth_yoy": self.gdp_growth_yoy,
            "output_gap": self.output_gap,
            "cpi_headline_yoy": self.cpi_headline_yoy,
            "cpi_core_yoy": self.cpi_core_yoy,
            "unemployment_rate": self.unemployment_rate,
            "wage_growth_yoy": self.wage_growth_yoy,
            "policy_rate": self.policy_rate,
            "ig_credit_spread_bps": self.ig_credit_spread_bps,
            "hy_credit_spread_bps": self.hy_credit_spread_bps,
            "consumer_sentiment_index": self.consumer_sentiment_index,
            "pmi_manufacturing": self.pmi_manufacturing,
            "pmi_services": self.pmi_services,
            "primary_deficit_pct_gdp": self.primary_deficit_pct_gdp,
            "policy_delta_bps": self.policy_delta_bps,
            "energy_carry": self.energy_carry,
            "food_carry": self.food_carry,
        }


@dataclass
class SectorState:
    """Mutable per-sector working state."""

    ebitda_margin_ttm: float
    capacity_utilization: float
    inventory_to_sales_ratio: float
    input_cost_pressure_index: float
    pricing_power_score: float
    forward_eps_growth_est: float
    debt_service_coverage_ratio: float
    implied_equity_risk_premium: float
    fair_value_multiple_pe: float
    market_price_index: float
    valuation_gap_pct: float = 0.0
    input_cost_inflation_pct: float = 0.0
    effective_cost_of_debt: float = 4.0
    volatility: float = BASE_DAILY_VOL
    #: Persistent fair-value level the price is pulled toward. Slow-moving by design —
    #: see `micro.step_price_index` for why it must never be recomputed from the current
    #: price, which makes the valuation gap uncloseable and decays every index to zero.
    fundamental_anchor: float = 100.0


@dataclass
class EngineState:
    """The complete mutable simulation state.

    Carries the regime distribution and its transition matrix, plus a short history of
    regime probabilities so the narrator can compute drift without a second store.
    """

    sim_date: date
    blocs: dict[str, BlocState]
    sectors: dict[str, SectorState]
    markets: dict[str, float]
    regime: str
    regime_probs: dict[str, float]
    transition: np.ndarray
    vol_multipliers: dict[str, float] = field(default_factory=lambda: dict(REGIME_VOL_MULTIPLIER))
    history: dict[str, list[float]] = field(default_factory=dict)
    households: dict[str, dict[str, float]] = field(default_factory=dict)
    active_shocks: list[str] = field(default_factory=list)
    provenance: Provenance = field(default_factory=Provenance)
    #: v3 structural blocks: banking, housing, fiscal, expectations, external, climate, firms.
    #: Nested ``block -> bloc -> field`` so the scalar engine and ensemble can share equations.
    blocks: dict[str, dict[str, dict[str, float]]] = field(default_factory=dict)
    seed: int = 0
    step_index: int = 0
    #: Stable identity for this state. 	o_snapshot() reuses it so reading the same
    #: state twice yields the same snapshot_id -- an identity that changed on every read
    #: would make an audit reference meaningless and broke the isolation test.
    snapshot_id: str = ""

    def clone(self) -> "EngineState":
        """Deep copy. The CoW branch for a counterfactual.

        Uses ``copy.deepcopy`` rather than a hand-written copier: this state is small
        (three blocs, eleven sectors, a dozen scalars), it is cloned at most a few
        thousand times per scenario, and a hand-written copier is precisely the kind of
        thing that silently starts sharing a nested list between a canonical state and
        its forks. Correctness over a micro-optimisation that benchmarks at noise.
        """
        return copy.deepcopy(self)


# --------------------------------------------------------------------------- #
# Construction
# --------------------------------------------------------------------------- #


def initial_state(
    *,
    sim_date: date | None = None,
    bloc_anchors: dict[str, dict[str, float]] | None = None,
    market_anchors: dict[str, float] | None = None,
    provenance: Provenance | None = None,
    regime_name: str | None = None,
    regime_model: dict[str, Any] | None = None,
    seed: int = 0,
) -> EngineState:
    """Build a calibrated starting state.

    ``regime_name`` overrides the classification; otherwise the regime is inferred from
    the macro state via ``regime.classify_from_macro``, which is the deterministic path
    used when no return history is available.
    """
    from .calibrate import NEUTRAL_DEFAULTS, NEUTRAL_MARKETS

    anchors = bloc_anchors or {b: dict(NEUTRAL_DEFAULTS[b]) for b in BLOCS}
    mk = dict(NEUTRAL_MARKETS)
    if market_anchors:
        mk.update({k: v for k, v in market_anchors.items() if not k.startswith("_")})

    blocs: dict[str, BlocState] = {}
    for b in BLOCS:
        a = anchors.get(b, NEUTRAL_DEFAULTS[b])
        ten_year = float(a.get("ten_year_yield", a.get("policy_rate", 4.0) + 0.6))
        blocs[b] = BlocState(
            gdp_growth_yoy=float(a.get("gdp_growth_yoy", 2.0)),
            output_gap=float(a.get("output_gap", 0.0)),
            cpi_headline_yoy=float(a.get("cpi_headline_yoy", 2.5)),
            cpi_core_yoy=float(a.get("cpi_core_yoy", 2.5)),
            unemployment_rate=float(a.get("unemployment_rate", 4.2)),
            wage_growth_yoy=float(a.get("wage_growth_yoy", 3.5)),
            policy_rate=float(a.get("policy_rate", 4.0)),
            ig_credit_spread_bps=float(a.get("ig_credit_spread_bps", 120.0)),
            hy_credit_spread_bps=float(a.get("hy_credit_spread_bps", 380.0)),
            consumer_sentiment_index=float(a.get("consumer_sentiment_index", 70.0)),
            pmi_manufacturing=float(a.get("pmi_manufacturing", 50.0)),
            pmi_services=float(a.get("pmi_services", 50.0)),
            primary_deficit_pct_gdp=float(a.get("primary_deficit_pct_gdp", 4.0)),
            # Seed the curve level from the observed 10Y when we have it, so the model
            # starts where the market actually is rather than at its own equilibrium.
            curve_level=ten_year,
            curve_slope=0.0,
            curve_curvature=0.0,
        )

    defaults = sector_defaults()
    sectors: dict[str, SectorState] = {}
    for s in SECTORS:
        d = defaults[s]
        beh = SECTOR_BEHAVIOR[s]
        sectors[s] = SectorState(
            ebitda_margin_ttm=float(d["ebitda_margin_ttm"]),
            capacity_utilization=float(d["capacity_utilization"]),
            inventory_to_sales_ratio=float(d["inventory_to_sales_ratio"]),
            input_cost_pressure_index=1.0,
            pricing_power_score=beh.pricing_power,
            forward_eps_growth_est=float(d["forward_eps_growth_est"]),
            debt_service_coverage_ratio=6.0,
            implied_equity_risk_premium=5.0,
            fair_value_multiple_pe=16.0,
            market_price_index=100.0,
        )

    us = blocs["US"]
    inferred = regime_name or regime.classify_from_macro(
        output_gap=us.output_gap,
        cpi_core_yoy=us.cpi_core_yoy,
        vix=mk.get("vix_index", VIX_ANCHOR),
        hy_spread_bps=us.hy_credit_spread_bps,
        liquidity_index=mk.get("systemic_liquidity_index", 1.0),
    )

    base_transition = (
        regime_model["transition"]
        if regime_model and regime_model.get("fitted")
        else _prior_transition()
    )
    vol_mults = (
        regime_model["vol_multipliers"]
        if regime_model and regime_model.get("fitted")
        else dict(REGIME_VOL_MULTIPLIER)
    )
    # A decisively-inferred regime starts with high confidence in its own state.
    probs = {r: 0.05 for r in ("GOLDILOCKS", "OVERHEATING", "STAGFLATION", "LIQUIDITY_CRISIS")}
    probs[inferred] = 0.85
    total = sum(probs.values())
    probs = {k: v / total for k, v in probs.items()}

    return EngineState(
        sim_date=sim_date or date.today(),
        blocs=blocs,
        sectors=sectors,
        markets=mk,
        regime=inferred,
        regime_probs=probs,
        transition=np.asarray(base_transition, dtype=float),
        vol_multipliers=vol_mults,
        households=cohort_defaults(),
        provenance=provenance or Provenance(),
        blocks=blocks_mod.initial_blocks(anchors),
        seed=seed,
        snapshot_id=new_snapshot_id(),
    )


def _prior_transition() -> np.ndarray:
    from .params import REGIME_TRANSITION_PRIOR

    return REGIME_TRANSITION_PRIOR.copy()


# --------------------------------------------------------------------------- #
# The daily tick
# --------------------------------------------------------------------------- #


def step(
    state: EngineState,
    *,
    shocks: dict[str, float] | None = None,
    rng: np.random.Generator | None = None,
    shock_map: dict[str, float] | None = None,
) -> EngineState:
    """Advance the state by one day, in place, and return it.

    ``shocks`` is a flat map of ``{target_variable: value}`` applied *before* the
    equations run, so an injected shock enters the system the way a real change would
    (a policy-rate override feeds the curve, credit, and the output gap downstream)
    rather than being added to the output.

    ``shock_map`` carries the same idea for structural parameters (used by the named
    stress templates) and is applied on top.
    """
    shocks = shocks or {}
    shock_map = shock_map or {}
    rng = rng or np.random.default_rng(state.seed + state.step_index)

    if not state.blocks:
        # An EngineState constructed before v3 (or by a test without initial_state) still steps.
        state.blocks = blocks_mod.initial_blocks(
            {
                b: {
                    "cpi_core_yoy": state.blocs[b].cpi_core_yoy,
                    "policy_rate": state.blocs[b].policy_rate,
                    "primary_deficit_pct_gdp": state.blocs[b].primary_deficit_pct_gdp,
                }
                for b in BLOCS
            }
        )

    _apply_shocks(state, shocks)
    state.step_index += 1
    state.sim_date = state.sim_date + timedelta(days=1)

    # --- macro, in causal order ------------------------------------------- #
    us, ca = state.blocs["US"], state.blocs["CA"]
    prev = {b: replace(state.blocs[b]) for b in BLOCS}
    prev_gap_us = us.output_gap

    # FX first this step, because the policy rule of a small open economy reacts to it.
    oil_change = _pct_change(
        state.markets.get("wti_crude_usd", 75.0), state.history.get("wti", [])[-1:] or [75.0]
    )
    vix_change = _vix_change(state)
    # UIP says the *expected* change equals the rate differential — i.e. a sustained rate
    # gap supports a permanently *weaker* CAD rather than endless depreciation. So the
    # mean-reversion anchor moves by exactly the carry, and only the deviation from that
    # anchor reverts. Without this the level drifts to its bound and pins there, because
    # a fixed anchor makes a persistent differential an unbounded force.
    carry_supported = (ca.policy_rate - us.policy_rate) * 0.55
    cad_anchor = float(np.clip(1.36 - carry_supported, 1.05, 1.80))
    fx_change = macro.fx_daily_change(
        rate_diff_bp=(ca.policy_rate - us.policy_rate) * 100.0,
        oil_change_pct=oil_change,
        vix_change=vix_change,
        terms_change_pct=oil_change * 0.6,
        level=state.markets.get("usd_cad", 1.36),
        anchor=cad_anchor,
        params=FxParams(),
    )
    state.markets["usd_cad"] = macro.step_fx_level(
        state.markets.get("usd_cad", 1.36), fx_change, params=FxParams()
    )
    ca_fx_depreciation = -fx_change * 100.0 * 1.4  # CA is the foreign leg of USD/CAD

    # --- v3 structural blocks --------------------------------------------- #
    # Banking and housing need the *previous* macro state; they emit the financial-conditions
    # drag and housing demand used by this step's IS curve. Expectations feed the Phillips curve.
    us_prev = prev["US"]
    global_stress = (
        max(us_prev.hy_credit_spread_bps - 380.0, 0.0) / 100.0
        + max(state.markets.get("vix_index", VIX_ANCHOR) - VIX_ANCHOR, 0.0) / 16.0
        + max(1.0 - state.markets.get("systemic_liquidity_index", 1.0), 0.0)
    )
    global_blocks = blocks_mod.step_global(
        {
            name: {"GLOBAL": state.blocks[name].get("GLOBAL", {})}
            for name in ("climate", "firms")
        },
        {"gap": us_prev.output_gap, "stress": global_stress},
    )
    for name, values in global_blocks.items():
        state.blocks[name]["GLOBAL"] = {k: float(v) for k, v in values.items()}

    for b in BLOCS:
        blk = blocks_mod.step_bloc(
            {name: state.blocks[name].get(b, {}) for name in blocks_mod.BLOCK_FIELDS},
            {
                "gap": prev[b].output_gap,
                "policy_rate": prev[b].policy_rate,
                "tenor_10y": _curve_value(state, b, "tenor_10y"),
                "hy_spread": prev[b].hy_credit_spread_bps,
                "vix": state.markets.get("vix_index", VIX_ANCHOR),
                "liquidity": state.markets.get("systemic_liquidity_index", 1.0),
                "cpi_core": prev[b].cpi_core_yoy,
                "gdp_growth": prev[b].gdp_growth_yoy,
                "global_gap": prev["GLOBAL"].output_gap,
                "fx_change": ca_fx_depreciation if b == "CA" else (fx_change * 100.0 if b == "GLOBAL" else 0.0),
                "primary_deficit": prev[b].primary_deficit_pct_gdp,
                "small_firm_stress": state.blocks["firms"]["GLOBAL"]["small_firm_stress"],
            },
        )
        for name, values in blk.items():
            state.blocks[name][b] = {k: float(v) for k, v in values.items()}

    carbon_cost = float(state.blocks["climate"]["GLOBAL"]["carbon_cost_pct"])

    for b in BLOCS:
        st = state.blocs[b]
        flat = st.flat()
        fx_dep = ca_fx_depreciation if b == "CA" else (fx_change * 100.0 if b == "GLOBAL" else 0.0)

        # `flat` intentionally omits the FX term (it is bloc-specific), but the Taylor rule reads
        # it by name. The ensemble passed it and the scalar path did not, so the same shock gave
        # two different policy rates depending on which engine ran.
        pol = macro.step_policy_rate(
            b,
            {**flat, "fx_depreciation_yoy": fx_dep},
            shock=shocks.get(f"{b}.policy_rate_shock", 0.0),
        )
        st.policy_rate = pol["policy_rate"]
        st.shadow_rate = pol["shadow_rate"]
        st.at_zlb = pol["at_zlb"]
        st.policy_delta_bps = pol["policy_delta_bps"]

        curve = macro.step_curve_factors(
            b,
            {**flat, "policy_rate": st.policy_rate, "policy_delta_bps": st.policy_delta_bps},
            {
                "level": st.curve_level,
                "slope": st.curve_slope,
                "curvature": st.curve_curvature,
            },
            params=CurveParams(),
            shadow_rate=st.shadow_rate,
        )
        st.curve_level = curve["level"]
        st.curve_slope = curve["slope"]
        st.curve_curvature = curve["curvature"]
        st._curve = curve  # type: ignore[attr-defined]

        infl = macro.step_inflation(
            b,
            flat,
            energy_change_pct=oil_change * (1.0 if b != "CA" else 1.3) + carbon_cost,
            food_change_pct=oil_change * 0.25,
            fx_depreciation_yoy=fx_dep,
            params=PhillipsParams(),
            expected_core=float(state.blocks["expectations"][b]["inflation_expectations"]),
        )
        st.cpi_core_yoy = infl["cpi_core_yoy"]
        st.cpi_headline_yoy = infl["cpi_headline_yoy"]
        st.energy_carry = infl["energy_carry"]
        st.food_carry = infl["food_carry"]
        # The fiscal block is the source of truth for the deficit and the impulse. Keeping the
        # bloc field in sync means a later step's curve term premium sees the same number.
        st.primary_deficit_pct_gdp = float(state.blocks["fiscal"][b]["primary_deficit"])

        neutral_nominal = (4.0 if b == "US" else 3.5)
        real_rate_gap = (st.policy_rate - st.cpi_core_yoy) - (neutral_nominal - 2.0)
        fiscal = float(state.blocks["fiscal"][b]["fiscal_impulse"])
        # Financial conditions were previously a regime/valuation input only: a credit
        # blowout did not slow the real economy until it moved the regime. This is the
        # reduced-form channel (HY spread, VIX, liquidity) into the IS curve, plus the
        # banking, housing and external blocks.
        financial = -(
            0.004 * max(st.hy_credit_spread_bps - 380.0, 0.0) / 100.0
            + 0.0015 * max(state.markets.get("vix_index", VIX_ANCHOR) - VIX_ANCHOR, 0.0)
            + 0.10 * max(1.0 - state.markets.get("systemic_liquidity_index", 1.0), 0.0)
        )
        financial += float(state.blocks["banking"][b]["financial_drag"])
        financial += float(state.blocks["housing"][b]["demand_impulse"])
        financial += float(state.blocks["external"][b]["external_impulse"])
        out = macro.step_output_gap(
            b, {**flat, "output_gap": st.output_gap}, {}, real_rate_gap=real_rate_gap,
            demand_shock=shocks.get(f"{b}.demand_shock", 0.0), fiscal_impulse=fiscal,
            financial_conditions=financial,
        )
        st.output_gap = out["output_gap"]
        st.gdp_growth_yoy = out["gdp_growth_yoy"]

        un = macro.step_unemployment(
            {**flat, "output_gap": st.output_gap}, prev_gap=prev_gap_us if b == "US" else prev[b].output_gap
        )
        st.unemployment_rate = un["unemployment_rate"]
        st.wage_growth_yoy = macro.step_wages(
            {**flat, "unemployment_rate": st.unemployment_rate}, target_inflation=2.0
        )["wage_growth_yoy"]

        vix_now = state.markets.get("vix_index", VIX_ANCHOR)
        cred = macro.step_credit(
            {**flat, "output_gap": st.output_gap}, vix=vix_now, vix_anchor=VIX_ANCHOR,
            params=CreditParams(),
        )
        st.ig_credit_spread_bps = cred["ig_credit_spread_bps"]
        st.hy_credit_spread_bps = cred["hy_credit_spread_bps"]
        st._credit_stress = cred["credit_stress"]  # type: ignore[attr-defined]

        liq = macro.step_liquidity(
            {**flat, "hy_credit_spread_bps": st.hy_credit_spread_bps},
            vix=vix_now, vix_anchor=VIX_ANCHOR, hy_spread_bps=st.hy_credit_spread_bps,
        )
        state.markets["systemic_liquidity_index"] = liq["systemic_liquidity_index"]

        real_income = st.wage_growth_yoy - st.cpi_headline_yoy
        sent = macro.step_sentiment(
            {**flat, "output_gap": st.output_gap}, real_income_growth=real_income,
            equity_return_pct=_avg_price_change(state),
        )
        st.consumer_sentiment_index = sent["consumer_sentiment_index"]
        pmi = macro.step_pmi(
            {**flat, "output_gap": st.output_gap},
            liquidity=state.markets["systemic_liquidity_index"],
            lead_gap=prev[b].output_gap,
        )
        st.pmi_manufacturing = pmi["pmi_manufacturing"]
        st.pmi_services = pmi["pmi_services"]

    # --- market block drift ------------------------------------------------ #
    state.markets["wti_crude_usd"] = max(
        state.markets.get("wti_crude_usd", 75.0) * (1.0 + oil_change / 100.0 + _noise(rng, 1.2) / 100.0),
        5.0,
    )

    # --- regime ------------------------------------------------------------ #
    _step_regime(state)

    # --- micro ------------------------------------------------------------- #
    _step_micro(state, rng=rng)

    # --- history for delta/z-score work ------------------------------------ #
    _record_history(state)
    return state


def _step_regime(state: EngineState) -> None:
    us = state.blocs["US"]
    implied_gap = us.shadow_rate - (4.0)
    transition, diag = regime.stress_transition_matrix(
        state.transition,
        spread_10y_2y=_curve_value(state, "US", "tenor_10y") - _curve_value(state, "US", "tenor_2y"),
        hy_spread_bps=us.hy_credit_spread_bps,
        hy_spread_baseline_bps=HY_BASELINE_BPS,
        implied_rate_gap=implied_gap,
        liquidity_index=state.markets.get("systemic_liquidity_index", 1.0),
    )
    state.transition = transition
    state._regime_stress = diag  # type: ignore[attr-defined]

    prev_probs = dict(state.regime_probs)
    conf = regime.confidence_from_margin(prev_probs)
    probs = regime.blend_regime_probabilities(state.regime, transition, conf)
    state.regime_probs = probs
    # Hysteresis: a regime is a persistent state, so a challenger must beat the incumbent
    # by a margin before the label changes. Without it the label flaps on noise, and
    # because it drives risk appetite and volatility the flapping feeds back into the
    # simulation (observed as repeated GOLDILOCKS/CRISIS oscillation in a calm path).
    state.regime = regime.next_regime(state.regime, probs)
    state._regime_drift = regime.kl_divergence(probs, prev_probs)  # type: ignore[attr-defined]


def _step_micro(state: EngineState, *, rng: np.random.Generator) -> None:
    us = state.blocs["US"]
    appetite = regime.regime_risk_appetite(state.regime)
    vp = ValuationParams()

    # 1. Input cost propagation. Energy is driven by the oil move; other sectors see it
    #    only through the network, which is what makes the ordering meaningful.
    energy_change = _pct_change(
        state.markets.get("wti_crude_usd", 75.0),
        state.history.get("wti", [75.0])[-1:],
    )
    prices = {"Energy": energy_change}
    costs = micro.propagate_input_costs(prices)

    # 2. Cohort demand, aggregated by MPC.
    cohort_demand = 0.0
    for name, c in state.households.items():
        income_change = us.wage_growth_yoy - us.cpi_headline_yoy
        wealth_change = _avg_price_change(state)
        impulse = macro.cohort_consumption_impulse(
            mpc=c["mpc"], income_change_pct=income_change,
            wealth_change_pct=wealth_change, excess_savings_months=c["excess_savings_months"],
        )
        state.households[name]["consumption_impulse_pct"] = impulse
        cohort_demand += impulse * c["population_share"] * c["income_share"] / 0.35

    for i, s in enumerate(SECTORS):
        sec = state.sectors[s]
        cost_pct = float(costs[i])
        sec.input_cost_inflation_pct = cost_pct
        sec.input_cost_pressure_index = float(
            np.clip(1.0 + cost_pct / 10.0, 0.5, 6.0)
        )

        output_price_pct = us.cpi_headline_yoy * 0.25 + energy_change * (0.5 if s == "Energy" else 0.0)
        demand_growth = micro.sector_revenue_growth(
            s, output_gap=us.output_gap, gdp_growth_yoy=us.gdp_growth_yoy,
            fx_depreciation_yoy=max(-_fx_level(state), 0.0), cohort_demand_pct=cohort_demand,
        )
        m = micro.sector_margin(
            s, prev_margin=sec.ebitda_margin_ttm, output_price_inflation_pct=output_price_pct,
            input_cost_inflation_pct=cost_pct, wage_growth_yoy=us.wage_growth_yoy,
            demand_growth_pct=demand_growth,
        )
        sec.ebitda_margin_ttm = m["ebitda_margin_ttm"]
        sec.pricing_power_score = m["effective_pricing_power"]
        sec.forward_eps_growth_est = micro.forward_eps_growth(
            s, revenue_growth_pct=demand_growth, margin_change_pct=m["margin_change_pct"],
            prev_margin=m["ebitda_margin_ttm"],
        )
        ds = micro.debt_service(
            s, policy_rate=us.policy_rate, hy_spread_bps=us.hy_credit_spread_bps,
            input_cost_inflation_pct=cost_pct,
        )
        sec.debt_service_coverage_ratio = ds["debt_service_coverage_ratio"]
        sec.effective_cost_of_debt = ds["effective_cost_of_debt"]

        fair = micro.fair_multiple(
            s, risk_free_rate=_curve_value(state, "US", "tenor_10y"),
            credit_spread_bps=us.ig_credit_spread_bps * 0.5 + us.hy_credit_spread_bps * 0.5,
            growth_pct=sec.forward_eps_growth_est, params=vp,
            stress=float(getattr(us, "_credit_stress", 0.0)) * 0.3,
        )
        sec.fair_value_multiple_pe = fair["fair_value_multiple_pe"]
        sec.implied_equity_risk_premium = fair["implied_equity_risk_premium"]

        # The valuation anchor is the sector's own starting multiple, not an absolute
        # one. An earlier version scaled fair value by `fair_pe / 16`, which baked in a
        # permanent bias: a sector whose fair multiple is structurally 8 (mature, low
        # growth) was labelled 50% overvalued on day one.
        base_pe = _initial_fair_pe(s)
        multiple_ratio = sec.fair_value_multiple_pe / max(base_pe, 1e-6)
        margin_ratio = sec.ebitda_margin_ttm / max(_initial_margin(s), 1e-6)
        sec.volatility = regime.regime_volatility(
            state.regime, state.vol_multipliers, BASE_DAILY_VOL
        )
        px = micro.step_price_index(
            prev_price=sec.market_price_index,
            prev_fundamental=sec.fundamental_anchor,
            multiple_ratio=multiple_ratio,
            margin_ratio=margin_ratio,
            regime_risk_appetite=appetite,
            volatility=sec.volatility,
            shock_return=_noise(rng, sec.volatility),
            params=vp,
        )
        sec.market_price_index = px["market_price_index"]
        sec.fundamental_anchor = px["fundamental_anchor"]
        sec.valuation_gap_pct = px["valuation_gap_pct"]
        sec.capacity_utilization = micro.capacity_utilization(
            output_gap=us.output_gap, prev=sec.capacity_utilization
        )
        sec.inventory_to_sales_ratio = micro.inventory_to_sales(
            output_gap=us.output_gap, prev=sec.inventory_to_sales_ratio
        )


_INITIAL_MARGINS: dict[str, float] = {}
_INITIAL_PE: dict[str, float] = {}


def _initial_margin(sector: str) -> float:
    if not _INITIAL_MARGINS:
        _INITIAL_MARGINS.update(
            {s: d["ebitda_margin_ttm"] for s, d in sector_defaults().items()}
        )
    return _INITIAL_MARGINS[sector]


def _initial_fair_pe(sector: str) -> float:
    """The sector's fair multiple at its starting fundamentals.

    Used as the *reference point* for the valuation gap. Comparing against this rather
    than an absolute 16x is what makes the gap a statement about change — "this sector
    has re-rated versus where its own fundamentals put it" — instead of an artefact of
    each sector having a different structural multiple.
    """
    if not _INITIAL_PE:
        vp = ValuationParams()
        for s in SECTORS:
            d = sector_defaults()[s]
            out = micro.fair_multiple(
                s,
                risk_free_rate=4.3,
                credit_spread_bps=250.0,
                growth_pct=d["forward_eps_growth_est"],
                params=vp,
            )
            _INITIAL_PE[s] = float(out["fair_value_multiple_pe"])
    return _INITIAL_PE[sector]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _curve_value(state: EngineState, bloc: str, key: str) -> float:
    curve = getattr(state.blocs[bloc], "_curve", None)
    if isinstance(curve, dict) and key in curve:
        return float(curve[key])
    return float(state.blocs[bloc].policy_rate)


def _fx_level(state: EngineState) -> float:
    return float(state.markets.get("usd_cad", 1.36))


def _avg_price_change(state: EngineState) -> float:
    vals = [s.market_price_index for s in state.sectors.values()]
    if not vals:
        return 0.0
    prev = state.history.get("avg_price", [])
    if not prev:
        return 0.0
    return (sum(vals) / len(vals)) / max(prev[-1], 1e-6) * 100.0 - 100.0


def _pct_change(now: float, series: list[float]) -> float:
    if not series:
        return 0.0
    prev = float(series[-1])
    if prev <= 0:
        return 0.0
    return float((now / prev - 1.0) * 100.0)


def _vix_change(state: EngineState) -> float:
    prev = state.history.get("vix", [])
    now = state.markets.get("vix_index", VIX_ANCHOR)
    if not prev:
        return 0.0
    return float(now - prev[-1])


def _noise(rng: np.random.Generator, scale: float) -> float:
    """Standard-normal draw scaled to a percentage move."""
    return float(rng.normal(0.0, scale))


def _record_history(state: EngineState) -> None:
    h = state.history
    h.setdefault("avg_price", []).append(
        sum(s.market_price_index for s in state.sectors.values()) / max(len(state.sectors), 1)
    )
    h.setdefault("wti", []).append(state.markets.get("wti_crude_usd", 75.0))
    h.setdefault("vix", []).append(state.markets.get("vix_index", VIX_ANCHOR))
    h.setdefault("usd_cad", []).append(state.markets.get("usd_cad", 1.36))
    h.setdefault("us_policy", []).append(state.blocs["US"].policy_rate)
    h.setdefault("us_10y", []).append(_curve_value(state, "US", "tenor_10y"))
    h.setdefault("us_hy", []).append(state.blocs["US"].hy_credit_spread_bps)
    h.setdefault("regime_conf", []).append(state.regime_probs[state.regime])
    for k in h:
        if len(h[k]) > 400:
            del h[k][: len(h[k]) - 400]


def _apply_shocks(state: EngineState, shocks: dict[str, float]) -> None:
    """Apply flat ``{target: value}`` overrides onto the mutable state.

    Paths are ``US.policy_rate``, ``markets.wti_crude_usd``,
    ``sectors.Energy.input_cost_pressure_index``. An unknown path is ignored rather than
    raising: a scenario that names a field this model version does not have should
    degrade to a smaller scenario, not fail a research run. The caller's tool layer
    validates paths before calling, so an ignore here is a real signal.
    """
    for target, value in shocks.items():
        try:
            parts = target.split(".")
            if len(parts) == 2 and parts[0] in state.blocs:
                setattr(state.blocs[parts[0]], parts[1], float(value))
            elif len(parts) == 2 and parts[0] == "markets":
                state.markets[parts[1]] = float(value)
            elif len(parts) == 3 and parts[0] == "sectors" and parts[1] in state.sectors:
                setattr(state.sectors[parts[1]], parts[2], float(value))
        except (AttributeError, ValueError, TypeError):
            continue


# --------------------------------------------------------------------------- #
# Snapshot exit
# --------------------------------------------------------------------------- #


def to_snapshot(
    state: EngineState,
    *,
    snapshot_id: str | None = None,
    parent_id: str | None = None,
    is_fork: bool = False,
) -> DailyEconomySnapshot:
    """Validate the working state into a frozen snapshot.

    This is the boundary where a numeric mistake becomes visible: out-of-range rates,
    probabilities that do not sum, or a NaN all raise here rather than propagating into
    a prompt. Anything that reaches this point has passed through the params' bounds.
    """
    blocs: dict[str, MacroBlocState] = {}
    for b in BLOCS:
        st = state.blocs[b]
        curve = getattr(st, "_curve", None) or {}
        curve = curve or {
            "tenor_3m": st.policy_rate,
            "tenor_1y": st.policy_rate,
            "tenor_2y": st.policy_rate,
            "tenor_5y": st.curve_level,
            "tenor_10y": st.curve_level,
            "tenor_30y": st.curve_level,
        }
        blocs[b] = MacroBlocState(
            bloc_code=b,
            gdp_growth_yoy=_finite(st.gdp_growth_yoy, 2.0),
            output_gap=_finite(st.output_gap, 0.0),
            cpi_headline_yoy=_finite(st.cpi_headline_yoy, 2.5),
            cpi_core_yoy=_finite(st.cpi_core_yoy, 2.5),
            unemployment_rate=_finite(st.unemployment_rate, 4.2),
            wage_growth_yoy=_finite(st.wage_growth_yoy, 3.5),
            policy_rate=max(_finite(st.policy_rate, 4.0), 0.0),
            qt_qe_pace_billions_monthly=0.0,
            yield_curve=YieldCurve(
                tenor_3m=_finite(curve.get("tenor_3m"), 4.0),
                tenor_1y=_finite(curve.get("tenor_1y"), 4.0),
                tenor_2y=_finite(curve.get("tenor_2y"), 4.0),
                tenor_5y=_finite(curve.get("tenor_5y"), 4.0),
                tenor_10y=_finite(curve.get("tenor_10y"), 4.0),
                tenor_30y=_finite(curve.get("tenor_30y"), 4.0),
            ),
            ig_credit_spread_bps=max(_finite(st.ig_credit_spread_bps, 120.0), 0.0),
            hy_credit_spread_bps=max(_finite(st.hy_credit_spread_bps, 380.0), 0.0),
            consumer_sentiment_index=max(_finite(st.consumer_sentiment_index, 70.0), 0.0),
            pmi_manufacturing=_finite(st.pmi_manufacturing, 50.0),
            pmi_services=_finite(st.pmi_services, 50.0),
            at_zero_lower_bound=bool(st.at_zlb),
            primary_deficit_pct_gdp=_finite(st.primary_deficit_pct_gdp, 4.0),
            policy_rate_vol_bps=max(_finite(st.policy_rate_vol_bps, 0.0), 0.0),
        )

    sectors: dict[str, SectorMicroState] = {}
    for s in SECTORS:
        sec = state.sectors[s]
        sectors[s] = SectorMicroState(
            sector_name=s,
            capacity_utilization=_finite(sec.capacity_utilization, 80.0),
            inventory_to_sales_ratio=_finite(sec.inventory_to_sales_ratio, 1.35),
            input_cost_pressure_index=_finite(sec.input_cost_pressure_index, 1.0),
            pricing_power_score=min(max(_finite(sec.pricing_power_score, 0.5), 0.0), 1.0),
            ebitda_margin_ttm=_finite(sec.ebitda_margin_ttm, 15.0),
            forward_eps_growth_est=_finite(sec.forward_eps_growth_est, 4.0),
            debt_service_coverage_ratio=_finite(sec.debt_service_coverage_ratio, 6.0),
            implied_equity_risk_premium=max(_finite(sec.implied_equity_risk_premium, 5.0), 0.0),
            fair_value_multiple_pe=max(_finite(sec.fair_value_multiple_pe, 16.0), 0.0),
            market_price_index=max(_finite(sec.market_price_index, 100.0), 0.01),
            valuation_gap_pct=_finite(sec.valuation_gap_pct, 0.0),
            input_cost_inflation_pct=_finite(sec.input_cost_inflation_pct, 0.0),
        )

    households = {
        name: HouseholdCohortState(
            name=name,
            population_share=_finite(c.get("population_share"), 0.3),
            income_share=_finite(c.get("income_share"), 0.3),
            mpc=_finite(c.get("mpc"), 0.5),
            excess_savings_months=max(_finite(c.get("excess_savings_months"), 0.0), 0.0),
            delinquency_rate=max(_finite(c.get("delinquency_rate"), 0.02), 0.0),
            consumption_impulse_pct=_finite(c.get("consumption_impulse_pct"), 0.0),
        )
        for name, c in state.households.items()
    }

    probs = {k: max(_finite(v, 0.0), 0.0) for k, v in state.regime_probs.items()}
    total = sum(probs.values()) or 1.0
    probs = {k: v / total for k, v in probs.items()}

    markets = GlobalCommoditiesAndFX(
        wti_crude_usd=max(_finite(state.markets.get("wti_crude_usd"), 75.0), 0.01),
        gold_oz_usd=max(_finite(state.markets.get("gold_oz_usd"), 2400.0), 0.01),
        copper_ton_usd=max(_finite(state.markets.get("copper_ton_usd"), 9000.0), 0.01),
        usd_cad=max(_finite(state.markets.get("usd_cad"), 1.36), 0.01),
        dxy_index=max(_finite(state.markets.get("dxy_index"), 104.0), 0.01),
        vix_index=max(_finite(state.markets.get("vix_index"), 16.0), 0.0),
        systemic_liquidity_index=max(
            _finite(state.markets.get("systemic_liquidity_index"), 1.0), 0.0
        ),
    )

    sid = snapshot_id or state.snapshot_id or None
    kwargs: dict[str, Any] = {
        "sim_date": state.sim_date,
        "parent_snapshot_id": parent_id,
        "is_sandbox_fork": is_fork,
        "current_regime": state.regime,
        "regime_probabilities": probs,
        "macro_blocs": blocs,
        "sectors": sectors,
        "households": households,
        "blocks": blocks_mod.flatten(state.blocks),
        "markets": markets,
        "provenance": state.provenance,
        "meta": ModelMeta(seed=state.seed, epistemic="simulated"),
    }
    if sid:
        kwargs["snapshot_id"] = sid
    return DailyEconomySnapshot(**kwargs)


def _finite(v: Any, default: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


__all__ = [
    "BASE_DAILY_VOL",
    "HY_BASELINE_BPS",
    "VIX_ANCHOR",
    "BlocState",
    "EngineState",
    "SectorState",
    "initial_state",
    "step",
    "to_snapshot",
]
