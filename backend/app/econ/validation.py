"""Directional validation and a model card for the economy simulator.

This is deliberately *not* a forecast backtest. Axiom does not ship a historical macro panel, and
pretending a stylised scenario is a replay would be exactly the kind of confident nonsense the
simulator's epistemic rules exist to prevent.

What can be checked honestly:

* **Directional consistency** — for each named episode, do the variables that should rise/fall
  actually rise/fall versus an unshocked simulation? That catches sign errors and dead channels.
* **Parameter transparency** — every coefficient that changes the answer is listed with its value,
  unit and whether it is estimated, calibrated from an anchor, or an assumption.

A direction score is not a claim of accuracy. It is a regression test with economic content.
"""

from __future__ import annotations

import time

from .library import library
from .orchestrator import EngineState, initial_state
from .schemas import ShockSpec
from .simulate import run_scenario

#: (scenario id, [(series key, direction, label)]). `+` means shocked > no-shock; `-` the reverse.
CHECKS: dict[str, list[tuple[str, str, str]]] = {
    "gfc_2008": [
        ("output_gap_us", "-", "activity falls"),
        ("unemployment_us", "+", "unemployment rises"),
        ("hy_spread_us", "+", "credit spreads widen"),
        ("policy_rate_us", "-", "policy eases"),
    ],
    "covid_2020": [
        ("output_gap_us", "-", "activity stops"),
        ("unemployment_us", "+", "job losses"),
        ("wti", "-", "oil demand collapses"),
    ],
    "inflation_2022": [
        ("cpi_core_us", "+", "core inflation rises"),
        ("policy_rate_us", "+", "policy tightens"),
        ("hy_spread_us", "+", "credit reprices"),
    ],
    "volcker_1980": [
        ("policy_rate_us", "+", "rates rise"),
        ("unemployment_us", "+", "labour market breaks"),
        ("cpi_core_us", "+", "inflation is entrenched at onset"),
    ],
    "stagflation": [
        ("cpi_core_us", "+", "inflation rises"),
        ("output_gap_us", "-", "growth stalls"),
    ],
    "dotcom_2000": [
        ("output_gap_us", "-", "demand cools"),
        ("policy_rate_us", "-", "policy eases"),
    ],
    "housing_credit": [
        ("output_gap_us", "-", "housing drags activity"),
        ("hy_spread_us", "+", "credit widens"),
        ("unemployment_us", "+", "labour market softens"),
    ],
    "china_slowdown": [
        ("output_gap_us", "-", "US trade exposure"),
        ("wti", "-", "commodity demand falls"),
    ],
    "trade_war": [
        ("cpi_core_us", "+", "tariff pass-through"),
        ("output_gap_us", "-", "trade drag"),
    ],
    "ai_boom": [
        ("output_gap_us", "+", "investment boom"),
        ("cpi_core_us", "-", "productivity offsets costs"),
    ],
    "soft_landing": [
        ("cpi_core_us", "-", "inflation cools"),
        ("policy_rate_us", "-", "policy eases"),
        ("output_gap_us", "+", "activity holds"),
    ],
    "oil_embargo": [
        ("wti", "+", "oil triples"),
        ("cpi_core_us", "+", "inflation broadens"),
        ("output_gap_us", "-", "real incomes fall"),
    ],
    "liquidity_crisis": [
        ("vix", "+", "volatility spikes"),
        ("hy_spread_us", "+", "credit widens"),
    ],
    "canadian_housing": [
        ("output_gap_ca", "-", "Canadian housing drags activity"),
        ("policy_rate_ca", "+", "BoC hikes"),
    ],
    "climate_transition": [
        ("blocks.climate.GLOBAL.carbon_price", "+", "carbon price rises"),
        ("cpi_headline_us", "+", "carbon cost reaches headline inflation"),
    ],
}


def _direction(value: float) -> str:
    if value > 0:
        return "+"
    if value < 0:
        return "-"
    return "0"


