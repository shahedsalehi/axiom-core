"""Micro engine: the Leontief supply-chain network and sector fundamentals.

Turns macro deltas (commodity moves, wage growth, policy rate, FX, demand) into
sector-level operating and valuation state.

Four decisions worth stating, because each replaces a modelling shortcut that would
have produced confident nonsense:

**1. Cost propagation uses the full Leontief inverse, not one pass of A.** One matrix
multiply gives only *direct* requirements. An energy shock reaches Technology through
Utilities and Materials as well, and the indirect channels are a large part of the
total. ``(I - A)^-1`` sums every round of the supply chain in closed form, so the
transmission is complete rather than a first-order approximation that quietly
understates the effect on precisely the sectors the agent is asking about.

**2. Margins move with the *gap* between output prices and input costs, not the level.**
A sector whose input costs rise 5% and whose output price rises 5% is unharmed. Only the
shortfall, scaled by ``(1 - pricing_power)``, compresses margin — which is what makes
the model distinguish a commodity producer (input *is* output, fully hedged) from a
utility (input is a pure cost) even though both are "energy-exposed".

**3. Valuation is bounded and saturating** (see ``params.ValuationParams``). The raw
Gordon form goes negative and infinite; this one cannot, and the resulting P/E is
pushed through a tanh so a low-rate regime raises multiples *smoothly* toward a ceiling
instead of producing a "40x fair value" that the agent reads as an opportunity.

**4. The price index is mean-reverting toward fair value, not set to it.** Closing the
valuation gap instantly would make the market step function useless and would let a
single day's model output become a tradeable signal. The gap closes at a rate
(``valuation_closure_rate``) modulated by the regime's risk appetite, so the model
produces a *drift* — which is the only thing an allocator should ever act on.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from .macro import clamp, damp
from .params import (
    IO_MATRIX,
    N_SECTORS,
    SECTOR_BEHAVIOR,
    SECTORS,
    TRADING_DAYS_PER_YEAR,
    ValuationParams,
    leontief_inverse,
)

# --------------------------------------------------------------------------- #
# Supply chain
# --------------------------------------------------------------------------- #

#: Total (direct + indirect) requirement matrix, computed once. ``L[i, j]`` is the
#: output of sector ``i`` needed per unit of final demand for sector ``j``.
TOTAL_REQUIREMENTS: np.ndarray = leontief_inverse(IO_MATRIX)


def propagate_input_costs(sector_price_changes_pct: dict[str, float]) -> np.ndarray:
    """Sector input-cost inflation from upstream price changes, in percent.

    ``cost = L^T @ price_change`` — each buying sector's input cost is the
    total-requirement-weighted sum of its suppliers' price moves. Using ``L`` rather
    than ``A`` is what includes the second- and third-order effects: an energy spike
    raises Materials, which raises Industrials, which raises everything downstream.

    Returns one value per sector in ``SECTORS`` order, so the caller never has to
    reconcile an ordering.
    """
    prices = np.array(
        [float(sector_price_changes_pct.get(s, 0.0)) for s in SECTORS], dtype=float
    )
    # L[:, j] is what buying sector j needs; the cost it faces is the price moves of the
    # sectors it buys from, weighted by those requirements: (A^T-ish) via L^T @ prices.
    cost = TOTAL_REQUIREMENTS.T @ prices
    return np.asarray(cost, dtype=float)


def transmission_orders(source_sector: str, delta_pct: float, *, max_order: int = 3) -> list[dict[str, Any]]:
    """Order-by-order impact of a price move in one sector.

    Explicit matrix powers rather than a graph library: ``A^1`` is the direct effect on
    suppliers' customers, ``A^2`` the second round, and so on. This is exactly what
    "trace the shock" means, and it keeps the result auditable — the agent sees which
    round an effect came from, which a single aggregate number would hide.

    Returns a list of ``{order, sector, impact_pct, via}`` sorted by magnitude within
    each order.
    """
    if source_sector not in SECTORS:
        raise ValueError(f"unknown sector {source_sector!r}")
    idx = SECTORS.index(source_sector)
    out: list[dict[str, Any]] = []
    power = np.eye(N_SECTORS)
    for order in range(1, max_order + 1):
        power = power @ IO_MATRIX
        column = power[:, idx]
        for j, impact in enumerate(column):
            if j == idx or abs(impact) < 1e-6:
                continue
            out.append(
                {
                    "order": order,
                    "sector": SECTORS[j],
                    "impact_pct": float(impact * delta_pct),
                    "via_share": float(impact),
                }
            )
    out.sort(key=lambda r: (r["order"], -abs(r["impact_pct"])))
    return out


def total_cost_impact(source_sector: str, delta_pct: float) -> float:
    """Summed economy-wide input-cost impact of a move in one sector, in percent.

    Uses the Leontief inverse, so it is the complete transmission rather than the sum
    of the first ``max_order`` terms ``transmission_orders`` reports.
    """
    if source_sector not in SECTORS:
        raise ValueError(f"unknown sector {source_sector!r}")
    idx = SECTORS.index(source_sector)
    return float(TOTAL_REQUIREMENTS[:, idx].sum() * delta_pct)


# --------------------------------------------------------------------------- #
# Firm fundamentals
# --------------------------------------------------------------------------- #


def sector_margin(
    sector: str,
    *,
    prev_margin: float,
    output_price_inflation_pct: float,
    input_cost_inflation_pct: float,
    wage_growth_yoy: float,
    demand_growth_pct: float,
    operating_leverage: float = 1.0,
) -> dict[str, float]:
    """Advance one sector's EBITDA margin by one day.

    **Units are the whole story here.** The arguments are annualised rates — a 3.5%
    wage growth, a 2.5% inflation — while the step is one day. The first version of this
    function applied the annual labour pressure as a daily change, which is ~250x too
    large: every sector's margin ran to -49% within a month and stayed there. Internally
    the annual pressure is computed and then divided by the trading year, so the daily
    margin change is a few *basis points* for ordinary inputs and can still be a full
    percentage point in a genuine shock.

    The cost stack is two components with genuinely different behaviour:

      * **Intermediate inputs** — the Leontief-propagated cost, as a share of revenue.
      * **Labour** — wage growth scaled by the sector's labour share.

    ``pricing_power`` decides how much of the total cost increase is recoverable through
    price, and it *degrades* when demand is falling, because a firm with shrinking volume
    has less room to raise price. That is the mechanism which turns a mild cost shock
    into a margin crisis in a downturn.
    """
    beh = SECTOR_BEHAVIOR[sector]
    effective_pricing_power = clamp(
        beh.pricing_power + (0.10 * demand_growth_pct if demand_growth_pct < 0 else 0.0),
        0.0,
        1.0,
    )

    input_share = float(IO_MATRIX[:, SECTORS.index(sector)].sum())
    annual_cost_pressure_pct = (
        input_share * input_cost_inflation_pct
        + beh.labor_share * max(wage_growth_yoy, -10.0)
    )
    annual_recoverable_pct = effective_pricing_power * output_price_inflation_pct

    # Operating leverage: fixed costs spread over more revenue. The coefficient is the
    # sector's own fixed-cost share, so a capital-heavy utility's margin swings more on
    # volume than a software company's.
    annual_demand_effect_pct = (
        beh.fixed_cost_share * clamp(demand_growth_pct, -30.0, 30.0) * operating_leverage
    )

    annual_margin_change = (
        annual_recoverable_pct - annual_cost_pressure_pct + annual_demand_effect_pct
    )
    daily = annual_margin_change / float(TRADING_DAYS_PER_YEAR)

    new_margin = damp(prev_margin + daily, 35.0, 65.0)
    return {
        "ebitda_margin_ttm": new_margin,
        "effective_pricing_power": effective_pricing_power,
        "margin_change_pct": new_margin - prev_margin,
        "margin_change_annual_pp": annual_margin_change,
        "input_cost_inflation_pct": input_cost_inflation_pct,
    }


def forward_eps_growth(
    sector: str,
    *,
    revenue_growth_pct: float,
    margin_change_pct: float,
    prev_margin: float,
) -> float:
    """EPS growth implied by revenue growth and margin change.

    Earnings grow for two reasons — selling more, and keeping more of each sale — and
    the second is a multiplier on the first. Modelling only revenue growth is the classic
    way to understate a margin-driven earnings recession.
    """
    margin_effect = (margin_change_pct / max(abs(prev_margin), 5.0)) * 100.0
    growth = revenue_growth_pct + margin_effect * 1.6
    return damp(growth, 25.0, 80.0)


def debt_service(
    sector: str,
    *,
    policy_rate: float,
    hy_spread_bps: float,
    input_cost_inflation_pct: float,
) -> dict[str, float]:
    """Interest burden and coverage ratio.

    Effective cost of debt is the policy rate plus a leverage-dependent credit spread,
    so a highly geared sector feels a rate rise twice: directly through the rate and
    again through its own spread widening. Coverage falls as both the interest bill and
    the input-cost burden rise.
    """
    beh = SECTOR_BEHAVIOR[sector]
    spread_component = (hy_spread_bps / 100.0) * beh.leverage
    effective_rate = max(policy_rate, 0.0) + spread_component
    interest_burden = effective_rate * beh.leverage
    cost_burden = 0.02 * input_cost_inflation_pct

    coverage = 8.0 / (1.0 + 0.55 * interest_burden + 0.35 * cost_burden)
    return {
        "debt_service_coverage_ratio": float(clamp(coverage, 0.4, 50.0)),
        "effective_cost_of_debt": float(effective_rate),
    }


def fair_multiple(
    sector: str,
    *,
    risk_free_rate: float,
    credit_spread_bps: float,
    growth_pct: float,
    params: ValuationParams,
    stress: float = 0.0,
) -> dict[str, float]:
    """Bounded fair-value P/E, with the equity risk premium decomposed.

    ``ERP = base + beta*spread_component + stress_add*stress``

    then the multiple is formed from the discount rate and growth, floored and pushed
    through a tanh. The **clamp and saturation are the point**: the raw form divides by
    ``(r - g)``, which is negative for any high-growth/low-rate sector and infinite as
    ``r -> g``. Either would surface to the agent as a valuation signal.
    """
    beh = SECTOR_BEHAVIOR[sector]
    spread_erp = (credit_spread_bps / 100.0) * 0.35
    erp = params.erp_base + beh.equity_beta * spread_erp + params.erp_stress_add * stress
    erp = clamp(erp, 1.5, 25.0)

    discount = risk_free_rate + beh.equity_beta * erp + credit_spread_bps / 100.0 * 0.20
    # Duration tilts the discount rate: a long-duration sector is valued on cash flows
    # further out, so the same rate change moves it more.
    discount *= (1.0 + 0.18 * (beh.duration - 1.0))

    spread = max(discount - growth_pct, params.min_spread)
    raw_pe = 100.0 / spread  # 1/(r-g) in percent terms, scaled to a P/E-like number

    # Saturating compression around the neutral multiple. Credit stress narrows it.
    stress_compress = 1.0 - clamp(
        params.credit_compression_per_100bp * (credit_spread_bps / 100.0 - 3.8), -0.5, 0.6
    )
    pe = params.pe_neutral + params.pe_scale * math.tanh(
        (raw_pe - params.pe_neutral) / max(params.pe_scale, 1e-6)
    )
    pe *= stress_compress
    pe = clamp(pe, params.pe_min, params.pe_max)

    return {
        "fair_value_multiple_pe": float(pe),
        "implied_equity_risk_premium": float(erp),
        "discount_rate": float(discount),
    }


def step_price_index(
    *,
    prev_price: float,
    prev_fundamental: float,
    multiple_ratio: float,
    margin_ratio: float,
    regime_risk_appetite: float,
    volatility: float,
    shock_return: float = 0.0,
    params: ValuationParams,
) -> dict[str, float]:
    """Move one sector's price index one day, and update its fundamental anchor.

    This function was rewritten twice, and both failures are worth recording because they
    are the two ways a valuation loop goes wrong.

    **Failure 1 - wrong sign.** The drift was applied so that a *cheap* sector (fair value
    above price) was pushed further DOWN. A cheap asset must be pulled up toward fair
    value; the sign of that relationship is the entire mechanism.

    **Failure 2 - chasing a receding target.** Fair value was recomputed from the current
    price each step, so when rates compressed the fair multiple, fair value fell, the price
    fell after it, and fair value fell again. The gap never closed and every index decayed
    to its floor within weeks. The fix is the `prev_fundamental` anchor: the fair level
    is a *slow-moving state*, nudged only a little by each day's fundamentals, so it cannot
    run away from the price it is meant to attract.

    The result is a stable mean-reverting system: price is pulled toward a persistent
    fundamental anchor, that anchor drifts with the multiple and the margin, and a crisis
    regime can hold price below anchor without changing any fundamental.
    """
    # Two effects, deliberately separated, because conflating them produced a 99% price
    # collapse over 500 days in an earlier build:
    #
    #   * The ANCHOR is the level justified by earnings power. It tracks margins only: a
    #     genuinely more profitable sector is worth more on a permanent basis.
    #   * The RE-RATING is a bounded multiple applied to that anchor. A rate shock that
    #     compresses the fair multiple from 18x to 9x is a real drawdown, but a 0.5 ratio
    #     applied permanently and compounded is not -- it drove the index to 1.0. Real
    #     markets suffer 20-40% de-ratings, so the sensitivity is damped and floored.
    re_rating = clamp(multiple_ratio, 0.55, 1.80) ** 0.85
    earnings_level = prev_fundamental * clamp(margin_ratio, 0.5, 2.0) ** 0.5
    target = min(max(earnings_level * re_rating, 25.0), 400.0)
    fundamental = max(prev_fundamental * 0.95 + target * 0.05, 5.0)

    # Positive when fair value sits ABOVE the price (cheap), so the pull is upward.
    gap_pct = clamp((fundamental / max(prev_price, 1e-6) - 1.0) * 100.0, -80.0, 150.0)

    drift = 0.05 * gap_pct
    drift += regime_risk_appetite * 100.0
    change_pct = clamp(
        drift + shock_return,
        -params.max_daily_price_index_move * 100.0,
        params.max_daily_price_index_move * 100.0,
    )
    new_price = max(prev_price * (1.0 + change_pct / 100.0), 1.0)
    return {
        "market_price_index": float(new_price),
        "fundamental_anchor": float(fundamental),
        "price_change_pct": float(change_pct),
        "valuation_gap_pct": float(gap_pct),
        "volatility": float(volatility),
    }


def sector_revenue_growth(
    sector: str,
    *,
    output_gap: float,
    gdp_growth_yoy: float,
    fx_depreciation_yoy: float,
    cohort_demand_pct: float,
) -> float:
    """Revenue growth for a sector.

    Four channels: the sector's GDP beta (cyclicality), the level of activity, FX
    translation of foreign revenue (a weaker domestic currency *helps* an exporter), and
    the household demand impulse aggregated from the cohorts' MPCs.
    """
    beh = SECTOR_BEHAVIOR[sector]
    cyclical = beh.gdp_beta * gdp_growth_yoy + 1.2 * beh.gdp_beta * output_gap
    fx_effect = beh.fx_export_share * fx_depreciation_yoy
    demand = 0.6 * cohort_demand_pct
    return damp(cyclical + fx_effect + demand, 25.0, 70.0)


def capacity_utilization(
    *,
    output_gap: float,
    prev: float,
) -> float:
    """Capacity utilization tracks the output gap with a lag, bounded at 100% in normal use.

    Allowed slightly above 100 for short periods because that is real (firms run
    overtime), but it saturates — an economy cannot run at 130% indefinitely.
    """
    target = 80.0 + 6.0 * clamp(output_gap, -12.0, 8.0)
    return float(clamp(0.75 * prev + 0.25 * target, 40.0, 105.0))


def inventory_to_sales(
    *,
    output_gap: float,
    prev: float,
    demand_shock: float = 0.0,
) -> float:
    """Inventories build when demand disappoints.

    Inverse to demand: a negative output gap means goods produced for demand that did
    not arrive, so the ratio rises — the classic early-warning signal of a downturn.
    """
    target = 1.35 - 0.09 * clamp(output_gap, -10.0, 10.0) - 0.05 * demand_shock
    return float(clamp(0.85 * prev + 0.15 * target, 0.4, 5.0))


def registry_and_valuation(
    *,
    sectors: list[str],
    margins: dict[str, float],
    eps_growth: dict[str, float],
    coverage: dict[str, float],
    risk_free: float,
    credit_spread_bps: float,
    stress: float,
    params: ValuationParams,
) -> dict[str, dict[str, float]]:
    """Fair multiples for several sectors in one call.

    Convenience wrapper so the orchestrator does not repeat the parameter unpacking;
    the per-sector maths stays in ``fair_multiple``.
    """
    out: dict[str, dict[str, float]] = {}
    for s in sectors:
        out[s] = fair_multiple(
            s,
            risk_free_rate=risk_free,
            credit_spread_bps=credit_spread_bps,
            growth_pct=eps_growth.get(s, 2.0),
            params=params,
            stress=stress,
        )
    return out


__all__ = [
    "TOTAL_REQUIREMENTS",
    "capacity_utilization",
    "debt_service",
    "fair_multiple",
    "forward_eps_growth",
    "inventory_to_sales",
    "propagate_input_costs",
    "registry_and_valuation",
    "sector_margin",
    "sector_revenue_growth",
    "step_price_index",
    "total_cost_impact",
    "transmission_orders",
]
