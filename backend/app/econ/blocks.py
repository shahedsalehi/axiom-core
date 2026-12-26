"""The v3 structural blocks: banking, housing, fiscal, expectations, external, climate, firms.

Axiom's original core is a semi-structural macro model with a micro sector network. The next
accuracy gaps are the blocks that make a recession a *financial* event rather than a generic demand
shock, and that make a debt path and an inflation expectation path explicit.

These functions are deliberately pure and shape-agnostic: they work on Python floats (the scalar
engine) and on NumPy arrays (the ensemble) with the same equations. That is the only way the
single-path state and the Monte Carlo paths can be guaranteed to agree.

Every block is a small, documented reduced form, not a structural estimated model. The point is to
make the channel explicit and shockable, not to claim a bank balance-sheet identity.
"""

from __future__ import annotations

import numpy as np

from .params import BLOCS

#: Which fields each block exposes, in display order. The shock vocabulary and the UI picker
#: derive from this mapping, so a new field is one edit here.
BLOCK_FIELDS: dict[str, tuple[str, ...]] = {
    "banking": ("capital_ratio", "credit_growth_yoy", "lending_standards", "npl_rate", "financial_drag"),
    "housing": ("price_index", "mortgage_rate", "price_growth_yoy", "investment_yoy", "demand_impulse"),
    "fiscal": ("debt_pct_gdp", "primary_deficit", "structural_deficit", "fiscal_impulse", "debt_service_pct_gdp"),
    "expectations": ("inflation_expectations", "credibility", "expected_policy_rate"),
    "external": ("net_exports_pct_gdp", "terms_of_trade", "partner_growth", "external_impulse"),
    "climate": ("carbon_price", "renewable_share", "carbon_cost_pct", "transition_investment"),
    "firms": ("small_credit_access", "small_margin", "large_margin", "small_firm_stress"),
}

_GLOBAL_BLOCKS = ("climate", "firms")


def _a(x) -> np.ndarray:
    return np.asarray(x, dtype=float)


def _clip(x, lo: float, hi: float):
    return np.clip(x, lo, hi)


def initial_blocks(anchors: dict[str, dict[str, float]] | None = None) -> dict:
    """Build the block state for all blocs, seeded from the macro anchors where possible."""
    anchors = anchors or {}
    out: dict[str, dict[str, dict[str, float]]] = {
        name: {} for name in BLOCK_FIELDS
    }
    for b in BLOCS:
        a = anchors.get(b, {})
        us = 1.0 if b == "US" else 0.0
        out["banking"][b] = {
            "capital_ratio": float(a.get("bank_capital_ratio", 12.0)),
            "credit_growth_yoy": float(a.get("credit_growth_yoy", 6.0)),
            "lending_standards": float(a.get("lending_standards", 50.0)),
            "npl_rate": float(a.get("npl_rate", 2.0)),
            "financial_drag": 0.0,
        }
        out["housing"][b] = {
            "price_index": float(a.get("house_price_index", 100.0)),
            "mortgage_rate": float(a.get("mortgage_rate", a.get("ten_year_yield", 4.0) + 1.5)),
            "price_growth_yoy": float(a.get("house_price_growth_yoy", 2.0)),
            "investment_yoy": float(a.get("housing_investment_yoy", 3.0)),
            "demand_impulse": 0.0,
        }
        out["fiscal"][b] = {
            "debt_pct_gdp": float(a.get("debt_pct_gdp", 100.0 if us else 80.0)),
            "primary_deficit": float(a.get("primary_deficit_pct_gdp", 4.0)),
            "structural_deficit": float(a.get("structural_deficit_pct_gdp", 4.0)),
            "fiscal_impulse": 0.0,
            "debt_service_pct_gdp": 0.0,
        }
        out["expectations"][b] = {
            "inflation_expectations": float(a.get("cpi_core_yoy", 2.5)),
            "credibility": float(a.get("credibility", 0.7)),
            "expected_policy_rate": float(a.get("policy_rate", 4.0)),
        }
        out["external"][b] = {
            "net_exports_pct_gdp": float(a.get("net_exports_pct_gdp", -2.0 if us else 1.0)),
            "terms_of_trade": float(a.get("terms_of_trade", 100.0)),
            "partner_growth": float(a.get("partner_growth", 3.0)),
            "external_impulse": 0.0,
        }
    out["climate"]["GLOBAL"] = {
        "carbon_price": 50.0,
        "renewable_share": 0.20,
        "carbon_cost_pct": 0.0,
        "transition_investment": 0.0,
    }
    out["firms"]["GLOBAL"] = {
        "small_credit_access": 50.0,
        "small_margin": 10.0,
        "large_margin": 16.0,
        "small_firm_stress": 0.0,
    }
    for name in _GLOBAL_BLOCKS:
        out[name].setdefault("GLOBAL", {})
    return out