def directional_scorecard(state: EngineState | None = None) -> dict:
    """Run every library episode and score whether its expected signs materialise."""
    parent = state or initial_state(seed=17)
    rows: list[dict] = []
    passed = 0
    total = 0
    started = time.time()
    for spec in library():
        checks = CHECKS.get(str(spec["id"]))
        if not checks:
            continue
        result = run_scenario(
            parent,
            scenario_name=f"validation:{spec['id']}",
            shocks=[
                ShockSpec(
                    target_variable=s["target_variable"],
                    shock_type=s["shock_type"],
                    magnitude=s["magnitude"],
                    onset_day=s.get("onset_day", 0),
                    decay_half_life_days=s.get("decay_half_life_days", 0),
                    label=s.get("label", ""),
                )
                for s in spec["shocks"]
            ],
            horizon_days=min(int(spec.get("horizon_days") or 30), 20),
            monte_carlo_paths=8,
            seed=17,
            baseline=parent,
        )
        for key, expected, label in checks:
            series = result.series.get(key) or {}
            base = result.baseline_series.get(key) or {}
            actual = float((series.get("p50") or [0.0])[-1]) - float((base.get("p50") or [0.0])[-1])
            got = _direction(actual)
            ok = got == expected
            total += 1
            passed += int(ok)
            rows.append(
                {
                    "scenario": spec["id"],
                    "scenario_name": spec["name"],
                    "check": key,
                    "label": label,
                    "expected": expected,
                    "actual": got,
                    "delta": round(actual, 4),
                    "ok": ok,
                }
            )
    return {
        "score": round(passed / total, 3) if total else None,
        "passed": passed,
        "total": total,
        "rows": rows,
        "failures": [r for r in rows if not r["ok"]],
        "elapsed_ms": round((time.time() - started) * 1000, 1),
        "note": (
            "Directional consistency of stylised episodes against an unshocked simulation. "
            "Not a forecast-error backtest and not evidence of predictive accuracy."
        ),
        "model_metadata": {"epistemic": "validation", "calibrated": False},
    }


def parameter_card() -> list[dict]:
    """The coefficients a reader would need to audit the model, with their provenance."""
    from .params import (
        CreditParams,
        CurveParams,
        FxParams,
        PhillipsParams,
        TaylorParams,
        ValuationParams,
    )

    ph = PhillipsParams()
    cr = CreditParams()
    cv = CurveParams()
    fx = FxParams()
    va = ValuationParams()
    taylor = TaylorParams()
    return [
        {"name": "Taylor inertia (rho)", "value": taylor.rho, "unit": "fraction", "source": "calibrated prior"},
        {"name": "Taylor inflation response (phi_pi)", "value": taylor.phi_pi, "unit": "coefficient", "source": "Taylor (1993)"},
        {"name": "Taylor output response (phi_y)", "value": taylor.phi_y, "unit": "coefficient", "source": "Taylor (1993)"},
        {"name": "Phillips slope (kappa)", "value": ph.kappa, "unit": "coefficient", "source": "calibrated prior"},
        {"name": "Phillips discount (beta)", "value": ph.beta, "unit": "fraction", "source": "calibrated prior"},
        {"name": "Expectation anchor", "value": ph.expectation_anchor, "unit": "fraction", "source": "assumption"},
        {"name": "IG spread baseline", "value": cr.ig_base_bps, "unit": "bps", "source": "calibrated prior"},
        {"name": "HY spread baseline", "value": cr.hy_base_bps, "unit": "bps", "source": "calibrated prior"},
        {"name": "Curve slope policy weight", "value": cv.slope_policy_weight, "unit": "coefficient", "source": "assumption"},
        {"name": "Term premium base", "value": cv.term_premium_base_bps, "unit": "bps", "source": "calibrated prior"},
        {"name": "FX carry weight", "value": fx.carry_weight, "unit": "coefficient", "source": "assumption"},
        {"name": "Valuation P/E neutral", "value": va.pe_neutral, "unit": "multiple", "source": "assumption"},
        {"name": "Block financial drag", "value": 0.004, "unit": "gap/day per 1pp", "source": "v3 assumption"},
        {"name": "Block credit-growth drag", "value": 0.003, "unit": "gap/day", "source": "v3 assumption"},
        {"name": "Housing demand impulse", "value": 0.002, "unit": "gap/day per 1%", "source": "v3 assumption"},
        {"name": "External impulse", "value": 0.003, "unit": "gap/day per pp", "source": "v3 assumption"},
        {"name": "Fiscal multiplier (impulse)", "value": 0.05, "unit": "gap/day per pp deficit", "source": "assumption"},
    ]


def report(state: EngineState | None = None) -> dict:
    score = directional_scorecard(state)
    return {
        **score,
        "parameters": parameter_card(),
        "generated_at": time.time(),
    }
