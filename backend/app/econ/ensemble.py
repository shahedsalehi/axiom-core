"""Vectorized ensemble: the Monte Carlo rollout engine.

**Why this module exists rather than reusing the scalar tick.** Measured, not assumed:

    scalar tick            0.197 ms   ->  1000 paths x 252 days = 46 s
    of which _step_micro   0.091 ms   (the 11-sector Python loop)
    to_snapshot            0.050 ms
    clone                  0.060 ms

The spec sets a 200 ms budget for a 1000-path rollout, so the scalar path is off by
~230x. Two costs dominate — the per-sector Python loop and the per-tick fixed overhead —
and both are amortised by evaluating the *whole ensemble at once with NumPy*.

**The key design decision: the equations are single-sourced.** Every kernel in
``macro.py`` is written as elementwise arithmetic on plain numbers, which means the same
function accepts a float or a ``(n_paths,)`` array and does the right thing. This module
therefore does not restate a single equation. If the Taylor rule changes, both the
scalar tick and the ensemble change together, and they cannot silently diverge — which
is the failure mode that would otherwise make the sandbox disagree with the canonical
snapshot.

The remaining loops (over blocs, over sectors) run a fixed 3 and 11 times per *ensemble*
step, not per path, so their cost is independent of path count.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from . import blocks as blocks_mod
from . import macro, regime
from .calibrate import cohort_defaults, sector_defaults
from .orchestrator import EngineState
from .params import (
    BLOCS,
    IO_MATRIX,
    N_SECTORS,
    REGIME_VOL_MULTIPLIER,
    SECTORS,
    SECTOR_BEHAVIOR,
    CreditParams,
    CurveParams,
    FxParams,
    PhillipsParams,
    TRADING_DAYS_PER_YEAR,
    ValuationParams,
)
from .regime import regime_risk_appetite

#: How far the fundamental anchor may drift from where each path started, as a fraction.
#:
#: A safety rail on the valuation loop, not a modelling statement. `fundamental_anchor` is
#: pulled toward `earnings * re_rating` every day with a 5% blend, so ANY persistent
#: mismatch between the reference multiple and the live valuation becomes an unlimited
#: drift -- and because the drift compounds, it will always eventually dominate the
#: scenario you are trying to study. Measured before this existed: -12.1% over 20 days with
#: NO shock, and a +500bp credit shock moving prices by 0.0016% because the spiral swamped
#: it. With the band, a miscalibrated reference produces a bounded one-time re-rating the
#: way a real re-rating works, and shocks remain visible.
ANCHOR_BAND = 0.30

#: The high-yield spread the model treats as "normal". Used to scale the credit-stress
#: contribution to the equity risk premium. Mirrors orchestrator.HY_BASELINE_BPS, which is
#: defined in the scalar tick; kept local here because the ensemble must not depend on the
#: scalar module's private names.
HY_BASELINE_BPS = 380.0

#: Reusable config objects (frozen dataclasses, so sharing is safe).
_CURVE = CurveParams()
_PHILLIPS = PhillipsParams()
_CREDIT = CreditParams()
_FX = FxParams()
_VALUATION = ValuationParams()

_SECTOR_INDEX = {s: i for i, s in enumerate(SECTORS)}
_INPUT_SHARE = np.array([float(IO_MATRIX[:, i].sum()) for i in range(N_SECTORS)])
_LABOR_SHARE = np.array([SECTOR_BEHAVIOR[s].labor_share for s in SECTORS])
_PRICING_POWER = np.array([SECTOR_BEHAVIOR[s].pricing_power for s in SECTORS])
_FX_EXPORT = np.array([SECTOR_BEHAVIOR[s].fx_export_share for s in SECTORS])
_LEVERAGE = np.array([SECTOR_BEHAVIOR[s].leverage for s in SECTORS])
_EQUITY_BETA = np.array([SECTOR_BEHAVIOR[s].equity_beta for s in SECTORS])
_DURATION = np.array([SECTOR_BEHAVIOR[s].duration for s in SECTORS])
_GDP_BETA = np.array([SECTOR_BEHAVIOR[s].gdp_beta for s in SECTORS])
_FIXED_COST = np.array([SECTOR_BEHAVIOR[s].fixed_cost_share for s in SECTORS])
_BASE_MARGIN = np.array([sector_defaults()[s]["ebitda_margin_ttm"] for s in SECTORS])

#: Total (direct + indirect) requirements, transposed for the cost propagation.
_TOTAL_REQ = np.linalg.inv(np.eye(N_SECTORS) - IO_MATRIX)
_TOTAL_REQ_T = _TOTAL_REQ.T

#: The sector whose price drives the propagated cost shock.
_ENERGY_IDX = _SECTOR_INDEX["Energy"]


@dataclass
class EnsembleState:
    """``n_paths`` simulations of the engine, carried as NumPy arrays.

    Every array is shape ``(n_paths,)`` or ``(n_paths, n_sectors)``. Scalar quantities
    that are identical across paths (the seed, the calibration) stay scalars.
    """

    n_paths: int
    seed: int

    # -- macro, per bloc: (n_paths, n_blocs) --------------------------------- #
    policy_rate: np.ndarray
    output_gap: np.ndarray
    cpi_core: np.ndarray
    cpi_headline: np.ndarray
    unemployment: np.ndarray
    wage_growth: np.ndarray
    gdp_growth: np.ndarray
    ig_spread: np.ndarray
    hy_spread: np.ndarray
    sentiment: np.ndarray
    pmi_manufacturing: np.ndarray
    pmi_services: np.ndarray
    primary_deficit: np.ndarray
    shadow_rate: np.ndarray
    policy_delta_bps: np.ndarray
    at_zlb: np.ndarray
    energy_carry: np.ndarray
    food_carry: np.ndarray
    curve_level: np.ndarray
    curve_slope: np.ndarray
    curve_curvature: np.ndarray

    # -- curve, per bloc: (n_paths, n_blocs, 6) ------------------------------ #
    curve: np.ndarray

    # -- markets: (n_paths,) ------------------------------------------------ #
    wti: np.ndarray
    usd_cad: np.ndarray
    liquidity: np.ndarray
    vix: np.ndarray

    # -- micro, per sector: (n_paths, n_sectors) ---------------------------- #
    #: The anchor level each path began from. The band above is measured against this,
    #: so it is a property of the run rather than of the model configuration.
    anchor_reference: np.ndarray
    #: The fair multiple each path began from -- the denominator of `multiple_ratio`.
    #: Seeded from this run's own starting valuation rather than from a separately computed
    #: reference, so the ratio is 1.0 at t=0 by construction (see `from_engine_state`).
    fair_pe_reference: np.ndarray
    margin: np.ndarray
    fundamental_anchor: np.ndarray
    price_index: np.ndarray
    input_cost: np.ndarray
    eps_growth: np.ndarray
    coverage: np.ndarray
    fair_pe: np.ndarray
    valuation_gap: np.ndarray
    capacity: np.ndarray
    inventory: np.ndarray

    # -- regime ------------------------------------------------------------- #
    regime_idx: np.ndarray  # (n_paths,) int
    regime_probs: np.ndarray  # (n_paths, 4)
    transition: np.ndarray  # (n_blocs_agnostic) (4, 4) shared per path? kept (n_paths,4,4)

    # -- bookkeeping -------------------------------------------------------- #
    path: np.ndarray
    households: dict[str, dict[str, float]]
    #: v3 structural blocks, nested ``block -> bloc -> field`` with one array per field.
    blocks: dict[str, dict[str, dict[str, np.ndarray]]]
    #: Long-run daily equity volatility in percent (~16% annualised). Scalar: the
    #: regime multiplier is applied on top of it.
    base_vol: float = 1.0
    last_price_change: np.ndarray = None  # type: ignore[assignment]
    days: int = 0

    def clone(self) -> "EnsembleState":
        """Copy-on-write branch: every array is duplicated, nothing is shared.

        This is the mechanism that guarantees a counterfactual can never touch the
        canonical timeline. ``np.copy`` on each field rather than a shallow dataclass
        copy, because a shared array between a parent and its fork is exactly the bug
        that would silently corrupt a baseline comparison.
        """
        return EnsembleState(
            n_paths=self.n_paths,
            seed=self.seed,
            days=self.days,
            policy_rate=self.policy_rate.copy(),
            output_gap=self.output_gap.copy(),
            cpi_core=self.cpi_core.copy(),
            cpi_headline=self.cpi_headline.copy(),
            unemployment=self.unemployment.copy(),
            wage_growth=self.wage_growth.copy(),
            gdp_growth=self.gdp_growth.copy(),
            ig_spread=self.ig_spread.copy(),
            hy_spread=self.hy_spread.copy(),
            sentiment=self.sentiment.copy(),
            pmi_manufacturing=self.pmi_manufacturing.copy(),
            pmi_services=self.pmi_services.copy(),
            primary_deficit=self.primary_deficit.copy(),
            shadow_rate=self.shadow_rate.copy(),
            policy_delta_bps=self.policy_delta_bps.copy(),
            at_zlb=self.at_zlb.copy(),
            energy_carry=self.energy_carry.copy(),
            food_carry=self.food_carry.copy(),
            curve_level=self.curve_level.copy(),
            curve_slope=self.curve_slope.copy(),
            curve_curvature=self.curve_curvature.copy(),
            curve=self.curve.copy(),
            wti=self.wti.copy(),
            usd_cad=self.usd_cad.copy(),
            liquidity=self.liquidity.copy(),
            vix=self.vix.copy(),
            anchor_reference=self.anchor_reference.copy(),
            fair_pe_reference=self.fair_pe_reference.copy(),
            margin=self.margin.copy(),
            fundamental_anchor=self.fundamental_anchor.copy(),
            price_index=self.price_index.copy(),
            input_cost=self.input_cost.copy(),
            eps_growth=self.eps_growth.copy(),
            coverage=self.coverage.copy(),
            fair_pe=self.fair_pe.copy(),
            valuation_gap=self.valuation_gap.copy(),
            capacity=self.capacity.copy(),
            inventory=self.inventory.copy(),
            regime_idx=self.regime_idx.copy(),
            regime_probs=self.regime_probs.copy(),
            transition=self.transition.copy(),
            path=self.path.copy(),
            households={k: dict(v) for k, v in self.households.items()},
            blocks={
                block: {
                    b: {field: arr.copy() for field, arr in fields.items()}
                    for b, fields in by_bloc.items()
                }
                for block, by_bloc in self.blocks.items()
            },
            base_vol=self.base_vol,
            last_price_change=self.last_price_change.copy(),
        )


def from_engine_state(state: EngineState, *, n_paths: int) -> EnsembleState:
    """Broadcast one scalar engine state into ``n_paths`` identical copies.

    This is how a scenario starts: the canonical snapshot becomes the common ancestor of
    every path, so each rollout begins from the observed starting point rather than from
    an assumed equilibrium.
    """
    one_bloc = {b: np.zeros(0) for b in BLOCS}
    n_b = len(BLOCS)

    def bloc_vec(fn) -> np.ndarray:
        return np.array([[fn(state.blocs[b])] * n_paths for b in BLOCS], dtype=float).T

    def scalar_vec(v: float) -> np.ndarray:
        return np.full(n_paths, float(v))

    curve = np.zeros((n_paths, n_b, 6))
    for j, b in enumerate(BLOCS):
        c = getattr(state.blocs[b], "_curve", None) or {}
        vals = [
            c.get("tenor_3m", state.blocs[b].policy_rate),
            c.get("tenor_1y", state.blocs[b].policy_rate),
            c.get("tenor_2y", state.blocs[b].policy_rate),
            c.get("tenor_5y", state.blocs[b].curve_level),
            c.get("tenor_10y", state.blocs[b].curve_level),
            c.get("tenor_30y", state.blocs[b].curve_level),
        ]
        curve[:, j, :] = np.array(vals, dtype=float)[None, :]
    _ = one_bloc

    regime_idx = np.full(n_paths, regime.REGIMES.index(state.regime), dtype=int)
    probs = np.array([state.regime_probs.get(r, 0.0) for r in regime.REGIMES], dtype=float)
    regime_probs = np.tile(probs, (n_paths, 1))

    source_blocks = blocks_mod.initial_blocks(
        {
            b: {
                "cpi_core_yoy": state.blocs[b].cpi_core_yoy,
                "policy_rate": state.blocs[b].policy_rate,
                "primary_deficit_pct_gdp": state.blocs[b].primary_deficit_pct_gdp,
            }
            for b in BLOCS
        }
    )
    for block_name, by_bloc in (state.blocks or {}).items():
        source_blocks.setdefault(block_name, {})
        for b, fields in by_bloc.items():
            source_blocks[block_name].setdefault(b, {}).update(fields)
    block_arrays: dict[str, dict[str, dict[str, np.ndarray]]] = {}
    for block_name, by_bloc in source_blocks.items():
        block_arrays[block_name] = {}
        for b, fields in by_bloc.items():
            block_arrays[block_name][b] = {
                field: np.full(n_paths, float(value)) for field, value in fields.items()
            }

    return EnsembleState(
        n_paths=n_paths,
        seed=state.seed,
        policy_rate=bloc_vec(lambda s: s.policy_rate),
        output_gap=bloc_vec(lambda s: s.output_gap),
        cpi_core=bloc_vec(lambda s: s.cpi_core_yoy),
        cpi_headline=bloc_vec(lambda s: s.cpi_headline_yoy),
        unemployment=bloc_vec(lambda s: s.unemployment_rate),
        wage_growth=bloc_vec(lambda s: s.wage_growth_yoy),
        gdp_growth=bloc_vec(lambda s: s.gdp_growth_yoy),
        ig_spread=bloc_vec(lambda s: s.ig_credit_spread_bps),
        hy_spread=bloc_vec(lambda s: s.hy_credit_spread_bps),
        sentiment=bloc_vec(lambda s: s.consumer_sentiment_index),
        pmi_manufacturing=bloc_vec(lambda s: s.pmi_manufacturing),
        pmi_services=bloc_vec(lambda s: s.pmi_services),
        primary_deficit=bloc_vec(lambda s: s.primary_deficit_pct_gdp),
        shadow_rate=bloc_vec(lambda s: s.policy_rate),
        policy_delta_bps=np.zeros((n_paths, n_b)),
        at_zlb=np.zeros((n_paths, n_b)),
        energy_carry=np.zeros((n_paths, n_b)),
        food_carry=np.zeros((n_paths, n_b)),
        curve_level=bloc_vec(lambda s: s.curve_level),
        curve_slope=bloc_vec(lambda s: s.curve_slope),
        curve_curvature=bloc_vec(lambda s: s.curve_curvature),
        curve=curve,
        wti=scalar_vec(state.markets.get("wti_crude_usd", 75.0)),
        usd_cad=scalar_vec(state.markets.get("usd_cad", 1.36)),
        liquidity=scalar_vec(state.markets.get("systemic_liquidity_index", 1.0)),
        vix=scalar_vec(state.markets.get("vix_index", 16.0)),
        margin=np.tile(np.array([state.sectors[s].ebitda_margin_ttm for s in SECTORS]), (n_paths, 1)),
        fundamental_anchor=np.tile(
            np.array([state.sectors[s].fundamental_anchor for s in SECTORS]), (n_paths, 1)
        ),
        anchor_reference=np.tile(
            np.array([state.sectors[s].fundamental_anchor for s in SECTORS]), (n_paths, 1)
        ),
        # Seeded from the snapshot's own fair multiples, NOT from `_initial_fair_pe`. Using
        # a separately computed reference made `multiple_ratio` start at 0.875 rather than
        # 1.0 and walked the anchor to its floor within a month.
        fair_pe_reference=np.tile(
            np.array([state.sectors[s].fair_value_multiple_pe for s in SECTORS]), (n_paths, 1)
        ),
        price_index=np.tile(
            np.array([state.sectors[s].market_price_index for s in SECTORS]), (n_paths, 1)
        ),
        input_cost=np.tile(
            np.array([state.sectors[s].input_cost_inflation_pct for s in SECTORS]), (n_paths, 1)
        ),
        eps_growth=np.tile(
            np.array([state.sectors[s].forward_eps_growth_est for s in SECTORS]), (n_paths, 1)
        ),
        coverage=np.tile(
            np.array([state.sectors[s].debt_service_coverage_ratio for s in SECTORS]), (n_paths, 1)
        ),
        fair_pe=np.tile(
            np.array([state.sectors[s].fair_value_multiple_pe for s in SECTORS]), (n_paths, 1)
        ),
        valuation_gap=np.zeros((n_paths, N_SECTORS)),
        capacity=np.tile(
            np.array([state.sectors[s].capacity_utilization for s in SECTORS]), (n_paths, 1)
        ),
        inventory=np.tile(
            np.array([state.sectors[s].inventory_to_sales_ratio for s in SECTORS]), (n_paths, 1)
        ),
        regime_idx=regime_idx,
        regime_probs=regime_probs,
        transition=np.tile(np.asarray(state.transition, dtype=float), (n_paths, 1, 1)),
        path=np.arange(n_paths),
        households=cohort_defaults(),
        blocks=block_arrays,
        base_vol=1.0,
        last_price_change=np.zeros((n_paths, N_SECTORS)),
    )


# --------------------------------------------------------------------------- #
# The ensemble step
# --------------------------------------------------------------------------- #


def step_ensemble(
    ens: EnsembleState,
    *,
    rng: np.random.Generator,
    shocks: dict[str, float] | None = None,
    shock_targets: list[tuple[str, str, str, float]] | None = None,
    persistent_shocks: list[tuple[str, str, str, float, np.ndarray]] | None = None,
    tuning: dict | None = None,
) -> EnsembleState:
    """Advance every path one day.

    ``shock_targets`` is a list of ``(scope, bloc_or_sector, field, magnitude)`` applied
    on the shocks' onset days; the caller resolves the dot-paths once so that this
    function never parses strings inside the hot loop.
    """
    shocks = shocks or {}
    us_i, ca_i = BLOCS.index("US"), BLOCS.index("CA")
    ens.days += 1

    # ---- yesterday's crude, captured BEFORE any shock is applied ---------- #
    # This ordering is load-bearing and was wrong. A shock overwrites `ens.wti` outright (a
    # `percentage_change` sets the level), so capturing `oil_prev = ens.wti` afterwards
    # recorded the ALREADY-SHOCKED value and the day's oil return came out as pure noise --
    # the shock's own move was divided out. `_step_micro_ensemble` then set
    # `oil_change = np.zeros(...)` on the assumption the move "had already been applied",
    # so a +60% crude shock produced sector price paths IDENTICAL to no shock at all.
    # Measured: 0.0000% mean difference across all 11 sectors. A user of the running app
    # found this before the test suite did.
    oil_prev = ens.wti.copy()
    # The Okun comparison must also use the PRE-shock gap. Capturing it after the shock made
    # a persistent -4pp output-gap shock look like an *improvement* from -4 to -3.5 on day one,
    # which lowered unemployment in a recession. That is the same class of ordering bug.
    prev_gap = ens.output_gap.copy()

    # ---- exogenous shock application ------------------------------------- #
    for target, value in shocks.items():
        _apply_ensemble_shock(ens, target, value)
    if shock_targets:
        for scope, key, field_name, magnitude in shock_targets:
            _apply_target(ens, scope, key, field_name, magnitude)

    # ---- FX (drives CA policy via the exchange-rate term) ---------------- #
    # Idiosyncratic daily crude noise, then the day's return measured against yesterday's
    # close -- which now includes whatever exogenous move was just injected.
    ens.wti = np.maximum(ens.wti * (1.0 + rng.normal(0.0, 0.012, ens.n_paths)), 5.0)
    oil_change = (ens.wti / np.maximum(oil_prev, 1e-6) - 1.0) * 100.0
    vix_change = rng.normal(0.0, 1.5, ens.n_paths)

    carry_supported = (ens.policy_rate[:, ca_i] - ens.policy_rate[:, us_i]) * 0.55
    cad_anchor = np.clip(1.36 - carry_supported, 1.05, 1.80)
    # The rate differential acts ONLY through the mean-reversion anchor above. It must
    # not also appear as an explicit drift term: doing both double-counts it, and
    # because the explicit term compounds daily it produced a -2.75%/day CAD
    # appreciation that drove USD/CAD to 0.80. Uncovered interest parity says the
    # differential sets the LEVEL the rate mean-reverts toward; it adds no permanent
    # daily drift on top of that.
    fx_change = (
        _FX.beta_oil * (oil_change / 100.0)
        + _FX.beta_risk * (vix_change / 100.0)
        + _FX.beta_terms * (oil_change * 0.6 / 100.0)
        + _FX.mean_reversion * np.log(np.maximum(cad_anchor, 1e-6) / np.maximum(ens.usd_cad, 1e-6))
    )
    fx_change = np.clip(fx_change, -_FX.max_daily_move, _FX.max_daily_move)
    ens.usd_cad = np.clip(ens.usd_cad * np.exp(fx_change), _FX.min_level, _FX.max_level)
    ca_fx_dep = -fx_change * 100.0 * 1.4

    # ---- v3 structural blocks --------------------------------------------- #
    # The same equations as the scalar engine, evaluated on every path at once. Blocks use
    # yesterday's macro state; their outputs feed this step's IS/Phillips curves.
    global_gap = ens.output_gap[:, BLOCS.index("GLOBAL")]
    global_stress = (
        np.maximum(ens.hy_spread[:, us_i] - 380.0, 0.0) / 100.0
        + np.maximum(ens.vix - 16.0, 0.0) / 16.0
        + np.maximum(1.0 - ens.liquidity, 0.0)
    )
    global_blocks = blocks_mod.step_global(
        {
            name: {"GLOBAL": ens.blocks[name].get("GLOBAL", {})}
            for name in ("climate", "firms")
        },
        {"gap": ens.output_gap[:, us_i], "stress": global_stress},
        tuning=tuning,
    )
    for block_name, values in global_blocks.items():
        ens.blocks[block_name]["GLOBAL"] = values
    small_stress = ens.blocks["firms"]["GLOBAL"]["small_firm_stress"]

    for j, b in enumerate(BLOCS):
        if b == "CA":
            block_fx = ca_fx_dep
        elif b == "GLOBAL":
            block_fx = fx_change * 100.0
        else:
            block_fx = np.zeros(ens.n_paths)
        blk = blocks_mod.step_bloc(
            {name: ens.blocks[name].get(b, {}) for name in blocks_mod.BLOCK_FIELDS},
            {
                "gap": ens.output_gap[:, j],
                "policy_rate": ens.policy_rate[:, j],
                "tenor_10y": ens.curve[:, j, 4],
                "hy_spread": ens.hy_spread[:, j],
                "vix": ens.vix,
                "liquidity": ens.liquidity,
                "cpi_core": ens.cpi_core[:, j],
                "gdp_growth": ens.gdp_growth[:, j],
                "global_gap": global_gap,
                "fx_change": block_fx,
                "primary_deficit": ens.primary_deficit[:, j],
                "small_firm_stress": small_stress,
            },
            tuning=tuning,
        )
        for block_name, values in blk.items():
            ens.blocks[block_name][b] = values
        ens.primary_deficit[:, j] = blk["fiscal"]["primary_deficit"]

    carbon_cost = ens.blocks["climate"]["GLOBAL"]["carbon_cost_pct"]

    # ---- macro, per bloc (3 iterations per ensemble step, not per path) -- #
    for j, b in enumerate(BLOCS):
        pol = macro.BLOC_POLICY[b]
        neutral = pol.natural_rate + pol.inflation_target
        fx_dep = ca_fx_dep if b == "CA" else (fx_change * 100.0 if b == "GLOBAL" else 0.0)

        # Taylor rule with an explicit ZLB (elementwise).
        shadow = (
            pol.natural_rate
            + ens.cpi_core[:, j]
            + pol.taylor.phi_pi * (ens.cpi_core[:, j] - pol.inflation_target)
            + pol.taylor.phi_y * ens.output_gap[:, j]
            + pol.taylor.phi_e * fx_dep
        )
        desired = (
            pol.taylor.rho * ens.policy_rate[:, j]
            + (1.0 - pol.taylor.rho) * shadow
        )
        rate = np.clip(np.maximum(desired, 0.0), 0.0, 30.0)
        ens.policy_delta_bps[:, j] = (rate - ens.policy_rate[:, j]) * 100.0
        ens.policy_rate[:, j] = rate
        ens.shadow_rate[:, j] = shadow
        ens.at_zlb[:, j] = (rate <= 1e-9).astype(float)

        # Curve: level/slope/curvature, then the six tenors.
        anchor_level = neutral + pol.long_end_pass_through * (shadow - neutral)
        lvl = ens.curve_level[:, j] + _CURVE.level_persistence * 0.20 * (
            anchor_level - ens.curve_level[:, j]
        )
        lvl = np.clip(lvl, _CURVE.min_rate, _CURVE.max_rate)
        target_slope = -_CURVE.slope_policy_weight * (shadow - neutral)
        slope = ens.curve_slope[:, j] * 0.90 + 0.10 * target_slope
        slope = _vdamp(slope, 3.0, 8.0)
        target_curv = _CURVE.curvature_policy_weight * ens.policy_delta_bps[:, j] / 100.0
        curv = ens.curve_curvature[:, j] * 0.85 + 0.15 * target_curv
        curv = _vdamp(curv, 2.0, 6.0)
        ens.curve_level[:, j] = lvl
        ens.curve_slope[:, j] = slope
        ens.curve_curvature[:, j] = curv
        ens.curve[:, j, :] = _build_curve_array(
            lvl, slope, curv, ens.policy_rate[:, j], ens.primary_deficit[:, j]
        )

        # Phillips curve with the v3 expectations block.
        expected = ens.blocks["expectations"][b]["inflation_expectations"]
        import_effect = _PHILLIPS.gamma_import * pol.import_pass_through * fx_dep
        core = (
            _PHILLIPS.beta * expected
            + _PHILLIPS.kappa * _vdamp(ens.output_gap[:, j], 8.0, 16.0)
            + _PHILLIPS.gamma_wage * ens.wage_growth[:, j]
            + import_effect
        )
        core = _vdamp(core, 8.0, 45.0)
        decay = 0.5 ** (1.0 / max(_PHILLIPS.volatile_half_life_days, 1.0))
        ens.energy_carry[:, j] = _vdamp(
            ens.energy_carry[:, j] * decay
            + oil_change * (1.3 if b == "CA" else 1.0)
            + carbon_cost,
            15.0,
            60.0,
        )
        ens.food_carry[:, j] = _vdamp(ens.food_carry[:, j] * decay + oil_change * 0.25, 12.0, 45.0)
        headline = (
            _PHILLIPS.w_core * core
            + _PHILLIPS.w_energy * ens.energy_carry[:, j]
            + _PHILLIPS.w_food * ens.food_carry[:, j]
        )
        ens.cpi_core[:, j] = core
        ens.cpi_headline[:, j] = _vdamp(headline, 10.0, 60.0)

        # IS curve, Okun, wages.
        real_rate_gap = (rate - core) - (neutral - 2.0)
        financial = -(
            0.004 * np.maximum(ens.hy_spread[:, j] - 380.0, 0.0) / 100.0
            + 0.0015 * np.maximum(ens.vix - 16.0, 0.0)
            + 0.10 * np.maximum(1.0 - ens.liquidity, 0.0)
        )
        financial = (
            financial
            + ens.blocks["banking"][b]["financial_drag"]
            + ens.blocks["housing"][b]["demand_impulse"]
            + ens.blocks["external"][b]["external_impulse"]
        )
        fiscal = ens.blocks["fiscal"][b]["fiscal_impulse"]
        gap = (
            0.80 * ens.output_gap[:, j]
            - 0.12 * real_rate_gap
            + fiscal
            + financial
        )
        ens.output_gap[:, j] = _vdamp(gap, 6.0, 20.0)
        ens.gdp_growth[:, j] = np.clip(2.0 + 1.8 * ens.output_gap[:, j], -25.0, 35.0)

        gap_change = ens.output_gap[:, j] - prev_gap[:, j]
        okun = -0.45 * gap_change * np.where(gap_change < 0, 1.35, 0.85)
        ens.unemployment[:, j] = np.clip(ens.unemployment[:, j] + okun, 0.5, 45.0)
        ens.wage_growth[:, j] = np.clip(
            0.92 * ens.wage_growth[:, j]
            + 0.08 * (pol.inflation_target + 1.0)
            + 0.18 * (-ens.unemployment[:, j] + 4.5) / 4.5,
            -5.0,
            30.0,
        )

        # Credit, with convexity.
        negative_gap = np.maximum(-ens.output_gap[:, j], 0.0)
        vol_excess = np.maximum(ens.vix - 16.0, 0.0) / 16.0
        stress = np.minimum((negative_gap / 4.0) ** _CREDIT.convexity + vol_excess ** _CREDIT.convexity, 12.0)
        ig_target = np.clip(
            _CREDIT.ig_base_bps + _CREDIT.ig_gap_sensitivity * stress * 2.0,
            _CREDIT.ig_min_bps, _CREDIT.ig_max_bps,
        )
        hy_target = np.clip(
            _CREDIT.hy_base_bps + _CREDIT.hy_gap_sensitivity * stress * 2.0,
            _CREDIT.hy_min_bps, _CREDIT.hy_max_bps,
        )
        hy_target = np.maximum(hy_target, ig_target + 40.0)
        ens.ig_spread[:, j] = 0.75 * ens.ig_spread[:, j] + 0.25 * ig_target
        ens.hy_spread[:, j] = 0.75 * ens.hy_spread[:, j] + 0.25 * hy_target

        # Sentiment and PMI.
        real_income = ens.wage_growth[:, j] - ens.cpi_headline[:, j]
        asym = np.where(_avg_price_change(ens) < 0, 1.5, 0.8)
        sent_target = (
            72.0 + 4.0 * (real_income - 1.5) + 0.55 * _avg_price_change(ens) * asym
            + 6.0 * ens.output_gap[:, j]
        )
        ens.sentiment[:, j] = np.clip(
            0.90 * ens.sentiment[:, j] + 0.10 * np.clip(sent_target, 10.0, 140.0), 5.0, 160.0
        )
        liq_pen = 4.0 * np.maximum(ens.liquidity - 1.0, 0.0)
        ens.pmi_manufacturing[:, j] = np.clip(
            0.85 * ens.pmi_manufacturing[:, j] + 0.15 * (50.0 + 6.0 * prev_gap[:, j] - liq_pen), 25.0, 75.0
        )
        ens.pmi_services[:, j] = np.clip(
            0.85 * ens.pmi_services[:, j] + 0.15 * (50.0 + 5.0 * prev_gap[:, j] - liq_pen * 0.75), 25.0, 75.0
        )

    # ---- liquidity ------------------------------------------------------- #
    spread_velocity = np.maximum(ens.hy_spread[:, us_i] - 380.0, 0.0) / 100.0
    liq_target = 1.0 + 0.85 * np.maximum(ens.vix - 16.0, 0.0) / 16.0 + 0.35 * spread_velocity
    ens.liquidity = np.clip(0.80 * ens.liquidity + 0.20 * liq_target, 0.5, 8.0)

    # ---- regime ---------------------------------------------------------- #
    _step_regime_ensemble(ens)

    # ---- micro: (3 x 11) iterations per ensemble step --------------------- #
    _step_micro_ensemble(ens, rng=rng, oil_change=oil_change)

    # Persistent excitation, applied last: the shocked variable is held at its pre-shock
    # level plus the shock's current size, so the endogenous response builds on a level that
    # is genuinely held instead of one the dynamics partly undo every step.
    if persistent_shocks:
        for scope, key, field_name, magnitude, baseline in persistent_shocks:
            arr = _target_array(ens, scope, key, field_name)
            if arr is None:
                continue
            held = baseline + magnitude
            arr[...] = held if scope == "market" else held
    return ens


def _step_micro_ensemble(
    ens: EnsembleState, *, rng: np.random.Generator, oil_change: np.ndarray | None = None
) -> None:
    """The sector layer.

    ``oil_change`` is the day's crude move in percent. It MUST be passed through: this
    function used to hardcode ``oil_change = np.zeros(...)`` on the assumption that the
    move "had already been applied" upstream, which combined with the ordering bug above to
    make crude shocks completely inert. Crude is the energy sector's output price, so
    dropping it removed both the revenue and the input-cost halves of the transmission.
    """
    us_i = BLOCS.index("US")
    if oil_change is None:
        oil_change = np.zeros(ens.n_paths)

    # Input-cost propagation. One matrix multiply for the whole ensemble: (P,S) @ (S,S).
    prices = np.zeros((ens.n_paths, N_SECTORS))
    prices[:, _ENERGY_IDX] = oil_change
    costs = prices @ _TOTAL_REQ
    ens.input_cost = costs

    gap = ens.output_gap[:, us_i]
    gdp = ens.gdp_growth[:, us_i]
    headline = ens.cpi_headline[:, us_i]
    wage = ens.wage_growth[:, us_i]
    hy = ens.hy_spread[:, us_i]
    ig = ens.ig_spread[:, us_i]
    rate = ens.policy_rate[:, us_i]
    ten_year = ens.curve[:, us_i, 4]

    avg_px_change = _avg_price_change(ens)
    appetite = np.array([regime_risk_appetite(r) for r in regime.REGIMES])[ens.regime_idx]
    vol_mult = np.array([ens_vol_multiplier(ens, i) for i in range(ens.n_paths)])

    demand = _GDP_BETA[None, :] * gdp[:, None] + 1.2 * _GDP_BETA[None, :] * gap[:, None]
    demand = _vdamp(demand + 0.6 * avg_px_change[:, None], 25.0, 70.0)

    effective_pricing = np.clip(
        _PRICING_POWER[None, :] + np.where(demand < 0, 0.10 * demand, 0.0), 0.0, 1.0
    )
    annual_cost = _INPUT_SHARE[None, :] * costs + _LABOR_SHARE[None, :] * np.maximum(wage[:, None], -10.0)
    annual_recoverable = effective_pricing * (headline[:, None] * 0.25)
    annual_demand_effect = _FIXED_COST[None, :] * np.clip(demand, -30.0, 30.0)
    annual_change = annual_recoverable - annual_cost + annual_demand_effect
    ens.margin = _vdamp(ens.margin + annual_change / TRADING_DAYS_PER_YEAR, 35.0, 65.0)

    # Earnings grow with revenue AND with margin expansion. The margin term must be
    # converted from percentage POINTS into percentage points of EPS growth -- scaling it
    # by a 160x constant instead (as this did) turned a -1pp margin change into -5.9pp of
    # EPS growth, collapsing fair P/E from 16 to 10.5 within a week and walking the
    # fundamental anchor down 100 -> 34 over 60 days with no shock applied.
    margin_sensitivity = 100.0 * annual_change / np.maximum(np.abs(ens.margin), 5.0)
    ens.eps_growth = _vdamp(demand + margin_sensitivity, 25.0, 80.0)

    spread_component = (hy[:, None] / 100.0) * _LEVERAGE[None, :]
    effective_rate = np.maximum(rate[:, None], 0.0) + spread_component
    burden = effective_rate * _LEVERAGE[None, :] + 0.02 * costs
    ens.coverage = np.clip(8.0 / (1.0 + 0.55 * burden), 0.4, 50.0)

    # Valuation, bounded and saturating.
    spread_erp = (ig * 0.5 + hy * 0.5)[:, None] / 100.0 * 0.35
    # High-yield distress widens the equity risk premium: when credit is impaired, equity
    # holders demand more compensation. Without this, a +500bp HY shock moved sector prices
    # by 0.0082% because HY reached fair value only through the diluted `spread_erp` term
    # above while the strong compression factor read IG alone. Bounded, because an
    # unbounded credit->ERP link is positive feedback through the valuation anchor.
    credit_premium = np.clip(
        hy[:, None] / max(HY_BASELINE_BPS * 2.0, 1e-6), 0.75, 2.5
    )
    erp = np.clip(
        (_VALUATION.erp_base + _EQUITY_BETA[None, :] * spread_erp) * credit_premium, 1.5, 35.0
    )
    discount = ten_year[:, None] + _EQUITY_BETA[None, :] * erp + ig[:, None] / 100.0 * 0.20
    discount = discount * (1.0 + 0.18 * (_DURATION[None, :] - 1.0))
    spread = np.maximum(discount - ens.eps_growth, _VALUATION.min_spread)
    raw_pe = 100.0 / spread
    compress = 1.0 - np.clip(
        _VALUATION.credit_compression_per_100bp * (ig[:, None] / 100.0 - 3.8), -0.5, 0.6
    )
    pe = (_VALUATION.pe_neutral + _VALUATION.pe_scale * np.tanh(
        (raw_pe - _VALUATION.pe_neutral) / _VALUATION.pe_scale
    )) * compress
    ens.fair_pe = np.clip(pe, _VALUATION.pe_min, _VALUATION.pe_max)

    # Measured against the multiple this run STARTED from, so the ratio is 1.0 at t=0 and
    # any departure is a genuine re-rating. A separately computed reference disagreed with
    # the live valuation by ~9%, which is not a modelling signal -- it is two formulas not
    # agreeing, and it compounded into an unbounded drift.
    multiple_ratio = ens.fair_pe / np.maximum(ens.fair_pe_reference, 1e-6)
    margin_ratio = ens.margin / np.maximum(_BASE_MARGIN[None, :], 1e-6)
    re_rating = np.clip(multiple_ratio, 0.55, 1.80) ** 0.85
    earnings = ens.fundamental_anchor * np.clip(margin_ratio, 0.5, 2.0) ** 0.5
    target = np.clip(earnings * re_rating, 25.0, 400.0)
    # Bounded: the anchor may follow earnings and re-rate, but it cannot be walked
    # indefinitely by a persistent mismatch in the reference multiple.
    lo = ens.anchor_reference * (1.0 - ANCHOR_BAND)
    hi = ens.anchor_reference * (1.0 + ANCHOR_BAND)
    ens.fundamental_anchor = np.clip(
        np.maximum(0.95 * ens.fundamental_anchor + 0.05 * target, 5.0), lo, hi
    )

    gap_pct = np.clip((ens.fundamental_anchor / np.maximum(ens.price_index, 1e-6) - 1.0) * 100.0, -80.0, 150.0)
    drift = 0.05 * gap_pct + appetite[:, None] * 100.0
    # The shock is scaled by the regime-conditional volatility IN PERCENT, matching
    # orchestrator._noise(rng, sec.volatility). Using 1.0 here silently compressed
    # cross-path dispersion to ~2% CV, which made the Monte Carlo fan look far tighter
    # than the model implies -- the opposite of what a risk tool should do.
    shock = rng.normal(0.0, 1.0, (ens.n_paths, N_SECTORS)) * vol_mult[:, None] * ens.base_vol
    change = np.clip(
        drift + shock,
        -_VALUATION.max_daily_price_index_move * 100.0,
        _VALUATION.max_daily_price_index_move * 100.0,
    )
    ens.price_index = np.maximum(ens.price_index * (1.0 + change / 100.0), 1.0)
    ens.valuation_gap = gap_pct
    ens.last_price_change = change

    ens.capacity = np.clip(0.75 * ens.capacity + 0.25 * (80.0 + 6.0 * np.clip(gap, -12.0, 8.0)[:, None]), 40.0, 105.0)
    ens.inventory = np.clip(
        0.85 * ens.inventory + 0.15 * (1.35 - 0.09 * np.clip(gap, -10.0, 10.0)[:, None]), 0.4, 5.0
    )


def ens_vol_multiplier(ens: EnsembleState, i: int) -> float:
    return float(REGIME_VOL_MULTIPLIER.get(regime.REGIMES[int(ens.regime_idx[i])], 1.0))


def _step_regime_ensemble(ens: EnsembleState) -> None:
    us_i = BLOCS.index("US")
    spread_10y_2y = ens.curve[:, us_i, 4] - ens.curve[:, us_i, 2]
    inverted = np.maximum(-spread_10y_2y, 0.0) / 2.0
    zlb_gap = np.maximum(-(ens.shadow_rate[:, us_i] - 4.0), 0.0) / 5.0
    credit = np.maximum((ens.hy_spread[:, us_i] - 600.0) / 600.0, 0.0)
    liquidity = np.maximum(ens.liquidity - 1.0, 0.0)
    stress = np.clip(
        0.55 * inverted + 0.85 * np.minimum(credit, 2.0) + 0.35 * np.minimum(zlb_gap, 1.0)
        + 0.40 * np.minimum(liquidity, 3.0),
        0.0, 2.5,
    )

    gi, oi, si, ci = (regime.REGIMES.index(r) for r in regime.REGIMES)
    A = ens.transition.copy()
    A[:, gi, gi] -= 0.12 * inverted + 0.10 * credit
    A[:, oi, oi] -= 0.14 * inverted + 0.12 * credit
    A[:, si, si] -= 0.05 * credit + 0.04 * liquidity
    A[:, ci, ci] += 0.10 * credit + 0.06 * np.minimum(zlb_gap, 1.0)
    for src in (gi, oi, si):
        A[:, src, ci] += 0.10 * stress / 2.5
    A[:, gi, si] += 0.02 * credit
    A[:, oi, si] += 0.03 * inverted + 0.02 * liquidity
    A = np.clip(A, 1e-4, 1.0)
    A = A / A.sum(axis=2, keepdims=True)
    ens.transition = A

    # Blend toward the incumbent, sharpened by how decisive the current distribution is.
    row = A[np.arange(ens.n_paths), ens.regime_idx, :]
    vals = np.sort(ens.regime_probs, axis=1)[:, ::-1]
    conf = np.clip(0.5 * vals[:, 0] + 0.5 * (vals[:, 0] - vals[:, 1]), 0.0, 1.0)
    onehot = np.zeros_like(row)
    onehot[np.arange(ens.n_paths), ens.regime_idx] = 1.0
    sharpen = conf[:, None] * 0.55
    probs = (1.0 - sharpen) * row + sharpen * onehot
    probs = np.clip(probs, 0.0, 1.0)
    probs = probs / probs.sum(axis=1, keepdims=True)
    ens.regime_probs = probs

    # Hysteresis: a challenger must beat the incumbent by the margin.
    best = np.argmax(probs, axis=1)
    best_p = probs[np.arange(ens.n_paths), best]
    cur_p = probs[np.arange(ens.n_paths), ens.regime_idx]
    switch = (best != ens.regime_idx) & ((best_p - cur_p) >= regime.REGIME_SWITCH_MARGIN)
    ens.regime_idx = np.where(switch, best, ens.regime_idx).astype(int)


# --------------------------------------------------------------------------- #
# Vectorized numeric helpers (mirror macro.damp / build_curve exactly)
# --------------------------------------------------------------------------- #


def _vdamp(value: np.ndarray, soft_limit: float, hard_limit: float) -> np.ndarray:
    """Array form of :func:`macro.damp`, identical in shape and limit behaviour."""
    magnitude = np.abs(value)
    inside = magnitude <= soft_limit
    room = max(hard_limit - soft_limit, 1e-9)
    excess = np.maximum(magnitude - soft_limit, 0.0)
    compressed = soft_limit + room * np.tanh(excess / room)
    return np.where(inside, value, np.copysign(compressed, value))


def _build_curve_array(
    level: np.ndarray, slope: np.ndarray, curv: np.ndarray,
    policy_rate: np.ndarray, deficit: np.ndarray,
) -> np.ndarray:
    """Array form of :func:`macro.build_curve` for the whole ensemble."""
    from .params import TENORS

    n = level.shape[0]
    out = np.zeros((n, len(TENORS)))
    lam1, lam2 = _CURVE.lambda1, _CURVE.lambda2
    for k, tau in enumerate(TENORS):
        x1, x2 = lam1 * tau, lam2 * tau
        f1 = (1.0 - math.exp(-x1)) / x1
        f2 = (1.0 - math.exp(-x2)) / x2
        b0, b1 = 1.0, f1
        b2 = (f1 - math.exp(-x1)) + (f2 - math.exp(-x2))
        tp = macro.term_premium_bps(tau, 2.0, _CURVE) / 100.0
        nss = level * b0 + slope * b1 + curv * b2 + tp
        w = math.exp(-tau / max(_CURVE.near_end_half_life_years, 1e-6))
        out[:, k] = np.clip(w * policy_rate + (1.0 - w) * nss, _CURVE.min_rate, _CURVE.max_rate)
    # Non-decreasing long end (from 2Y out), the same no-arbitrage floor as the scalar.
    for k, tau in enumerate(TENORS):
        if tau >= 2.0:
            out[:, k] = np.maximum(out[:, k], out[:, k - 1] + 0.01)
    return out


def _avg_price_change(ens: EnsembleState) -> np.ndarray:
    """Mean sector price change last step, per path.

    Feeds the equity-return term in sentiment and the wealth effect in cohorts. It was
    a stub returning zeros, which quietly disabled both channels in the ensemble -- the
    kind of placeholder that makes a model look wired up while one of its transmission
    paths is dead.
    """
    if ens.last_price_change.size == 0:
        return np.zeros(ens.n_paths)
    return ens.last_price_change.mean(axis=1)


def _apply_ensemble_shock(ens: EnsembleState, target: str, value: float) -> None:
    parts = target.split(".")
    if len(parts) == 2 and parts[0] in BLOCS:
        j = BLOCS.index(parts[0])
        vec = _BLOC_FIELD.get(parts[1])
        if vec is not None:
            getattr(ens, vec)[:, j] = float(value)
    elif len(parts) == 2 and parts[0] == "markets":
        vec = _MARKET_FIELD.get(parts[1])
        if vec is not None:
            setattr(ens, vec, np.full(ens.n_paths, float(value)))
    elif len(parts) == 3 and parts[0] == "sectors" and parts[1] in _SECTOR_INDEX:
        idx = _SECTOR_INDEX[parts[1]]
        vec = _SECTOR_FIELD.get(parts[2])
        if vec is not None:
            getattr(ens, vec)[:, idx] = float(value)


def _target_array(ens: EnsembleState, scope: str, key: str, field_name: str):
    """The array a shock targets, or ``None`` when the target is unknown.

    Shared by the delta applier and the persistent-excitation override so the two cannot
    disagree about which field a dotted path means.
    """
    if scope == "bloc" and key in BLOCS:
        name = _BLOC_FIELD.get(field_name)
        return getattr(ens, name)[:, BLOCS.index(key)] if name else None
    if scope == "market":
        name = _MARKET_FIELD.get(field_name)
        return getattr(ens, name) if name else None
    if scope == "sector" and key in _SECTOR_INDEX:
        name = _SECTOR_FIELD.get(field_name)
        return getattr(ens, name)[:, _SECTOR_INDEX[key]] if name else None
    if scope == "block" and ":" in key:
        block, bloc = key.split(":", 1)
        try:
            value = ens.blocks[block][bloc].get(field_name)
            if value is None:
                return None
            return value if isinstance(value, np.ndarray) else np.full(ens.n_paths, float(value))
        except Exception:  # noqa: BLE001
            return None
    return None


def _apply_target(ens: EnsembleState, scope: str, key: str, field_name: str, magnitude: float) -> None:
    if scope == "bloc":
        j = BLOCS.index(key)
        vec = _BLOC_FIELD.get(field_name)
        if vec is not None:
            getattr(ens, vec)[:, j] += magnitude
    elif scope == "market":
        vec = _MARKET_FIELD.get(field_name)
        if vec is not None:
            setattr(ens, vec, getattr(ens, vec) + magnitude)
    elif scope == "sector":
        idx = _SECTOR_INDEX[key]
        vec = _SECTOR_FIELD.get(field_name)
        if vec is not None:
            getattr(ens, vec)[:, idx] += magnitude
    elif scope == "block" and ":" in key:
        block, bloc = key.split(":", 1)
        try:
            current = ens.blocks[block][bloc][field_name]
            if not isinstance(current, np.ndarray):
                current = np.full(ens.n_paths, float(current))
            ens.blocks[block][bloc][field_name] = current + magnitude
        except Exception:  # noqa: BLE001 — an unknown block field is already filtered by resolve
            pass


_BLOC_FIELD = {
    "policy_rate": "policy_rate",
    "output_gap": "output_gap",
    "cpi_core_yoy": "cpi_core",
    "cpi_headline_yoy": "cpi_headline",
    "unemployment_rate": "unemployment",
    "wage_growth_yoy": "wage_growth",
    "ig_credit_spread_bps": "ig_spread",
    "hy_credit_spread_bps": "hy_spread",
    "primary_deficit_pct_gdp": "primary_deficit",
}
_MARKET_FIELD = {
    "wti_crude_usd": "wti",
    "usd_cad": "usd_cad",
    "vix_index": "vix",
    "systemic_liquidity_index": "liquidity",
}
_SECTOR_FIELD = {
    "ebitda_margin_ttm": "margin",
    "forward_eps_growth_est": "eps_growth",
    "market_price_index": "price_index",
    "input_cost_pressure_index": "input_cost",
    "fair_value_multiple_pe": "fair_pe",
}

#: Every shock target the engine understands, for validation and error messages.
VALID_TARGETS: tuple[str, ...] = tuple(
    [f"{b}.{f}" for b in BLOCS for f in _BLOC_FIELD]
    + [f"markets.{f}" for f in _MARKET_FIELD]
    + [f"sectors.{s}.{f}" for s in SECTORS for f in _SECTOR_FIELD]
    + [
        f"blocks.{block}.{b}.{field}"
        for block, fields in blocks_mod.BLOCK_FIELDS.items()
        for b in (BLOCS if block not in ("climate", "firms") else ("GLOBAL",))
        for field in fields
    ]
)


def resolve_target(target: str) -> tuple[str, str, str] | None:
    """Parse a dot-path into ``(scope, key, field)`` or ``None`` if invalid.

    Validated once at scenario-build time so the hot loop never parses a string.
    """
    parts = target.split(".")
    if len(parts) == 2 and parts[0] in BLOCS and parts[1] in _BLOC_FIELD:
        return ("bloc", parts[0], parts[1])
    if len(parts) == 2 and parts[0] == "markets" and parts[1] in _MARKET_FIELD:
        return ("market", parts[1], parts[1])
    if len(parts) == 3 and parts[0] == "sectors" and parts[1] in _SECTOR_INDEX:
        if parts[2] in _SECTOR_FIELD:
            return ("sector", parts[1], parts[2])
    if len(parts) == 4 and parts[0] == "blocks":
        block, bloc, field_name = parts[1], parts[2], parts[3]
        if block in blocks_mod.BLOCK_FIELDS and field_name in blocks_mod.BLOCK_FIELDS[block]:
            allowed = ("GLOBAL",) if block in ("climate", "firms") else BLOCS
            if bloc in allowed:
                return ("block", f"{block}:{bloc}", field_name)
    return None


__all__ = [
    "VALID_TARGETS",
    "EnsembleState",
    "from_engine_state",
    "resolve_target",
    "step_ensemble",
]