def step_bloc(prev: dict, inputs: dict, *, tuning: dict | None = None) -> dict:
    """Advance banking, housing, fiscal, expectations and external for one bloc.

    ``tuning`` is a multiplier map used by the structural-sensitivity study (for example
    ``{"financial_drag": 1.5}``). It never changes the default path.
    """
    tuning = tuning or {}
    drag_scale = float(tuning.get("financial_drag", 1.0))
    housing_scale = float(tuning.get("housing_demand", 1.0))
    fiscal_scale = float(tuning.get("fiscal_multiplier", 1.0))
    gap = _a(inputs["gap"])
    policy = _a(inputs["policy_rate"])
    ten_year = _a(inputs["tenor_10y"])
    hy = _a(inputs["hy_spread"])
    vix = _a(inputs["vix"])
    liquidity = _a(inputs["liquidity"])
    cpi = _a(inputs["cpi_core"])
    gdp_growth = _a(inputs["gdp_growth"])
    global_gap = _a(inputs["global_gap"])
    fx_change = _a(inputs["fx_change"])
    primary_deficit = _a(inputs["primary_deficit"])

    # ---- banking --------------------------------------------------------- #
    bank = prev.get("banking") or {}
    stress = (
        np.maximum(hy - 380.0, 0.0) / 100.0
        + np.maximum(vix - 16.0, 0.0) / 16.0
        + np.maximum(1.0 - liquidity, 0.0)
    )
    capital = _clip(0.97 * _a(bank.get("capital_ratio", 12.0)) + 0.03 * (13.0 - 0.8 * stress), 4.0, 25.0)
    standards = _clip(
        0.95 * _a(bank.get("lending_standards", 50.0)) + 0.05 * (50.0 + 4.0 * stress - 2.0 * gap),
        0.0,
        100.0,
    )
    credit = _clip(
        0.92 * _a(bank.get("credit_growth_yoy", 6.0))
        + 0.08 * (6.0 + 0.8 * gap - 0.8 * (standards - 50.0) / 10.0 - 0.3 * (policy - 4.0)),
        -25.0,
        30.0,
    )
    npl = _clip(
        0.97 * _a(bank.get("npl_rate", 2.0))
        + 0.03 * (2.0 + 0.6 * np.maximum(-gap, 0.0) + 0.01 * np.maximum(hy - 380.0, 0.0)),
        0.0,
        30.0,
    )
    small_stress = _a(inputs.get("small_firm_stress", 0.0))
    drag = -(
        0.004 * np.maximum(standards - 50.0, 0.0) / 10.0
        + 0.003 * np.maximum(6.0 - credit, 0.0)
        + 0.002 * np.maximum(npl - 2.0, 0.0)
        + 0.002 * np.maximum(small_stress, 0.0)
    )
    drag = drag * drag_scale

    # ---- housing --------------------------------------------------------- #
    house = prev.get("housing") or {}
    mortgage = _clip(
        0.90 * _a(house.get("mortgage_rate", ten_year + 1.5)) + 0.10 * (ten_year + 1.5),
        1.0,
        20.0,
    )
    price_growth = _clip(
        0.90 * _a(house.get("price_growth_yoy", 2.0))
        + 0.10 * (2.0 + 0.5 * gap - 1.2 * (mortgage - 5.0) - 0.15 * (standards - 50.0)),
        -35.0,
        35.0,
    )
    price = np.maximum(
        _a(house.get("price_index", 100.0)) * (1.0 + price_growth / 100.0 / 365.0), 10.0
    )
    investment = _clip(
        0.90 * _a(house.get("investment_yoy", 3.0))
        + 0.10 * (3.0 + 1.0 * gap - 2.0 * (mortgage - 5.0)),
        -45.0,
        45.0,
    )
    housing_demand = 0.002 * price_growth + 0.001 * (investment - 3.0)
    # A level shock to house prices is a wealth shock even before it shows up in the growth rate:
    # 100 is the model's base index, so a 20% re-rating adds a small demand impulse.
    housing_demand = housing_demand + 0.0005 * (price / 100.0 - 1.0) * 100.0
    housing_demand = housing_demand * housing_scale

    # ---- fiscal ---------------------------------------------------------- #
    fiscal = prev.get("fiscal") or {}
    structural = _a(fiscal.get("structural_deficit", 4.0))
    deficit = _clip(
        0.98 * primary_deficit + 0.02 * (structural - 0.35 * gap),
        -20.0,
        40.0,
    )
    debt = np.maximum(
        _a(fiscal.get("debt_pct_gdp", 100.0))
        + deficit / 365.0
        + _a(fiscal.get("debt_pct_gdp", 100.0)) * (ten_year / 36500.0 - gdp_growth / 36500.0),
        0.0,
    )
    fiscal_impulse = -0.05 * deficit * fiscal_scale
    debt_service = _clip(debt * ten_year / 100.0 * 0.35, 0.0, 30.0)

    # ---- expectations ---------------------------------------------------- #
    exp = prev.get("expectations") or {}
    credibility = _clip(
        0.95 * _a(exp.get("credibility", 0.7))
        + 0.05 * (1.0 - np.minimum(np.abs(cpi - 2.0) / 6.0, 1.0) * 0.5),
        0.0,
        1.0,
    )
    expectations = _clip(
        credibility * 2.0
        + (1.0 - credibility)
        * (0.7 * _a(exp.get("inflation_expectations", cpi)) + 0.3 * cpi),
        -5.0,
        20.0,
    )
    expected_policy = _clip(
        0.85 * _a(exp.get("expected_policy_rate", policy))
        + 0.15 * (2.0 + cpi + 0.5 * (cpi - 2.0) + 0.5 * gap),
        -5.0,
        25.0,
    )

    # ---- external -------------------------------------------------------- #
    ext = prev.get("external") or {}
    net_exports = _clip(
        0.90 * _a(ext.get("net_exports_pct_gdp", -2.0))
        + 0.10 * (-2.0 + 0.4 * global_gap - 0.15 * fx_change),
        -15.0,
        15.0,
    )
    terms = _clip(
        0.95 * _a(ext.get("terms_of_trade", 100.0)) + 0.05 * (100.0 - 0.5 * fx_change),
        50.0,
        200.0,
    )
    partner = _clip(
        0.90 * _a(ext.get("partner_growth", 3.0)) + 0.10 * (3.0 + 0.5 * global_gap),
        -10.0,
        15.0,
    )
    external_impulse = 0.003 * (net_exports + 2.0) + 0.002 * (partner - 3.0)

    return {
        "banking": {
            "capital_ratio": capital,
            "credit_growth_yoy": credit,
            "lending_standards": standards,
            "npl_rate": npl,
            "financial_drag": drag,
        },
        "housing": {
            "price_index": price,
            "mortgage_rate": mortgage,
            "price_growth_yoy": price_growth,
            "investment_yoy": investment,
            "demand_impulse": housing_demand,
        },
        "fiscal": {
            "debt_pct_gdp": debt,
            "primary_deficit": deficit,
            "structural_deficit": structural,
            "fiscal_impulse": fiscal_impulse,
            "debt_service_pct_gdp": debt_service,
        },
        "expectations": {
            "inflation_expectations": expectations,
            "credibility": credibility,
            "expected_policy_rate": expected_policy,
        },
        "external": {
            "net_exports_pct_gdp": net_exports,
            "terms_of_trade": terms,
            "partner_growth": partner,
            "external_impulse": external_impulse,
        },
    }


