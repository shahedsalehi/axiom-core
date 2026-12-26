"""Economic-simulator parameters: the DSGE coefficients and the Leontief I-O matrix.

Everything numeric that the engine treats as a *constant* lives here, so the model is
auditable in one place and a test can assert the properties that matter (see
``tests/test_econ_params.py``).

Three things are deliberate:

**The I-O matrix is built, then validated, rather than hand-typed.** An 11x11 table of
literature values invites transcription errors that are invisible until a rollout
explodes. ``build_io_matrix()`` assembles it from stated intensity assumptions and then
*proves* the properties the maths requires — above all that every producing sector is
**productive** (column sums < 1), which is the condition for the Neumann series
``(I - A)^-1`` to converge. If a coefficient is ever tuned past that boundary, the
suite fails rather than the simulator silently emitting geometric blow-up.

**Sector behaviour is described as explicit named coefficients**, not folded into the
matrix — labour share, pricing power, GDP beta, FX sensitivity, duration. Those are the
inputs to ``micro.py`` and are what make a sector's earnings respond differently to the
same macro shock.

**The Taylor rule uses the standard Taylor (1993) coefficients**, and the smoothing and
ZLB handling live in ``macro.py`` where the equation is.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

import numpy as np

# --------------------------------------------------------------------------- #
# Model identity
# --------------------------------------------------------------------------- #

#: Bumped whenever an equation changes. Stored on every snapshot and fork, so a
#: result computed under an older model stays interpretable after the maths moves.
MODEL_VERSION: Final[str] = "econsim-1.0.0"

#: The 11 GICS sectors, in a fixed order. The order is load-bearing: it indexes the
#: rows/columns of the I-O matrix and every per-sector vector, so it must never be
#: reordered without a version bump.
SECTORS: Final[tuple[str, ...]] = (
    "Technology",
    "Financials",
    "Energy",
    "Industrials",
    "Consumer Discretionary",
    "Consumer Staples",
    "Health Care",
    "Utilities",
    "Materials",
    "Real Estate",
    "Communication Services",
)

SECTOR_INDEX: Final[dict[str, int]] = {s: i for i, s in enumerate(SECTORS)}
N_SECTORS: Final[int] = len(SECTORS)

#: The macro blocs. US and Canada are modelled individually because Axiom's universe
#: and its users are North-American: the USD/CAD rate, the two policy rates and the
#: commodity terms-of-trade are first-order for this book. Everything else is one
#: aggregate bloc so the model stays tractable and honest about its resolution.
BLOCS: Final[tuple[str, ...]] = ("US", "CA", "GLOBAL")
N_BLOCS: Final[int] = len(BLOCS)
BLOC_INDEX: Final[dict[str, int]] = {b: i for i, b in enumerate(BLOCS)}

#: Yield-curve tenors in years, used by the Nelson-Siegel-Svensson curve.
TENORS: Final[tuple[float, ...]] = (0.25, 1.0, 2.0, 5.0, 10.0, 30.0)
TENOR_LABELS: Final[tuple[str, ...]] = ("3M", "1Y", "2Y", "5Y", "10Y", "30Y")


# --------------------------------------------------------------------------- #
# Macro: monetary policy (Taylor rule with inertia and a ZLB)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class TaylorParams:
    """Inertia-smoothed Taylor rule coefficients.

    ``i_t = max(0, rho*i_{t-1} + (1-rho)*(r* + pi + phi_pi*(pi - pi*) + phi_y*gap
             + phi_e*depreciation) + shock)``

    Coefficients follow Taylor (1993) for the inflation and output responses. The
    exchange-rate term is small and only meaningful for a non-reserve central bank
    (the Bank of Canada reacts to CAD weakness because it imports inflation), which is
    exactly why it is a *per-bloc* parameter rather than global.
    """

    rho: float = 0.80          # policy inertia
    phi_pi: float = 1.50       # inflation response (>1 for the Taylor principle)
    phi_y: float = 0.50        # output-gap response
    phi_e: float = 0.10        # exchange-rate response (non-US blocs only)


#: Per-bloc policy configuration. ``natural_rate`` is the time-varying r* anchor.
@dataclass(frozen=True)
class BlocPolicy:
    name: str
    inflation_target: float = 2.0
    natural_rate: float = 2.0
    taylor: TaylorParams = TaylorParams()
    #: How much of the policy stance passes into the long end of the curve. A credible
    #: inflation-targeting central bank (US) anchors expectations more firmly than a
    #: small open economy, so the same hike moves the CA long end slightly more.
    long_end_pass_through: float = 0.60
    #: FX pass-through into import prices (Phillips curve). Small open economy => high.
    import_pass_through: float = 0.10


BLOC_POLICY: Final[dict[str, BlocPolicy]] = {
    "US": BlocPolicy(
        name="US",
        inflation_target=2.0,
        natural_rate=2.0,
        taylor=TaylorParams(phi_e=0.0),   # the Fed does not target the dollar
        long_end_pass_through=0.55,
        import_pass_through=0.06,
    ),
    "CA": BlocPolicy(
        name="CA",
        inflation_target=2.0,
        natural_rate=2.0,
        taylor=TaylorParams(phi_e=0.10),
        long_end_pass_through=0.62,
        import_pass_through=0.18,
    ),
    "GLOBAL": BlocPolicy(
        name="GLOBAL",
        inflation_target=2.0,
        natural_rate=1.5,
        taylor=TaylorParams(rho=0.85, phi_e=0.05),
        long_end_pass_through=0.55,
        import_pass_through=0.10,
    ),
}


# --------------------------------------------------------------------------- #
# Macro: Phillips curve and inflation decomposition
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PhillipsParams:
    """Sticky-core Phillips curve plus the headline decomposition.

    ``pi_core = beta*E[pi_next] + kappa*gap + gamma_wage*d_wage + gamma_import*d_fx``

    ``beta`` is slightly below 1 for the same reason it is in every estimated NKPC: a
    purely forward-looking curve with beta = 1 has no anchor, so a single supply shock
    permanently re-rates the whole path.
    """

    beta: float = 0.97
    kappa: float = 0.12
    gamma_wage: float = 0.10
    gamma_import: float = 1.00   # scaled by the bloc's import_pass_through
    #: Weight on the central bank's target in the expectation term. Without this the
    #: curve is purely adaptive (`E[pi] = pi_{t-1}`), which is dynamically unstable: with
    #: beta near 1 and a negative output gap it spirals, and the first build ran core
    #: inflation to -26% over 120 days. A credible target is what makes disinflation
    #: converge instead of diverge.
    expectation_anchor: float = 0.30
    #: Headline weights. Must sum to 1 within tolerance, which a test enforces.
    w_core: float = 0.62
    w_energy: float = 0.24
    w_food: float = 0.14
    #: Half-life (days) for energy/food pass-through decaying out of headline.
    volatile_half_life_days: float = 25.0


# --------------------------------------------------------------------------- #
# Macro: yield curve (Nelson-Siegel-Svensson) and term premium
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CurveParams:
    """NSS curve with Axiom-friendly damping.

    ``lambda1``/``lambda2`` control where the slope and second-curvature loadings decay.
    The spec's single-lambda Svensson form is kept, but the *factor dynamics* below are
    what make it a daily model rather than a curve fit.
    """

    lambda1: float = 1.20
    lambda2: float = 3.00
    #: How fast the level factor converges on the policy rate + target inflation.
    level_persistence: float = 0.94
    level_policy_weight: float = 0.25
    #: Half-life (years) of the near-end blend toward the policy rate. The 3M bill is
    #: the overnight rate in all but name, and the factors must not be allowed to drift
    #: it away; beyond ~2Y the factor loadings take over.
    near_end_half_life_years: float = 0.75
    #: Slope responds to the expected policy path (current rate minus neutral). At 0.85
    #: a 300bp restrictive stance inverts the 10y-2y spread, which is the empirically
    #: observed relationship (2022-23) — and a test pins that inversion.
    slope_policy_weight: float = 0.85
    #: Curvature responds to the *change* in the policy rate — a hiking cycle bends the
    #: belly of the curve before the long end moves.
    curvature_policy_weight: float = 0.30
    #: Term premium: a small, positive, tenor-scaling add-on that widens when the
    #: sovereign's fiscal position deteriorates.
    term_premium_base_bps: float = 35.0
    term_premium_debt_sensitivity_bps: float = 1.6
    #: Hard bounds so a 252-day rollout cannot produce a nonsense curve.
    min_rate: float = -0.50
    max_rate: float = 25.0


# --------------------------------------------------------------------------- #
# Macro: FX (uncovered interest parity + risk/commodity premia)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FxParams:
    """USD/CAD daily log-change.

    ``d_log(usdcad) = carry*(i_CA - i_US) + beta_oil*(d_oil_pct) + beta_risk*(d_vix)
    + beta_terms*(d_terms_of_trade)``

    The carry sign is the one that trips people up: **higher Canadian rates attract
    capital into CAD, so USD/CAD falls.** Hence ``i_CA - i_US`` with a negative
    coefficient on the rate differential when expressed as CAD strength. It is written
    explicitly here and pinned by a test, because a sign error here inverts every FX
    conclusion the agent draws.
    """

    carry_weight: float = -0.55          # per 100bp of (i_CA - i_US)
    beta_oil: float = -0.18              # WTI up => CAD up => USD/CAD down
    beta_risk: float = 0.22              # VIX up => USD (safe haven) up
    beta_terms: float = -0.25            # better terms of trade => CAD stronger
    mean_reversion: float = 0.12         # pull toward the carry-implied anchor
    max_daily_move: float = 0.03         # 3% daily clamp, ~never hit by real data
    min_level: float = 0.80
    max_level: float = 2.20


# --------------------------------------------------------------------------- #
# Macro: credit spreads
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CreditParams:
    """HY/IG OAS as a non-linear function of the cycle.

    The convexity is the point: spreads barely move in a mild slowdown and then gap
    violently, which is the behaviour that makes credit a regime variable rather than a
    linear factor. ``convexity`` on the negative output gap does that.
    """

    ig_base_bps: float = 120.0
    hy_base_bps: float = 380.0
    ig_gap_sensitivity: float = 18.0      # per 1pp of negative output gap
    #: The first build used 62.0 with a x4 multiplier, which put HY at ~420bp in an
    #: ordinary mild slowdown and drove the regime model into a permanent false crisis
    #: (148 of 250 days labelled LIQUIDITY_CRISIS at a VIX of 16). HY OAS above ~800bp
    #: is the crisis threshold, so the sensitivities are set to spend most of their time
    #: in the 350-500 band and only gap on a genuine shock.
    hy_gap_sensitivity: float = 34.0
    ig_vol_sensitivity: float = 3.5       # per 1pt of VIX above its anchor
    hy_vol_sensitivity: float = 14.0
    convexity: float = 1.6                # exponent on the stress term (>1 => gapping)
    ig_min_bps: float = 45.0
    ig_max_bps: float = 900.0
    hy_min_bps: float = 180.0
    hy_max_bps: float = 2600.0
    #: Fraction of a spread widening that reaches an equity risk premium.
    erp_pass_through: float = 0.55


# --------------------------------------------------------------------------- #
# Micro: firm / sector behaviour
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SectorBehavior:
    """How one sector's earnings respond to the macro state.

    These are the coefficients that make the same macro shock produce different sector
    outcomes, which is the whole point of the micro layer.
    """

    #: Sensitivity of revenue to the output gap (cyclicality).
    gdp_beta: float = 1.0
    #: Share of costs that are labour (feeds wage growth into margins).
    labor_share: float = 0.25
    #: Ability to pass input-cost inflation into price, 0..1. Degrades in a downturn.
    pricing_power: float = 0.5
    #: Fraction of revenue denominated abroad (FX translation exposure).
    fx_export_share: float = 0.15
    #: Debt / (debt+equity) — drives interest-cost and duration sensitivity.
    leverage: float = 0.35
    #: Equity beta used in the risk premium and the HMM's price mapping.
    equity_beta: float = 1.0
    #: Sensitivity to the long end (a proxy for the discount-rate channel).
    duration: float = 1.0
    #: Share of the cost base that is fixed. This IS the operating leverage: a
    #: capital-heavy sector converts a volume change into a larger margin swing.
    fixed_cost_share: float = 0.20


SECTOR_BEHAVIOR: Final[dict[str, SectorBehavior]] = {
    # Cyclical, labour-light, long-duration, high pricing power.
    "Technology": SectorBehavior(
        gdp_beta=1.35, labor_share=0.42, pricing_power=0.72, fx_export_share=0.45,
        leverage=0.18, equity_beta=1.25, duration=1.55, fixed_cost_share=0.15,
    ),
    # The archetypal duration + credit sector: geared, rate-sensitive, curve-exposed.
    "Financials": SectorBehavior(
        gdp_beta=1.10, labor_share=0.38, pricing_power=0.45, fx_export_share=0.18,
        leverage=0.62, equity_beta=1.15, duration=1.35, fixed_cost_share=0.22,
    ),
    # Commodity price-taker: revenue IS the input price.
    "Energy": SectorBehavior(
        gdp_beta=0.85, labor_share=0.16, pricing_power=0.88, fx_export_share=0.52,
        leverage=0.38, equity_beta=1.05, duration=0.85, fixed_cost_share=0.32,
    ),
    "Industrials": SectorBehavior(
        gdp_beta=1.20, labor_share=0.34, pricing_power=0.52, fx_export_share=0.32,
        leverage=0.34, equity_beta=1.10, duration=1.05, fixed_cost_share=0.30,
    ),
    "Consumer Discretionary": SectorBehavior(
        gdp_beta=1.45, labor_share=0.28, pricing_power=0.42, fx_export_share=0.22,
        leverage=0.40, equity_beta=1.20, duration=1.10, fixed_cost_share=0.22,
    ),
    # Defensive: low beta, stable demand, decent pricing power in staples.
    "Consumer Staples": SectorBehavior(
        gdp_beta=0.55, labor_share=0.26, pricing_power=0.58, fx_export_share=0.28,
        leverage=0.36, equity_beta=0.65, duration=0.90, fixed_cost_share=0.24,
    ),
    "Health Care": SectorBehavior(
        gdp_beta=0.60, labor_share=0.40, pricing_power=0.62, fx_export_share=0.30,
        leverage=0.28, equity_beta=0.70, duration=1.15, fixed_cost_share=0.20,
    ),
    # Bond proxy: high leverage, weak pricing power, most rate-sensitive of all.
    "Utilities": SectorBehavior(
        gdp_beta=0.45, labor_share=0.22, pricing_power=0.30, fx_export_share=0.08,
        leverage=0.58, equity_beta=0.60, duration=1.75, fixed_cost_share=0.38,
    ),
    "Materials": SectorBehavior(
        gdp_beta=1.15, labor_share=0.24, pricing_power=0.66, fx_export_share=0.42,
        leverage=0.32, equity_beta=1.10, duration=0.95, fixed_cost_share=0.33,
    ),
    # The rate channel is the whole story: cap rates track the long bond.
    "Real Estate": SectorBehavior(
        gdp_beta=0.95, labor_share=0.12, pricing_power=0.48, fx_export_share=0.10,
        leverage=0.66, equity_beta=1.05, duration=1.80, fixed_cost_share=0.16,
    ),
    "Communication Services": SectorBehavior(
        gdp_beta=0.95, labor_share=0.30, pricing_power=0.55, fx_export_share=0.25,
        leverage=0.42, equity_beta=0.95, duration=1.25, fixed_cost_share=0.26,
    ),
}


# --------------------------------------------------------------------------- #
# Micro: the Leontief input-output matrix
# --------------------------------------------------------------------------- #

#: Baseline intermediate-input share of gross output, by buying sector. This is the
#: row-sum budget a column consumes: Energy buys little intermediate input relative to
#: its output, Services buy more.
_BASE_INPUT_SHARE: Final[dict[str, float]] = {
    "Technology": 0.42,
    "Financials": 0.30,
    "Energy": 0.38,
    "Industrials": 0.52,
    "Consumer Discretionary": 0.54,
    "Consumer Staples": 0.56,
    "Health Care": 0.40,
    "Utilities": 0.44,
    "Materials": 0.58,
    "Real Estate": 0.28,
    "Communication Services": 0.40,
}

#: Relative pull of each supplying sector, per buying sector. A value of 3.0 means that
#: supplier is drawn on three times as heavily as a neutral supplier. These encode the
#: economically important dependencies:
#:   Energy -> Utilities/Industrials/Materials (fuel and feedstock)
#:   Technology -> Communication Services (networks) and Financials (systems)
#:   Financials -> Real Estate (mortgage and development finance)
#:   Materials -> Industrials/Energy (construction and equipment)
#:   Industrials -> Energy/Materials/Utilities (capital goods)
_PULL: Final[dict[str, dict[str, float]]] = {
    "Technology": {
        "Financials": 1.45, "Communication Services": 1.35, "Industrials": 1.05,
        "Health Care": 1.25, "Consumer Discretionary": 1.15, "Energy": 0.45,
        "Materials": 0.65, "Utilities": 0.60, "Real Estate": 0.70,
        "Consumer Staples": 0.75, "Technology": 1.35,
    },
    "Financials": {
        "Real Estate": 1.90, "Financials": 1.40, "Technology": 1.25,
        "Consumer Discretionary": 1.10, "Industrials": 1.05, "Energy": 0.70,
        "Materials": 0.75, "Utilities": 0.90, "Health Care": 0.95,
        "Consumer Staples": 0.90, "Communication Services": 0.85,
    },
    "Energy": {
        "Energy": 2.20, "Materials": 1.35, "Industrials": 1.30, "Utilities": 1.20,
        "Financials": 0.80, "Technology": 0.75, "Real Estate": 0.70,
        "Consumer Staples": 0.75, "Health Care": 0.65, "Consumer Discretionary": 0.80,
        "Communication Services": 0.70,
    },
    "Industrials": {
        "Materials": 1.70, "Energy": 1.35, "Industrials": 1.45, "Technology": 1.10,
        "Financials": 0.95, "Utilities": 1.05, "Consumer Discretionary": 1.00,
        "Real Estate": 0.85, "Health Care": 0.80, "Consumer Staples": 0.90,
        "Communication Services": 0.80,
    },
    "Consumer Discretionary": {
        "Industrials": 1.30, "Materials": 1.20, "Technology": 1.15,
        "Communication Services": 1.20, "Financials": 1.10, "Energy": 0.90,
        "Consumer Staples": 1.05, "Health Care": 0.75, "Utilities": 0.85,
        "Real Estate": 0.90, "Consumer Discretionary": 1.10,
    },
    "Consumer Staples": {
        "Energy": 1.15, "Materials": 1.25, "Industrials": 1.10,
        "Communication Services": 1.15, "Financials": 1.00, "Technology": 1.05,
        "Real Estate": 0.85, "Utilities": 0.95, "Health Care": 0.85,
        "Consumer Staples": 1.25, "Consumer Discretionary": 0.90,
    },
    "Health Care": {
        "Technology": 1.30, "Health Care": 1.40, "Financials": 1.05,
        "Industrials": 1.00, "Materials": 0.95, "Energy": 0.80,
        "Consumer Staples": 0.95, "Utilities": 0.90, "Real Estate": 0.85,
        "Communication Services": 0.95, "Consumer Discretionary": 0.85,
    },
    "Utilities": {
        "Energy": 2.60, "Utilities": 1.55, "Industrials": 1.15, "Materials": 1.10,
        "Financials": 1.05, "Technology": 0.95, "Real Estate": 0.90,
        "Consumer Staples": 0.80, "Health Care": 0.70, "Consumer Discretionary": 0.75,
        "Communication Services": 0.80,
    },
    "Materials": {
        "Energy": 1.85, "Materials": 1.60, "Industrials": 1.25, "Technology": 0.95,
        "Financials": 0.90, "Utilities": 1.00, "Real Estate": 0.80,
        "Consumer Staples": 0.85, "Health Care": 0.70, "Consumer Discretionary": 0.85,
        "Communication Services": 0.75,
    },
    "Real Estate": {
        "Financials": 1.95, "Industrials": 1.25, "Materials": 1.20, "Energy": 0.95,
        "Technology": 1.00, "Utilities": 1.15, "Real Estate": 1.30,
        "Consumer Staples": 0.70, "Health Care": 0.65, "Consumer Discretionary": 0.80,
        "Communication Services": 0.85,
    },
    "Communication Services": {
        "Technology": 1.70, "Communication Services": 1.45, "Industrials": 1.10,
        "Materials": 1.05, "Energy": 0.90, "Financials": 1.00, "Utilities": 1.10,
        "Real Estate": 1.05, "Consumer Staples": 0.80, "Health Care": 0.75,
        "Consumer Discretionary": 0.95,
    },
}


def build_io_matrix() -> np.ndarray:
    """Assemble the 11x11 technical-coefficient matrix ``A``.

    ``A[i, j]`` = input from supplying sector ``i`` required per unit of output in
    buying sector ``j``. Column ``j`` sums to that sector's intermediate-input share,
    which is always well below 1, so the economy is productive.

    The matrix is dense by construction. Real I-O tables have small but pervasive
    cross-links, and the ones that matter here (Energy into everything, Finance into
    Real Estate) are encoded in ``_PULL`` rather than left to a synthetic sparsity.
    """
    A = np.zeros((N_SECTORS, N_SECTORS), dtype=float)
    for buying, share in _BASE_INPUT_SHARE.items():
        j = SECTOR_INDEX[buying]
        pulls = _PULL[buying]
        weights = np.array([pulls.get(s, 1.0) for s in SECTORS], dtype=float)
        weights = weights / weights.sum()
        A[:, j] = weights * share
    return A


#: The matrix, built once at import. See ``validate_io_matrix`` for the invariants.
IO_MATRIX: Final[np.ndarray] = build_io_matrix()


def validate_io_matrix(A: np.ndarray | None = None) -> dict[str, float]:
    """Assert the I-O invariants and return the diagnostics.

    Raises ``ValueError`` on a violation. Called at import so a bad edit to ``_PULL`` or
    ``_BASE_INPUT_SHARE`` fails loudly at start-up rather than producing a plausible
    but wrong propagation later.

    The invariants:
      * non-negative coefficients;
      * every column sum below ``MAX_COLUMN_SUM`` — the productivity condition that
        makes ``(I - A)^-1`` a convergent Neumann series;
      * the spectral radius of ``A`` strictly below 1, which is the same statement
        independent of the column-sum sufficient condition.
    """
    A = IO_MATRIX if A is None else np.asarray(A, dtype=float)
    if A.shape != (N_SECTORS, N_SECTORS):
        raise ValueError(f"I-O matrix must be {N_SECTORS}x{N_SECTORS}, got {A.shape}")
    if not np.all(np.isfinite(A)):
        raise ValueError("I-O matrix contains non-finite values")
    if np.any(A < 0):
        raise ValueError("I-O matrix contains negative coefficients")

    col_sums = A.sum(axis=0)
    max_col = 0.90  # headroom below 1.0 so a 252-day rollout stays bounded
    if float(col_sums.max()) >= max_col:
        worst = SECTORS[int(np.argmax(col_sums))]
        raise ValueError(
            f"I-O column sum for {worst!r} is {col_sums.max():.3f} >= {max_col}; "
            "the sector is not productive and (I - A)^-1 will diverge"
        )

    radius = float(np.max(np.abs(np.linalg.eigvals(A))))
    if radius >= 1.0:
        raise ValueError(f"I-O spectral radius {radius:.3f} >= 1; propagation diverges")

    return {
        "max_column_sum": float(col_sums.max()),
        "min_column_sum": float(col_sums.min()),
        "spectral_radius": radius,
        "total_intermediate_share": float(col_sums.sum() / N_SECTORS),
    }


# Fail at import, not at 3am inside a rollout.
IO_DIAGNOSTICS: Final[dict[str, float]] = validate_io_matrix()


def leontief_inverse(A: np.ndarray | None = None) -> np.ndarray:
    """``(I - A)^-1`` — total (direct + indirect) requirements per unit of final demand."""
    A = IO_MATRIX if A is None else np.asarray(A, dtype=float)
    return np.linalg.inv(np.eye(N_SECTORS) - A)


# --------------------------------------------------------------------------- #
# Micro: valuation
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ValuationParams:
    """Bounded fair-multiple model.

    A raw Gordon form ``(1-b)/(r-g)`` is unusable in a 252-day rollout: it goes
    negative once ``g > r`` and to infinity as ``r -> g``, and either outcome would be
    read by the agent as a valuation signal rather than a model failure. So the
    denominator is floored, the whole multiple is passed through a tanh that saturates
    smoothly instead of exploding, and the result is hard-clamped.
    """

    #: Floor on (discount rate - growth), in percentage points. 1.5pp keeps a
    #: high-growth/low-rate combination from producing a triple-digit multiple.
    min_spread: float = 1.5
    pe_min: float = 4.0
    pe_max: float = 60.0
    #: Multiple at the neutral point of the tanh, before adjustment.
    pe_neutral: float = 16.0
    #: Scale of the tanh, in P/E units. Larger = flatter response.
    pe_scale: float = 11.0
    #: How strongly a wide credit spread compresses the multiple, per 100bp.
    credit_compression_per_100bp: float = 0.35
    #: Equity risk premium baseline and its sensitivity to the regime.
    erp_base: float = 4.0
    erp_stress_add: float = 2.5
    max_daily_price_index_move: float = 0.12   # 12% daily clamp on the sector index


# --------------------------------------------------------------------------- #
# Household cohorts (spec §2.2C, kept deliberately simple)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CohortSpec:
    """An income cohort. MPC is the coefficient that makes stimulus asymmetric.

    The bottom cohort spends most of a marginal dollar and the top cohort very little,
    which is why a transfer and a rate cut are not interchangeable in this model.
    """

    name: str
    population_share: float
    income_share: float
    mpc: float
    excess_savings: float = 0.0     # in units of monthly income
    delinquency_rate: float = 0.02


COHORTS: Final[tuple[CohortSpec, ...]] = (
    CohortSpec("bottom_50", population_share=0.50, income_share=0.20, mpc=0.85, excess_savings=0.4),
    CohortSpec("middle_40", population_share=0.40, income_share=0.45, mpc=0.55, excess_savings=1.1),
    CohortSpec("top_10", population_share=0.10, income_share=0.35, mpc=0.25, excess_savings=2.6),
)


# --------------------------------------------------------------------------- #
# Regimes
# --------------------------------------------------------------------------- #

#: The four economic regimes from the spec, kept as the *interpretive* vocabulary.
#: They are assigned from the statistics of Axiom's existing GaussianHMM states rather
#: than by a second, competing hidden model (see ``regime.py``).
REGIMES: Final[tuple[str, ...]] = (
    "GOLDILOCKS",
    "OVERHEATING",
    "STAGFLATION",
    "LIQUIDITY_CRISIS",
)
REGIME_INDEX: Final[dict[str, int]] = {r: i for i, r in enumerate(REGIMES)}

#: Prior transition matrix. Slow-moving on the diagonal: regimes are persistent, and a
#: model that flips daily is describing noise. ``regime.py`` makes the off-diagonals
#: endogenous (a hiking cycle or a spread blow-out raises the exit probability).
REGIME_TRANSITION_PRIOR: Final[np.ndarray] = np.array(
    [
        # to:  GOLDILOCKS  OVERHEATING  STAGFLATION  LIQUIDITY_CRISIS
        [0.960, 0.030, 0.008, 0.002],   # from GOLDILOCKS
        [0.045, 0.930, 0.020, 0.005],   # from OVERHEATING
        [0.020, 0.035, 0.925, 0.020],   # from STAGFLATION
        [0.030, 0.020, 0.070, 0.880],   # from LIQUIDITY_CRISIS
    ],
    dtype=float,
)

#: Multipliers applied to volatility (and to the dispersion of Monte Carlo paths) in
#: each regime. The crisis row is what makes a tail draw fat.
REGIME_VOL_MULTIPLIER: Final[dict[str, float]] = {
    "GOLDILOCKS": 0.75,
    "OVERHEATING": 1.05,
    "STAGFLATION": 1.35,
    "LIQUIDITY_CRISIS": 2.40,
}


# --------------------------------------------------------------------------- #
# Simulation limits (guards against a runaway request)
# --------------------------------------------------------------------------- #

MAX_HORIZON_DAYS: Final[int] = 252
MAX_MONTE_CARLO_PATHS: Final[int] = 1000
DEFAULT_MONTE_CARLO_PATHS: Final[int] = 200
MAX_FORK_DEPTH: Final[int] = 8
MAX_SHOCKS_PER_SCENARIO: Final[int] = 24

#: Trading days per year, used to convert year-over-year *flows* into daily steps.
#:
#: This constant exists because the first build of the micro layer mixed units and it
#: was invisible until a 250-day rollout: it applied `labor_share * wage_growth` — an
#: annual margin pressure of ~1.5pp — as if it were a *daily* change, roughly 250x too
#: large. Every sector's margin then ran to -49% and stuck there. Macro series arrive as
#: annualised rates (CPI YoY, GDP YoY, wage YoY) while the tick is daily, so every such
#: term must be divided by this before being applied.
TRADING_DAYS_PER_YEAR: Final[int] = 252
