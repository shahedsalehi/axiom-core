"""Scenario sensitivity: which lever actually moves the outcome?

A fan chart tells a reader how uncertain a path is. A tornado tells them *why*: if halving the oil
shock changes the output gap by 0.1pp and halving the credit shock changes it by 1.4pp, the
narrative should spend its time on credit.

This is **shock sensitivity**, not structural parameter estimation. It varies each shock's
magnitude by ±50% and holds the rest at the specified path. That is the question a scenario user
actually asks ("which assumption is driving this result?"), and it is honest about the other
sensitivity — structural coefficients — still being a roadmap item.
"""

from __future__ import annotations

import time

from .orchestrator import EngineState, initial_state
from .schemas import ShockSpec
from .simulate import run_scenario

#: Where the final-path comparison is read. The caller can choose any key in the fan series.
METRICS: tuple[str, ...] = (
    "output_gap_us",
    "cpi_core_us",
    "hy_spread_us",
    "policy_rate_us",
    "unemployment_us",
)


def _run(parent: EngineState, name: str, shocks: list[ShockSpec], horizon: int, paths: int, seed: int):
    return run_scenario(
        parent,
        scenario_name=name,
        shocks=shocks,
        horizon_days=horizon,
        monte_carlo_paths=paths,
        seed=seed,
        baseline=parent,
    )


def _final(result, metric: str) -> float:
    series = result.series.get(metric) or {}
    values = series.get("p50") or []
    return float(values[-1]) if values else 0.0


def _parse(shocks: list[dict]) -> list[ShockSpec]:
    specs: list[ShockSpec] = []
    for item in shocks or []:
        try:
            specs.append(
                ShockSpec(
                    target_variable=str(item["target_variable"]),
                    shock_type=str(item.get("shock_type") or "percentage_change"),
                    magnitude=float(item.get("magnitude") or 0.0),
                    onset_day=int(item.get("onset_day") or 0),
                    decay_half_life_days=int(item.get("decay_half_life_days") or 0),
                    label=str(item.get("label") or ""),
                )
            )
        except Exception:  # noqa: BLE001
            continue
    return specs


def structural_tornado(
    shocks: list[dict],
    *,
    horizon_days: int = 20,
    monte_carlo_paths: int = 30,
    seed: int = 17,
    metric: str = "output_gap_us",
    state: EngineState | None = None,
) -> dict:
    """Vary the four block coefficients a scenario reader would question most."""
    parent = state or initial_state(seed=seed)
    metric = metric if metric in METRICS else "output_gap_us"
    specs = _parse(shocks)
    if not specs:
        return {
            "metric": metric,
            "mode": "structural",
            "rows": [],
            "base": 0.0,
            "note": "no shocks supplied",
        }
    started = time.time()
    base_result = _run(parent, "structural:base", specs, horizon_days, monte_carlo_paths, seed)
    base_value = _final(base_result, metric)
    rows = []
    for key, label in (
        ("financial_drag", "Financial-conditions drag"),
        ("housing_demand", "Housing wealth / demand"),
        ("fiscal_multiplier", "Fiscal multiplier"),
        ("carbon_cost", "Carbon cost pass-through"),
    ):
        row = {"shock": key, "label": label, "base_magnitude": 1.0}
        for factor, side in ((0.5, "low"), (1.5, "high")):
            result = run_scenario(
                parent,
                scenario_name=f"structural:{key}:{side}",
                shocks=specs,
                horizon_days=horizon_days,
                monte_carlo_paths=monte_carlo_paths,
                seed=seed,
                baseline=parent,
                tuning={key: factor},
            )
            row[side] = round(_final(result, metric), 4)
        row["swing"] = round(abs(row["high"] - row["low"]), 4)
        rows.append(row)
    rows.sort(key=lambda r: r["swing"], reverse=True)
    return {
        "metric": metric,
        "mode": "structural",
        "base": round(base_value, 4),
        "rows": rows,
        "horizon_days": horizon_days,
        "paths": monte_carlo_paths,
        "seed": seed,
        "elapsed_ms": round((time.time() - started) * 1000, 1),
        "note": (
            "Each row runs the same shocks with one block coefficient at 0.5x / 1.5x. "
            "This is coefficient sensitivity, not an estimated parameter distribution."
        ),
        "model_metadata": {"epistemic": "simulated", "calibrated": False},
    }


def tornado(
    shocks: list[dict],
    *,
    horizon_days: int = 20,
    monte_carlo_paths: int = 30,
    seed: int = 17,
    metric: str = "output_gap_us",
    state: EngineState | None = None,
) -> dict:
    """Run the base path and each shock at 0.5x / 1.5x; rank by the swing in ``metric``."""
    parent = state or initial_state(seed=seed)
    metric = metric if metric in METRICS else "output_gap_us"
    specs: list[ShockSpec] = []
    for item in shocks or []:
        try:
            specs.append(
                ShockSpec(
                    target_variable=str(item["target_variable"]),
                    shock_type=str(item.get("shock_type") or "percentage_change"),
                    magnitude=float(item.get("magnitude") or 0.0),
                    onset_day=int(item.get("onset_day") or 0),
                    decay_half_life_days=int(item.get("decay_half_life_days") or 0),
                    label=str(item.get("label") or ""),
                )
            )
        except Exception:  # noqa: BLE001 — one malformed row must not kill the study
            continue
    if not specs:
        return {"metric": metric, "rows": [], "base": 0.0, "note": "no shocks supplied"}

    started = time.time()
    base_result = _run(parent, "sensitivity:base", specs, horizon_days, monte_carlo_paths, seed)
    base_value = _final(base_result, metric)
    rows = []
    for index, spec in enumerate(specs):
        row = {
            "shock": spec.target_variable,
            "label": spec.label or spec.target_variable,
            "base_magnitude": spec.magnitude,
        }
        for factor, key in ((0.5, "low"), (1.5, "high")):
            variant = [
                s
                if s is not spec
                else ShockSpec(
                    target_variable=s.target_variable,
                    shock_type=s.shock_type,
                    magnitude=s.magnitude * factor,
                    onset_day=s.onset_day,
                    decay_half_life_days=s.decay_half_life_days,
                    label=s.label,
                )
                for s in specs
            ]
            result = _run(
                parent,
                f"sensitivity:{index}:{key}",
                variant,
                horizon_days,
                monte_carlo_paths,
                seed,
            )
            row[key] = round(_final(result, metric), 4)
        row["swing"] = round(abs(row["high"] - row["low"]), 4)
        rows.append(row)
    rows.sort(key=lambda r: r["swing"], reverse=True)
    return {
        "metric": metric,
        "base": round(base_value, 4),
        "rows": rows,
        "horizon_days": horizon_days,
        "paths": monte_carlo_paths,
        "seed": seed,
        "elapsed_ms": round((time.time() - started) * 1000, 1),
        "note": (
            "Each row holds the other shocks fixed and moves this one to 0.5x / 1.5x. "
            "This is shock sensitivity, not a structural-parameter estimate."
        ),
        "model_metadata": {"epistemic": "simulated", "calibrated": False},
    }
