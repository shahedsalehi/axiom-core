"""Scenario sandbox: fork a state, inject shocks, roll many paths forward.

This is the layer the LLM tools call, and it exists to make one guarantee enforceable:
**a scenario can never mutate the canonical timeline.** Everything here operates on a
copy, and ``run_scenario`` takes the parent state by value and returns a result object
that contains no reference to it.

Three properties the spec asks for, and how each is actually obtained rather than
asserted:

**Reproducibility.** Every scenario carries a seed, and every random draw comes from a
``np.random.default_rng(seed)`` created inside the run. The same seed against the same
parent produces bit-identical percentiles, which is what makes an audited scenario
replayable.

**Cost.** Paths are evaluated by ``ensemble.py`` — an 11x speedup over looping the
scalar tick, measured, which is what puts a 200-path 30-day scenario inside a ~25 ms
budget instead of ~1.1 s.

**Bounded output.** Raw paths are never returned by default. A 1000-path x 252-day
tensor is ~200k numbers: noise in a prompt, and a context cost that would crowd out
everything the model actually needs to reason with. Callers get percentiles at named
horizons, plus the regime-transition probabilities, which is the decision-relevant
summary. ``include_paths`` exists for the UI, and truncates.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from . import regime as regime_mod
from .ensemble import EnsembleState, from_engine_state, resolve_target, step_ensemble
from .orchestrator import EngineState
from .params import (
    BLOCS,
    MAX_FORK_DEPTH,
    MAX_HORIZON_DAYS,
    MAX_MONTE_CARLO_PATHS,
    MAX_SHOCKS_PER_SCENARIO,
    REGIMES,
    SECTORS,
)
from .schemas import ShockSpec, json_safe

#: Horizons reported in every result, in days. Fixed rather than caller-supplied so two
#: scenarios are directly comparable — the agent should be comparing like with like.
REPORT_HORIZONS: tuple[int, ...] = (5, 20)

#: Quantiles reported per variable. 5/50/95 is the tail-and-centre summary the spec asks
#: for (VaR at the 5th percentile), and it is three numbers per variable rather than a
#: distribution nobody will read.
QUANTILES: tuple[float, ...] = (0.05, 0.50, 0.95)


@dataclass
class ScenarioResult:
    """The outcome of a scenario. JSON-safe by construction (see :meth:`to_dict`)."""

    scenario_name: str
    fork_id: str
    parent_snapshot_id: str
    seed: int
    horizon_days: int
    n_paths: int
    shocks: list[dict[str, Any]] = field(default_factory=list)
    horizons: dict[str, Any] = field(default_factory=dict)
    regime_probabilities: dict[str, float] = field(default_factory=dict)
    baseline_regime_probabilities: dict[str, float] = field(default_factory=dict)
    macro_summary: dict[str, Any] = field(default_factory=dict)
    sector_summary: dict[str, Any] = field(default_factory=dict)
    divergence: dict[str, Any] = field(default_factory=dict)
    #: Per-day quantile bands for the fan chart. One entry per variable, with p05/p25/p50/p75/p95
    #: lists of length `horizon_days`. The named horizons above are the tables; this is the shape.
    series: dict[str, Any] = field(default_factory=dict)
    #: The same bands for the unshocked baseline, so a chart can show "the shock vs no shock".
    baseline_series: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    truncated_paths: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return json_safe(
            {
                "scenario_name": self.scenario_name,
                "fork_id": self.fork_id,
                "parent_snapshot_id": self.parent_snapshot_id,
                "seed": self.seed,
                "horizon_days": self.horizon_days,
                "n_paths": self.n_paths,
                "shocks": self.shocks,
                "horizons": self.horizons,
                "regime_probabilities": self.regime_probabilities,
                "baseline_regime_probabilities": self.baseline_regime_probabilities,
                "macro_summary": self.macro_summary,
                "sector_summary": self.sector_summary,
                "divergence": self.divergence,
                "series": self.series,
                "baseline_series": self.baseline_series,
                "elapsed_ms": round(self.elapsed_ms, 2),
                "truncated_paths": self.truncated_paths,
                "notes": self.notes,
                "model_metadata": {
                    "epistemic": "simulated",
                    "note": (
                        "All values are model output, not observations. Percentiles are "
                        "over Monte Carlo paths from one calibrated starting state."
                    ),
                },
            }
        )


def _sanitise_shocks(shocks: list[ShockSpec]) -> tuple[list[ShockSpec], list[str]]:
    """Validate targets and cap the count. Unknown targets are dropped, not fatal.

    A scenario naming a field this model version does not have should degrade to a
    smaller scenario rather than fail a research run — but the dropped names are
    reported so the caller can see the scenario was not applied as written.
    """
    kept: list[ShockSpec] = []
    dropped: list[str] = []
    for s in shocks[:MAX_SHOCKS_PER_SCENARIO]:
        if resolve_target(s.target_variable) is None:
            dropped.append(s.target_variable)
        else:
            kept.append(s)
    if len(shocks) > MAX_SHOCKS_PER_SCENARIO:
        dropped.extend(s.target_variable for s in shocks[MAX_SHOCKS_PER_SCENARIO:])
    return kept, dropped


#: Fields stored in **percent**. A `magnitude` for one of these is read as basis points and
#: converted to percent (`+200bp` -> 2.00). Spread fields are already stored in basis points, so
#: they must NOT be divided again: doing that turned a +900bp credit shock into +9bp, which looked
#: like a dead channel rather than the unit bug it was.
_PCT_RATE_FIELDS: frozenset[str] = frozenset({"policy_rate", "mortgage_rate", "lending_rate"})


def _shock_delta(field_name: str, shock_type: str, magnitude: float) -> float:
    """Convert a shock magnitude into the additive delta the engine applies.

    * ``absolute_delta_bps`` — basis points for rate/spread fields, raw units otherwise.
    * ``percentage_change`` / ``override_value`` — passed through as a fraction/level
      delta. A true hard override would be re-applied on every day of the horizon and
      would pin the variable, which is never what a scenario intends.
    """
    if shock_type == "absolute_delta_bps" and field_name in _PCT_RATE_FIELDS:
        return float(magnitude) / 100.0
    return float(magnitude)


def shock_schedule(
    shocks: list[ShockSpec], horizon_days: int
) -> list[tuple[int, str, str, str, float]]:
    """Resolve shocks into ``(day, scope, key, field, delta)`` events.

    Magnitude is converted once, here, into an additive delta appropriate to the
    target's units — basis points for rates and spreads, percent for everything else.
    Doing it per-step inside NumPy would mean carrying the shock type through the hot
    loop.

    Decay is applied as an exponential half-life from the onset day, so a transient
    shock fades and a permanent one (``decay_half_life_days = 0``) does not.
    """
    events: list[tuple[int, str, str, str, float]] = []
    for s in shocks:
        target = resolve_target(s.target_variable)
        if target is None:
            continue
        scope, key, field_name = target
        delta = _shock_delta(field_name, s.shock_type, s.magnitude)
        for day in range(max(s.onset_day, 0), horizon_days):
            elapsed = day - s.onset_day
            if s.decay_half_life_days > 0:
                factor = 0.5 ** (elapsed / float(s.decay_half_life_days))
            else:
                factor = 1.0
            if factor < 1e-3:
                break
            events.append((day, scope, key, field_name, delta * factor))
    return events


def _quantiles(values: np.ndarray) -> dict[str, float]:
    if values.size == 0:
        return {f"p{int(q * 100)}": 0.0 for q in QUANTILES}
    qs = np.quantile(values, QUANTILES)
    return {f"p{int(q * 100)}": float(v) for q, v in zip(QUANTILES, qs)}


#: The fan chart keeps five bands, not three: the 25-75 interquartile band is what a reader
#: actually uses to judge "how uncertain is this", while 5/95 keeps the tail visible.
SERIES_QUANTILES: tuple[float, ...] = (0.05, 0.25, 0.50, 0.75, 0.95)


def _series_quantiles(values: np.ndarray) -> dict[str, float]:
    if values.size == 0:
        return {f"p{int(q * 100):02d}": 0.0 for q in SERIES_QUANTILES}
    return {
        f"p{int(q * 100):02d}": float(v)
        for q, v in zip(SERIES_QUANTILES, np.quantile(values, SERIES_QUANTILES))
    }


def _collect_series(ens, store: dict[str, Any]) -> None:
    """Append one day of fan-chart bands to ``store`` (mutates in place)."""
    us = BLOCS.index("US")
    ca = BLOCS.index("CA")
    fields = {
        "policy_rate_us": ens.policy_rate[:, us],
        "policy_rate_ca": ens.policy_rate[:, ca],
        "cpi_core_ca": ens.cpi_core[:, ca],
        "output_gap_ca": ens.output_gap[:, ca],
        "cpi_core_us": ens.cpi_core[:, us],
        "cpi_headline_us": ens.cpi_headline[:, us],
        "output_gap_us": ens.output_gap[:, us],
        "unemployment_us": ens.unemployment[:, us],
        "wage_growth_us": ens.wage_growth[:, us],
        "gdp_growth_us": ens.gdp_growth[:, us],
        "hy_spread_us": ens.hy_spread[:, us],
        "ig_spread_us": ens.ig_spread[:, us],
        "curve_10y_us": ens.curve[:, us, 4],
        "curve_2y_us": ens.curve[:, us, 2],
        "spread_10y2y_us": ens.curve[:, us, 4] - ens.curve[:, us, 2],
        "wti": ens.wti,
        "usd_cad": ens.usd_cad,
        "vix": ens.vix,
        "liquidity": ens.liquidity,
    }
    for name, values in fields.items():
        bucket = store.setdefault(name, {k: [] for k in ("p05", "p25", "p50", "p75", "p95")})
        q = _series_quantiles(np.asarray(values))
        for key in bucket:
            bucket[key].append(q[key])
    # The v3 blocks are part of the result, not a separate endpoint: the lab's model-block cards
    # and the validation scorecard both read the same path. Keep US + the global blocks to bound
    # the payload; CA is available through the same keys when selected.
    for block, by_bloc in ens.blocks.items():
        for bloc, block_fields in by_bloc.items():
            if bloc not in ("US", "GLOBAL"):
                continue
            for field_name, values in block_fields.items():
                name = f"blocks.{block}.{bloc}.{field_name}"
                bucket = store.setdefault(
                    name, {k: [] for k in ("p05", "p25", "p50", "p75", "p95")}
                )
                q = _series_quantiles(np.asarray(values))
                for key in bucket:
                    bucket[key].append(q[key])
    # Sector indices: median only. A 5-band, 11-sector path matrix is ~14k numbers and the
    # heatmap only needs the middle path; macro variables carry the uncertainty display.
    sectors = store.setdefault("sector_price_index_p50", {})
    for i, name in enumerate(SECTORS):
        sectors.setdefault(name, []).append(float(np.median(ens.price_index[:, i])))


def run_scenario(
    parent: EngineState,
    *,
    scenario_name: str,
    shocks: list[ShockSpec] | None = None,
    horizon_days: int = 30,
    monte_carlo_paths: int = 200,
    seed: int = 0,
    fork_id: str = "",
    baseline: EngineState | None = None,
    include_paths: bool = False,
    tuning: dict | None = None,
) -> ScenarioResult:
    """Fork ``parent``, apply ``shocks``, and roll ``monte_carlo_paths`` forward.

    ``parent`` is never mutated: it is read to build the ensemble, and nothing writes
    back. ``baseline``, when supplied, is an *unshocked* state used to report the
    divergence — the difference the shock actually made, which is usually the number
    the agent wants rather than the absolute level.

    Returns a :class:`ScenarioResult`; call ``.to_dict()`` for the JSON-safe view.
    """
    t0 = time.perf_counter()
    shocks = shocks or []
    horizon = int(np.clip(horizon_days, 1, MAX_HORIZON_DAYS))
    paths = int(np.clip(monte_carlo_paths, 1, MAX_MONTE_CARLO_PATHS))

    kept, dropped = _sanitise_shocks(shocks)
    notes: list[str] = []
    if dropped:
        notes.append(
            f"{len(dropped)} shock target(s) are not recognised and were not applied: "
            + ", ".join(sorted(set(dropped))[:6])
        )

    schedule = shock_schedule(kept, horizon)
    by_day: dict[int, list[tuple[str, str, str, float]]] = {}
    for day, scope, key, field_name, magnitude in schedule:
        by_day.setdefault(day, []).append((scope, key, field_name, magnitude))

    ens = from_engine_state(parent, n_paths=paths)
    # A counterfactual is only honest if the baseline is simulated too. Comparing a shocked
    # 30-day path against the *starting* value confounds the shock with the model's own drift
    # (and was labelled "baseline run" while doing it). Same path count, same horizon, separate
    # RNG so the comparison is distribution-to-distribution.
    base_ens = from_engine_state(baseline, n_paths=paths) if baseline is not None else None
    base_rng = np.random.default_rng(seed) if base_ens is not None else None
    series: dict[str, Any] = {}
    baseline_series: dict[str, Any] = {}
    parent_id = parent.snapshot_id
    rng = np.random.default_rng(seed)

    # Pre-shock baselines, captured ONCE from the starting state. A persistent override
    # holds the shocked variable at (this baseline + the shock's current size), so the shock
    # is a genuine sustained excursion rather than a daily increment that the variable's own
    # dynamics partly undo -- which is what made "+500bp on HY" land at +28bp.
    #
    # Captured per run and passed explicitly, so concurrent scenarios cannot interfere (a
    # module-level registry would).
    from .ensemble import _target_array

    overlays: list[dict[str, Any]] = []
    for spec in kept:
        target = resolve_target(spec.target_variable)
        if target is None:
            continue
        scope, key, field_name = target
        arr = _target_array(ens, scope, key, field_name)
        if arr is None:
            continue
        overlays.append(
            {
                "scope": scope,
                "key": key,
                "field": field_name,
                "onset": int(spec.onset_day),
                "half_life": int(spec.decay_half_life_days),
                # A percentage_change shock scales the variable's own starting level;
                # everything else is an absolute delta in the field's units.
                "base": arr.copy(),
                "kind": spec.shock_type,
                "magnitude": float(spec.magnitude),
            }
        )

    # Snapshot the pre-shock regime distribution before any step. When a baseline is supplied we
    # replace this with the *simulated* unshocked distribution at the horizon below; comparing a
    # shocked end-state with a pre-shock state would attribute the model's own drift to the shock.
    initial_probs = _regime_distribution(ens)
    horizon_snapshots: dict[int, dict[str, Any]] = {}

    for day in range(horizon):
        step_ensemble(
            ens,
            rng=rng,
            shock_targets=by_day.get(day),
            persistent_shocks=_overlays_for_day(overlays, day),
            tuning=tuning,
        )
        _collect_series(ens, series)
        if base_ens is not None:
            step_ensemble(base_ens, rng=base_rng)
            _collect_series(base_ens, baseline_series)
        if (day + 1) in REPORT_HORIZONS or (day + 1) == horizon:
            horizon_snapshots[day + 1] = _summarise(ens)

    baseline_probs = _regime_distribution(base_ens) if base_ens is not None else initial_probs
    result = ScenarioResult(
        scenario_name=scenario_name,
        fork_id=fork_id,
        parent_snapshot_id=parent_id,
        seed=seed,
        horizon_days=horizon,
        n_paths=paths,
        shocks=[
            {
                "target_variable": s.target_variable,
                "shock_type": s.shock_type,
                "magnitude": s.magnitude,
                "onset_day": s.onset_day,
                "decay_half_life_days": s.decay_half_life_days,
                "label": s.label,
            }
            for s in kept
        ],
        horizons=horizon_snapshots,
        regime_probabilities=_regime_distribution(ens),
        baseline_regime_probabilities=baseline_probs,
        series=series,
        baseline_series=baseline_series,
        notes=notes,
    )

    if include_paths:
        # A bounded tail of the path matrix: enough to plot, never enough to flood a
        # prompt. 40 paths x the final 60 days is ~26k numbers, and it is opt-in.
        tail = min(60, horizon)
        sample = min(40, paths)
        result.horizons["_paths_sample"] = {
            "note": "truncated sample for display; not for reasoning",
            "n_paths_shown": sample,
            "days_shown": tail,
            "sector_price_index": np.round(ens.price_index[:sample], 3).tolist(),
        }
        result.truncated_paths = True

    if base_ens is not None:
        result.divergence = _divergence(parent, base_ens, ens)

    result.elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if result.elapsed_ms > 2000.0:
        notes.append(
            f"scenario took {result.elapsed_ms:.0f} ms; consider fewer paths or a "
            "shorter horizon"
        )
    return result


def _overlays_for_day(
    overlays: list[dict[str, Any]], day: int
) -> list[tuple[str, str, str, float, Any]] | None:
    """The persistent excitations active on ``day``, with their decayed size.

    Decay applies to the shock's magnitude, never to the state: the override re-establishes
    the level from the captured pre-shock baseline each step, so repeated application cannot
    compound. A `percentage_change` shock keeps its proportional meaning by scaling the
    baseline it was captured against.
    """
    active: list[tuple[str, str, str, float, Any]] = []
    for ov in overlays:
        if day < ov["onset"]:
            continue
        elapsed = day - ov["onset"]
        half_life = ov["half_life"]
        factor = 0.5 ** (elapsed / float(half_life)) if half_life > 0 else 1.0
        if factor < 1e-3:
            continue
        # `_shock_delta` is the single place that knows the units: basis points for rates
        # and spreads, raw units otherwise. Dividing by 100 again here made a +500bp credit
        # shock a +5bp one -- invisible, and it disguised a working mechanism as a broken one.
        delta = _shock_delta(ov["field"], ov["kind"], ov["magnitude"])
        if ov["kind"] == "percentage_change":
            size = (ov["base"] * (delta / 100.0)) * factor
        else:
            size = delta * factor
        active.append((ov["scope"], ov["key"], ov["field"], size, ov["base"]))
    return active or None


def _regime_distribution(ens: EnsembleState) -> dict[str, float]:
    """Fraction of paths ending in each regime."""
    counts = np.bincount(ens.regime_idx, minlength=len(REGIMES)).astype(float)
    total = counts.sum() or 1.0
    return {r: float(c / total) for r, c in zip(REGIMES, counts)}


def _summarise(ens: EnsembleState) -> dict[str, Any]:
    """Percentile summary at one point in time."""
    us = BLOCS.index("US")
    ca = BLOCS.index("CA")
    return {
        "policy_rate_us": _quantiles(ens.policy_rate[:, us]),
        "policy_rate_ca": _quantiles(ens.policy_rate[:, ca]),
        "cpi_core_us": _quantiles(ens.cpi_core[:, us]),
        "output_gap_us": _quantiles(ens.output_gap[:, us]),
        "hy_spread_us": _quantiles(ens.hy_spread[:, us]),
        "curve_10y_us": _quantiles(ens.curve[:, us, 4]),
        "spread_10y2y_us": _quantiles(ens.curve[:, us, 4] - ens.curve[:, us, 2]),
        "wti": _quantiles(ens.wti),
        "usd_cad": _quantiles(ens.usd_cad),
        "regime_probabilities": _regime_distribution(ens),
        "sectors": {
            s: _quantiles(ens.price_index[:, i]) for i, s in enumerate(SECTORS)
        },
    }


def _divergence(parent: EngineState, baseline: EnsembleState, ens: EnsembleState) -> dict[str, Any]:
    """Expected difference versus an unshocked baseline **simulation**.

    Both sides are distributions over the same number of paths and the same horizon. Reporting
    the baseline's mean alongside the difference is deliberate: "policy is 45bp lower than no
    shock" is only meaningful next to where the no-shock path ended up.
    """
    us = BLOCS.index("US")
    return {
        "note": "expected difference versus an unshocked baseline simulated over the same horizon",
        "baseline_means": {
            "policy_rate_us": float(baseline.policy_rate[:, us].mean()),
            "cpi_core_us": float(baseline.cpi_core[:, us].mean()),
            "output_gap_us": float(baseline.output_gap[:, us].mean()),
            "hy_spread_us": float(baseline.hy_spread[:, us].mean()),
        },
        "policy_rate_us_bps": float(
            (ens.policy_rate[:, us].mean() - baseline.policy_rate[:, us].mean()) * 100.0
        ),
        "cpi_core_us_pp": float(ens.cpi_core[:, us].mean() - baseline.cpi_core[:, us].mean()),
        "output_gap_us_pp": float(ens.output_gap[:, us].mean() - baseline.output_gap[:, us].mean()),
        "hy_spread_us_bps": float(ens.hy_spread[:, us].mean() - baseline.hy_spread[:, us].mean()),
        "unemployment_us_pp": float(
            ens.unemployment[:, us].mean() - baseline.unemployment[:, us].mean()
        ),
        "sector_price_index_change_pct": {
            s: float(
                (ens.price_index[:, i].mean() / max(baseline.price_index[:, i].mean(), 1e-6) - 1.0)
                * 100.0
            )
            for i, s in enumerate(SECTORS)
        },
    }


def trace_transmission(
    source_variable: str,
    delta_pct: float,
    *,
    max_order: int = 3,
) -> dict[str, Any]:
    """Causal transmission of a move in one variable, ranked by elasticity.

    Two modes, because the model has two kinds of linkage and conflating them would
    produce a misleading graph:

      * A **sector** price (``sectors.Energy`` or ``markets.wti_crude_usd``) propagates
        through the Leontief network — orders 1, 2, 3 of the supply chain.
      * A **rate** or **spread** (``US.policy_rate``, ``US.yield_curve.10Y``) does not go
        through the supply chain at all; it moves valuations through the discount rate
        and the discount is duration-scaled. Those are reported as a duration-ordered
        sensitivity list, because that is the actual mechanism.
    """
    from .micro import transmission_orders
    from .params import SECTOR_BEHAVIOR

    source = source_variable.strip()
    nodes: list[dict[str, Any]] = []

    sector = None
    if source.startswith("sectors."):
        sector = source.split(".", 1)[1]
    elif source in ("markets.wti_crude_usd", "markets.oil", "WTI"):
        sector = "Energy"  # crude is the energy sector's output price
    elif source == "markets.usd_cad":
        # An FX move is a margin and translation shock, not a supply-chain one.
        for s in SECTORS:
            beh = SECTOR_BEHAVIOR[s]
            nodes.append({
                "sector": s,
                "channel": "fx_translation_and_cost",
                "elasticity": round(beh.fx_export_share, 3),
                "impact_pct": round(beh.fx_export_share * delta_pct * 0.6, 4),
            })
        nodes.sort(key=lambda n: -abs(n["impact_pct"]))
        return {
            "source_variable": source,
            "delta_pct": delta_pct,
            "channel": "fx",
            "note": (
                "An FX move passes through revenue translation (export share) and import "
                "costs; it does not propagate through the supply-chain matrix."
            ),
            "impacts": nodes,
        }

    if sector is not None and sector in SECTORS:
        orders = transmission_orders(sector, delta_pct, max_order=max_order)
        for o in orders:
            nodes.append({
                "sector": o["sector"],
                "order": o["order"],
                "channel": "supply_chain",
                "via_share": round(o["via_share"], 5),
                "impact_pct": round(o["impact_pct"], 4),
            })
        return {
            "source_variable": source,
            "delta_pct": delta_pct,
            "channel": "supply_chain",
            "note": (
                "Order 1 is the direct requirement; orders 2-3 are the second and third "
                "rounds of the supply chain. The full indirect effect is the Leontief "
                "inverse, which is larger than the sum of these finite orders."
            ),
            "impacts": nodes,
        }

    # Rate / spread channel: duration-scaled valuation sensitivity.
    for s in SECTORS:
        beh = SECTOR_BEHAVIOR[s]
        # A 100bp discount-rate move on a duration-d sector is roughly -d% on fair value.
        impact = -(beh.duration * delta_pct / 100.0) * 100.0
        nodes.append({
            "sector": s,
            "channel": "discount_rate",
            "duration": round(beh.duration, 2),
            "leverage": round(beh.leverage, 2),
            "impact_pct": round(impact, 4),
        })
    nodes.sort(key=lambda n: n["impact_pct"])
    return {
        "source_variable": source,
        "delta_pct": delta_pct,
        "channel": "discount_rate",
        "note": (
            "A rate or spread move reaches equities through the discount rate, scaled by "
            "each sector's duration. It does not travel through the supply-chain matrix."
        ),
        "impacts": nodes,
    }


def recompute_fork_id(parent_snapshot_id: str, seed: int, scenario_name: str) -> str:
    """Deterministic fork identity.

    Derived from (parent, seed, name) rather than random so that re-running the same
    scenario produces the same fork_id — which is what lets a briefing reference a
    scenario the agent can reproduce exactly.
    """
    import hashlib

    digest = hashlib.sha256(
        f"{parent_snapshot_id}|{seed}|{scenario_name}".encode("utf-8")
    ).hexdigest()
    return f"fork-{digest[:16]}"


def fork_depth_ok(depth: int) -> bool:
    return 0 <= depth < MAX_FORK_DEPTH


def transition_probability_shift(
    before: dict[str, float], after: dict[str, float]
) -> dict[str, Any]:
    """Regime-probability shift between two distributions, with the KL divergence.

    This is the number a briefing wants: "the probability of a liquidity crisis went
    from 12% to 64%" is the headline, and the divergence quantifies the overall move.
    """
    shift = {r: round(float(after.get(r, 0.0) - before.get(r, 0.0)), 4) for r in REGIMES}
    top = max(shift, key=lambda r: shift[r]) if shift else ""
    return {
        "shift": shift,
        "largest_increase": top,
        "largest_increase_pp": round(shift.get(top, 0.0) * 100.0, 2),
        "kl_divergence": round(regime_mod.kl_divergence(after, before), 4),
    }


__all__ = [
    "QUANTILES",
    "REPORT_HORIZONS",
    "ScenarioResult",
    "fork_depth_ok",
    "recompute_fork_id",
    "run_scenario",
    "shock_schedule",
    "trace_transmission",
    "transition_probability_shift",
]