def step_global(prev: dict, inputs: dict, *, tuning: dict | None = None) -> dict:
    """Advance the global climate and firm-heterogeneity blocks.

    The firm block is deliberately distributional rather than a full agent model: it tracks small
    firms' access to credit and margins separately from large firms, and feeds a small stress term
    back into the banking drag. That is enough to make "the average firm is fine" visibly different
    from "small firms are shut out".
    """
    tuning = tuning or {}
    carbon_scale = float(tuning.get("carbon_cost", 1.0))
    gap = _a(inputs["gap"])
    stress = _a(inputs["stress"])
    climate = prev.get("climate", {}).get("GLOBAL", {})
    firms = prev.get("firms", {}).get("GLOBAL", {})

    carbon = _clip(_a(climate.get("carbon_price", 50.0)), 0.0, 400.0)
    renewable = _clip(_a(climate.get("renewable_share", 0.20)) + 0.00005, 0.0, 1.0)
    transition = _clip(0.95 * _a(climate.get("transition_investment", 0.0)) + 0.05 * (carbon / 100.0), -5.0, 20.0)
    carbon_cost = (0.001 * carbon + 0.02 * transition) * carbon_scale

    access = _clip(
        0.95 * _a(firms.get("small_credit_access", 50.0))
        + 0.05 * (50.0 - 2.0 * stress + 1.0 * gap),
        0.0,
        100.0,
    )
    small_margin = _clip(
        0.95 * _a(firms.get("small_margin", 10.0))
        + 0.05 * (10.0 + 0.5 * gap - 2.0 * stress),
        -25.0,
        35.0,
    )
    large_margin = _clip(
        0.95 * _a(firms.get("large_margin", 16.0))
        + 0.05 * (16.0 + 0.5 * gap - 1.0 * stress),
        -25.0,
        45.0,
    )
    small_stress = _clip(np.maximum(50.0 - access, 0.0) / 10.0, 0.0, 10.0)

    return {
        "climate": {
            "carbon_price": carbon,
            "renewable_share": renewable,
            "carbon_cost_pct": carbon_cost,
            "transition_investment": transition,
        },
        "firms": {
            "small_credit_access": access,
            "small_margin": small_margin,
            "large_margin": large_margin,
            "small_firm_stress": small_stress,
        },
    }


def flatten(blocks: dict) -> dict[str, dict[str, dict[str, float]]]:
    """JSON-safe nested copy with plain floats (the snapshot boundary)."""
    out: dict[str, dict[str, dict[str, float]]] = {}
    for block, by_bloc in (blocks or {}).items():
        out[block] = {}
        for bloc, fields in (by_bloc or {}).items():
            out[block][bloc] = {
                str(k): float(v)
                for k, v in (fields or {}).items()
                if isinstance(v, (int, float, np.floating))
            }
    return out
