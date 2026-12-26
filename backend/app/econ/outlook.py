"""Probability-weighted scenario outlook.

A library of equally presented scenarios quietly implies equal likelihood. This module makes the
prior explicit: each episode carries a subjective weight, and the outlook is the weighted average of
its final macro path. The individual rows are returned next to the weighted number so a reader can
see which scenario is pulling the result.

The weights are a communication device, not a forecast. They are stated in `library.PRIOR_WEIGHTS`
and exposed at the top level of the response so they can be challenged rather than hidden.
"""

from __future__ import annotations

import time

from .library import library
from .orchestrator import EngineState, initial_state
from .schemas import ShockSpec
from .simulate import run_scenario

METRICS: tuple[str, ...] = (
    "policy_rate_us",
    "cpi_core_us",
    "output_gap_us",
    "unemployment_us",
    "hy_spread_us",
)


def weighted_outlook(
    ids: list[str] | None = None,
    *,
    horizon_days: int = 20,
    monte_carlo_paths: int = 10,
    seed: int = 17,
    state: EngineState | None = None,
) -> dict:
    """Run the selected episodes and combine their final medians by prior weight."""
    parent = state or initial_state(seed=seed)
    selected = {str(i) for i in (ids or []) if str(i)}
    items = [s for s in library() if not selected or s["id"] in selected]
    if not items:
        return {"rows": [], "weighted": {}, "note": "no scenarios selected"}

    total_weight = sum(float(s.get("probability") or 0.0) for s in items) or float(len(items))
    started = time.time()
    rows: list[dict] = []
    weighted = {metric: 0.0 for metric in METRICS}
    for spec in items:
        weight = float(spec.get("probability") or 0.0)
        if weight <= 0:
            weight = total_weight / len(items)
        w = weight / total_weight
        result = run_scenario(
            parent,
            scenario_name=f"outlook:{spec['id']}",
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
            horizon_days=min(int(spec.get("horizon_days") or horizon_days), horizon_days),
            monte_carlo_paths=monte_carlo_paths,
            seed=seed,
            baseline=parent,
        )
        finals = {}
        for metric in METRICS:
            values = (result.series.get(metric) or {}).get("p50") or []
            value = float(values[-1]) if values else 0.0
            finals[metric] = round(value, 4)
            weighted[metric] += w * value
        rows.append(
            {
                "id": spec["id"],
                "name": spec["name"],
                "category": spec["category"],
                "weight": round(w, 4),
                "prior": round(float(spec.get("probability") or 0.0), 4),
                "final": finals,
            }
        )

    return {
        "rows": rows,
        "weighted": {k: round(v, 4) for k, v in weighted.items()},
        "weights": {s["id"]: round(float(s.get("probability") or 0.0), 4) for s in items},
        "weight_sum": round(sum(float(s.get("probability") or 0.0) for s in items), 4),
        "horizon_days": horizon_days,
        "paths": monte_carlo_paths,
        "elapsed_ms": round((time.time() - started) * 1000, 1),
        "note": (
            "Weighted average of the selected episodes' final medians. The weights are subjective "
            "priors from the library, not market-implied or estimated probabilities."
        ),
        "model_metadata": {"epistemic": "simulated", "calibrated": False},
    }
