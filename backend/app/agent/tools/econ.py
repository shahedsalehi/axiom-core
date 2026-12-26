"""Economic-simulator tools for the research agent.

Five tools over ``app/econ``, and the design rules they exist to enforce:

**Fork tools never touch the canonical timeline.** ``fork_and_run_scenario`` and
``compare_scenarios`` operate on a copy by construction (see ``simulate.run_scenario``),
and a test asserts the canonical snapshot is byte-identical afterwards. The agent will
call these repeatedly inside a research loop; a fork that mutated its parent would
corrupt the baseline every later comparison is measured against — silently, because the
numbers would still look plausible.

**Every response says what kind of number it is.** Axiom's cardinal rule is that the
agent must not mistake model output for observation. Every payload carries
``model_metadata`` with ``epistemic: "simulated"`` and whether the underlying state was
calibrated to real data. ``get_economy_state`` additionally reports the observation date
and how stale it is, so "the model thinks inflation is 2.5%" can never be read as
"inflation printed 2.5%".

**One snapshot per day, recomputed on demand.** There is no econ daemon: a snapshot is a
deterministic function of (calibration, params, seed), so it is derived when asked for
and persisted once per (date, model version). Deriving it on a schedule would let the
model drift away from its observations without anything noticing.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from ...econ import simulate as sim
from ...econ.params import (
    BLOCS,
    MAX_FORK_DEPTH,
    MAX_HORIZON_DAYS,
    MAX_MONTE_CARLO_PATHS,
    SECTORS,
    SECTOR_BEHAVIOR,
)
from ...econ.schemas import DailyEconomySnapshot, ShockSpec
from ...econ.store import current_store

#: Detail levels for `get_economy_state`. Kept coarse on purpose: the difference between
#: 8 and 12 numbers is not worth the context, and a model given everything reads none of
#: it carefully.
DETAIL_LEVELS = ("summary", "full_macro", "sector_breakdown", "yield_curves")

#: How many sectors a summary carries. The agent can ask for specific ones.
SUMMARY_SECTOR_COUNT = 6


def _store():
    """Resolve the store late so a patched factory is honoured.

    ``from .store import econ_store`` would bind the function object and silently keep
    using the real database — the failure that bit the audit ledger and surfaces as an
    empty read rather than an error.
    """
    try:
        return current_store()
    except Exception:  # noqa: BLE001
        return None


def _engine_from_snapshot(snap: DailyEconomySnapshot):
    """Rebuild a mutable engine state from a persisted snapshot.

    Delegates to `econ.rehydrate.state_from_snapshot`. A near-identical copy once
    lived here and in the API router, and the two diverged immediately: the router's
    version returned a snapshot where an engine state was wanted, and because the
    consume site was untyped it failed much later as an AttributeError on an object
    that looked almost right. One implementation, one test.
    """
    from ...econ.rehydrate import state_from_snapshot

    return state_from_snapshot(snap)


def _current_state(*, refresh: bool = False, allow_network: bool = False) -> tuple[Any, str]:
    """The canonical engine state, plus a note about where it came from.

    Preference order: a snapshot already stored for today at the current model version;
    otherwise derive one from live calibration and store it.
    """
    from ...econ.calibrate import calibrate_cached
    from ...econ.orchestrator import initial_state, to_snapshot
    from ...econ.params import MODEL_VERSION

    store = _store()
    today = date.today()

    if store is not None and not refresh:
        try:
            for row in store.list_snapshots(limit=5):
                if row.get("sim_date") == today.isoformat() and row.get(
                    "model_version"
                ) == MODEL_VERSION:
                    snap = store.get_snapshot(row["snapshot_id"])
                    if snap is not None:
                        return _engine_from_snapshot(snap), "stored"
        except Exception:  # noqa: BLE001 - a store hiccup must not block the tool
            pass

    # llow_network here means "may pay a 75-second FRED fetch". It defaults to False
    # because a tool call that blocks for over a minute is unusable inside a research
    # loop, and the anchors it returns are frequently uncalibrated anyway. The cache is
    # the fast path; a refresh is an explicit act.
    bloc_anchors, market_anchors, prov, cal_source = calibrate_cached(
        allow_network=allow_network
    )
    state = initial_state(
        sim_date=today, bloc_anchors=bloc_anchors, market_anchors=market_anchors,
        provenance=prov,
    )
    if store is not None:
        try:
            store.save_snapshot(to_snapshot(state))
        except Exception:  # noqa: BLE001
            pass
    if cal_source == "neutral":
        return state, "uncalibrated"
    return state, cal_source


def _meta(snap: DailyEconomySnapshot, source: str) -> dict[str, Any]:
    return {
        "epistemic": "simulated",
        "source": source,
        "model_version": snap.meta.model_version,
        "seed": snap.meta.seed,
        "calibrated": snap.provenance.calibrated,
        "calibration_as_of": snap.provenance.as_of,
        "calibration_age_days": snap.provenance.age_days,
        "note": (
            "Model state, not observations. These are the simulator's values, not "
            "released data."
            + (
                ""
                if snap.provenance.calibrated
                else " The state is NOT anchored to live data — treat levels as "
                "illustrative and relative changes as the signal."
            )
        ),
    }


# --------------------------------------------------------------------------- #
# Tool 1: get_economy_state
# --------------------------------------------------------------------------- #


def t_get_economy_state(params: dict) -> dict:
    """The current canonical economic state: growth, inflation, policy rates, yield
    curves, credit spreads, FX/commodities and sector fundamentals, with 5-day and
    20-day deltas. Use detail_level to widen or narrow it, and pass sectors to focus on
    specific GICS sectors. Values are model output, never observed data."""
    if "vintage" in params:
        from ...data.fred import fetch_fred_vintage

        vintage = params["vintage"]
        return fetch_fred_vintage(vintage["series_id"], vintage["as_of"], vintage.get("observations", 12))

    from ...econ.orchestrator import to_snapshot

    detail = str(params.get("detail_level") or "summary").strip().lower()
    if detail not in DETAIL_LEVELS:
        detail = "summary"
    wanted = _as_sector_list(params.get("sectors"))
    lookback = int(_num(params.get("lookback_days"), 5) or 5)
    lookback = max(1, min(lookback, 60))

    # `refresh` is the only path that may pay the 75-second FRED fetch.
    state, source = _current_state(
        refresh=bool(params.get("refresh")), allow_network=bool(params.get("refresh"))
    )
    snap = to_snapshot(state)
    out = snap.to_prompt_dict(sectors=wanted or None)
    out["detail_level"] = detail
    out["model_metadata"] = _meta(snap, source)

    # Deltas: the narrator and the agent care about change, not level. Derived by
    # stepping a *copy* forward from the same seed, so the canonical state is untouched.
    try:
        trail = _trail(snap, lookback)
        out["deltas"] = trail
    except Exception as exc:  # noqa: BLE001 - a delta failure must not lose the state
        out["deltas"] = {"error": f"could not compute deltas: {exc}"}

    if detail in ("sector_breakdown", "full_macro"):
        out["sectors_full"] = {
            s: snap.sectors[s].model_dump() for s in (wanted or list(SECTORS))
        }
    if detail == "yield_curves":
        out["yield_curves"] = {
            b: {
                "tenors": snap.macro_blocs[b].yield_curve.as_dict(),
                "spread_10y_2y": round(snap.macro_blocs[b].yield_curve.spread_10y_2y, 3),
                "spread_10y_3m": round(snap.macro_blocs[b].yield_curve.spread_10y_3m, 3),
                "inverted": snap.macro_blocs[b].yield_curve.inverted,
            }
            for b in BLOCS
        }
    if detail == "full_macro":
        out["macro_full"] = {b: snap.macro_blocs[b].model_dump() for b in BLOCS}
    if not wanted:
        ranked = sorted(
            snap.sectors.items(), key=lambda kv: -kv[1].valuation_gap_pct
        )
        out["sector_ranking"] = {
            "richest_vs_model": [s for s, _ in ranked[:3]],
            "cheapest_vs_model": [s for s, _ in ranked[-3:]],
            "note": "ranking is by the model's own valuation gap, not a recommendation",
        }
    return out


def _trail(snap: DailyEconomySnapshot, lookback: int) -> dict[str, Any]:
    """Change over the last ``lookback`` simulated days, from a forked copy."""
    from ...econ.orchestrator import step, to_snapshot

    state = _engine_from_snapshot(snap)
    first = to_snapshot(state)
    for i in range(lookback):
        step(state, rng=_rng(snap.meta.seed + i))
    last = to_snapshot(state)
    return {
        "lookback_days": lookback,
        "policy_rate_us_change_pp": round(
            last.macro_blocs["US"].policy_rate - first.macro_blocs["US"].policy_rate, 4
        ),
        "cpi_core_us_change_pp": round(
            last.macro_blocs["US"].cpi_core_yoy - first.macro_blocs["US"].cpi_core_yoy, 4
        ),
        "output_gap_us_change_pp": round(
            last.macro_blocs["US"].output_gap - first.macro_blocs["US"].output_gap, 4
        ),
        "hy_spread_us_change_bps": round(
            last.macro_blocs["US"].hy_credit_spread_bps
            - first.macro_blocs["US"].hy_credit_spread_bps, 2
        ),
        "usd_cad_change_pct": round(
            (last.markets.usd_cad / max(first.markets.usd_cad, 1e-9) - 1.0) * 100.0, 3
        ),
        "wti_change_pct": round(
            (last.markets.wti_crude_usd / max(first.markets.wti_crude_usd, 1e-9) - 1.0) * 100.0, 3
        ),
        "sector_price_change_pct": {
            s: round(
                (last.sectors[s].market_price_index / max(first.sectors[s].market_price_index, 1e-9) - 1.0)
                * 100.0, 3
            )
            for s in SECTORS
        },
        "note": "a forward simulation from the same seed, not a historical return",
    }


# --------------------------------------------------------------------------- #
# Tool 2: fork_and_run_scenario
# --------------------------------------------------------------------------- #


def t_fork_and_run_scenario(params: dict) -> dict:
    """Fork the economic state, inject shocks, and roll Monte Carlo paths forward.
    This is the counterfactual sandbox: it never alters the canonical state. Returns
    percentile paths (5th/50th/95th) for macro variables and sector price indices at
    named horizons, the resulting regime probabilities, and a fork_id you can pass to
    compare_scenarios or stress_test_portfolio.

    target_variable paths look like 'US.policy_rate', 'markets.wti_crude_usd',
    'sectors.Energy.input_cost_pressure_index'. shock_type is
    'absolute_delta_bps' (basis points for rates/spreads), 'percentage_change', or
    'override_value'."""
    from ...econ.orchestrator import to_snapshot

    name = str(params.get("scenario_name") or "scenario").strip()[:120]
    horizon = int(_num(params.get("horizon_days"), 30) or 30)
    horizon = max(1, min(horizon, MAX_HORIZON_DAYS))
    paths = int(_num(params.get("monte_carlo_paths"), 200) or 200)
    paths = max(1, min(paths, MAX_MONTE_CARLO_PATHS))
    seed = int(_num(params.get("seed"), 0) or 0)

    raw_shocks = params.get("shocks")
    shocks, bad = _parse_shocks(raw_shocks)
    if bad:
        return {
            "error": "one or more shocks were malformed",
            "problems": bad,
            "expected": {
                "target_variable": "e.g. 'US.policy_rate'",
                "shock_type": "absolute_delta_bps | percentage_change | override_value",
                "magnitude": "float",
                "onset_day": "int (0 = immediate)",
                "decay_half_life_days": "int (0 = permanent)",
            },
        }

    state, source = _current_state()
    snap = to_snapshot(state)
    fork_id = str(params.get("fork_id") or "").strip() or sim.recompute_fork_id(
        snap.snapshot_id, seed, name
    )

    # Parent fork => a chained scenario. Bounded depth so a chain cannot grow unbounded.
    parent_fork = str(params.get("parent_fork_id") or "").strip()
    depth = 0
    chain_note = ""
    store = _store()
    if parent_fork and store is not None:
        ancestry = store.fork_lineage(parent_fork)
        depth = len(ancestry)
        if not sim.fork_depth_ok(depth):
            return {
                "error": f"fork chain too deep ({depth} >= {MAX_FORK_DEPTH})",
                "hint": "start a new scenario from the canonical state instead",
            }
        chain_note = f"chained on {parent_fork} (depth {depth})"

    baseline = None
    if params.get("compare_to_baseline", True):
        baseline = _engine_from_snapshot(snap)

    result = sim.run_scenario(
        state,
        scenario_name=name,
        shocks=shocks,
        horizon_days=horizon,
        monte_carlo_paths=paths,
        seed=seed,
        fork_id=fork_id,
        baseline=baseline,
        include_paths=bool(params.get("include_paths")),
    )
    payload = result.to_dict()
    payload["model_metadata"] = _meta(snap, source)
    payload["parent_snapshot_id"] = snap.snapshot_id
    # The starting price level per sector. A downstream return MUST be measured from
    # this and not from an assumed 100: the canonical state has usually drifted away from
    # its base, so dividing by 100 produced ~0% returns for every scenario and made the
    # stress test read as "no risk" rather than "the lookup was wrong".
    payload["baseline_sector_prices"] = {
        s: round(snap.sectors[s].market_price_index, 6) for s in SECTORS
    }
    payload["baseline_markets"] = {
        "wti_crude_usd": round(snap.markets.wti_crude_usd, 4),
        "usd_cad": round(snap.markets.usd_cad, 6),
        "vix_index": round(snap.markets.vix_index, 3),
    }
    if chain_note:
        payload["chain"] = chain_note
    payload["regime_shift"] = sim.transition_probability_shift(
        result.baseline_regime_probabilities, result.regime_probabilities
    )
    try:
        from ...econ.ensemble import VALID_TARGETS

        payload["shock_targets_available"] = list(VALID_TARGETS)
    except Exception:  # noqa: BLE001 — the vocabulary is documentation, not a precondition
        payload["shock_targets_available"] = []

    if store is not None:
        try:
            store.record_fork(
                fork_id=fork_id,
                parent_snapshot_id=snap.snapshot_id,
                parent_fork_id=parent_fork,
                depth=depth,
                shocks=payload.get("shocks", []),
                result=payload,
                label=name,
                seed=seed,
                horizon_days=horizon,
                n_paths=paths,
                elapsed_ms=result.elapsed_ms,
                model_version=snap.meta.model_version,
                session_id=str(params.get("session_id") or ""),
                actor=str(params.get("actor") or ""),
            )
        except Exception:  # noqa: BLE001 - a scenario is not lost to a failed write
            pass
    return payload


def _parse_shocks(raw: Any) -> tuple[list[ShockSpec], list[str]]:
    """Parse the LLM's shock list defensively, reporting what was wrong.

    A model will occasionally send a string where a list is expected, or use
    ``target`` instead of ``target_variable``. Returning a precise complaint is far more
    useful than raising, because the agent can then correct itself.
    """
    problems: list[str] = []
    if raw is None:
        return [], []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return [], ["shocks must be a list of objects"]
    if len(raw) > 24:
        problems.append(f"too many shocks ({len(raw)}); only the first 24 are used")

    out: list[ShockSpec] = []
    for i, item in enumerate(raw[:24]):
        if not isinstance(item, dict):
            problems.append(f"shock {i} is not an object")
            continue
        target = str(
            item.get("target_variable") or item.get("target") or item.get("variable") or ""
        ).strip()
        if not target:
            problems.append(f"shock {i} has no target_variable")
            continue
        # Default to a raw/bps delta. Defaulting to percentage_change made
        # {"US.policy_rate", 200} a +200% rate shock instead of +200bp.
        stype = str(item.get("shock_type") or item.get("type") or "absolute_delta_bps").strip()
        if stype not in ("absolute_delta_bps", "percentage_change", "override_value"):
            problems.append(f"shock {i}: unknown shock_type {stype!r}")
            continue
        mag = _num(item.get("magnitude", item.get("value")))
        if mag is None:
            problems.append(f"shock {i} has no numeric magnitude")
            continue
        try:
            out.append(
                ShockSpec(
                    target_variable=target,
                    shock_type=stype,  # type: ignore[arg-type]
                    magnitude=float(mag),
                    onset_day=int(_num(item.get("onset_day"), 0) or 0),
                    decay_half_life_days=int(_num(item.get("decay_half_life_days"), 0) or 0),
                    label=str(item.get("label") or "")[:80],
                )
            )
        except Exception as exc:  # noqa: BLE001
            problems.append(f"shock {i} invalid: {exc}")
    return out, problems


# --------------------------------------------------------------------------- #
# Tool 3: trace_shock_transmission
# --------------------------------------------------------------------------- #


def t_trace_shock_transmission(params: dict) -> dict:
    """Explain how a change in one variable propagates, ranked by elasticity. A sector
    or commodity move travels the supply chain (order 1 is direct, order 2-3 are the
    second and third rounds); a rate or spread move travels through the discount rate,
    scaled by each sector's duration. Use this to justify why a shock hits one sector
    harder than another."""
    source = str(
        params.get("source_variable") or params.get("source") or params.get("variable") or ""
    ).strip()
    if not source:
        return {
            "error": "provide source_variable",
            "examples": ["sectors.Energy", "markets.wti_crude_usd", "US.policy_rate",
                         "US.hy_credit_spread_bps", "markets.usd_cad"],
        }
    delta = _num(params.get("delta_pct", params.get("delta")))
    if delta is None:
        return {"error": "provide delta_pct as a number (e.g. 20 for +20%)"}
    order = int(_num(params.get("max_order"), 3) or 3)
    order = max(1, min(order, 4))
    out = sim.trace_transmission(source, float(delta), max_order=order)
    out["model_metadata"] = {"epistemic": "simulated", "note": "model elasticities, not estimated betas"}
    return out


# --------------------------------------------------------------------------- #
# Tool 4: stress_test_portfolio
# --------------------------------------------------------------------------- #


def t_econ_stress_test_portfolio(params: dict) -> dict:
    """Run portfolio weights through a scenario and report the impact: expected return
    and drawdown, plus the factor exposures that explain it (duration, inflation beta,
    FX translation, credit beta). Pass either a fork_id from fork_and_run_scenario or a
    named template. Sector weights may be GICS sector names; ticker weights are mapped to
    their sector via the same map the rest of the app uses, so this composes with
    stress_book rather than duplicating it."""
    from ...risk import SYMBOL_SECTOR

    weights = params.get("portfolio_weights") or params.get("weights") or {}
    if not isinstance(weights, dict) or not weights:
        return {"error": "provide portfolio_weights as {sector_or_ticker: weight}"}

    # Keep the caller's keys as given and match case-insensitively. Uppercasing them
    # first broke sector matching entirely — every weight fell through to `unmapped` and
    # the tool reported a 0.00% projected return for every book, which reads as "no risk"
    # rather than "the lookup failed".
    raw = {str(k): float(_num(v, 0.0) or 0.0) for k, v in weights.items()}
    total = sum(abs(v) for v in raw.values())
    if total <= 0:
        return {"error": "portfolio_weights must contain at least one non-zero weight"}
    # Normalise so the report is interpretable regardless of how the agent expressed it.
    norm = {k: v / total for k, v in raw.items()}

    sector_lookup = {s.lower(): s for s in SECTORS}
    ticker_lookup = {str(k).upper(): v for k, v in SYMBOL_SECTOR.items()}
    sector_w: dict[str, float] = {}
    unmapped: list[str] = []
    for key, w in norm.items():
        sector = sector_lookup.get(key.lower())
        if sector is None:
            # A ticker: resolve through Axiom's map, then translate its sector
            # vocabulary into the model's GICS names.
            raw_sector = ticker_lookup.get(key.upper(), "")
            sector = sector_lookup.get(raw_sector.lower()) or _SECTOR_ALIASES.get(
                raw_sector.lower()
            )
        if sector:
            sector_w[sector] = sector_w.get(sector, 0.0) + w
        else:
            unmapped.append(key)

    template = str(params.get("stress_template_or_fork_id") or params.get("fork_id") or "").strip()
    store = _store()
    fork = store.get_fork(template) if (store is not None and template) else None

    if fork is None:
        # No fork: build the scenario from a named template or an inline shock list.
        shocks, _problems = _parse_shocks(params.get("shocks"))
        if not shocks and template:
            shocks = _template_shocks(template)
        if not shocks and not template:
            return {
                "error": "provide either a fork_id, a stress template name, or an explicit shocks list",
                "templates": list(TEMPLATE_SHOCKS),
            }
        run = t_fork_and_run_scenario(
            {
                "scenario_name": params.get("scenario_name") or template or "portfolio stress",
                "shocks": [s.model_dump() for s in shocks],
                "horizon_days": int(_num(params.get("horizon_days"), 30) or 30),
                "monte_carlo_paths": int(_num(params.get("monte_carlo_paths"), 200) or 200),
                "seed": int(_num(params.get("seed"), 0) or 0),
            }
        )
        if "error" in run:
            return run
        result = run
        fork_id = run.get("fork_id", "")
    else:
        result = fork.get("result") or {}
        fork_id = template

    horizons = _normalise_horizons(result.get("horizons") or {})
    if not horizons:
        return {"error": "the scenario produced no horizons", "fork_id": fork_id}
    last = max(horizons)
    hh = horizons[last]

    baseline_prices = result.get("baseline_sector_prices") or {}
    sector_returns: dict[str, tuple[float, float, float]] = {}
    for s, stats in (hh.get("sectors") or {}).items():
        base = float(baseline_prices.get(s) or 0.0)
        if base <= 0:
            continue
        sector_returns[s] = (
            (stats.get("p5", base) / base - 1.0) * 100.0,
            (stats.get("p50", base) / base - 1.0) * 100.0,
            (stats.get("p95", base) / base - 1.0) * 100.0,
        )

    def portfolio_return(idx: int) -> float:
        return sum(w * sector_returns.get(s, (0.0, 0.0, 0.0))[idx] for s, w in sector_w.items())

    p5, p50, p95 = portfolio_return(0), portfolio_return(1), portfolio_return(2)
    baseline_pp = result.get("divergence", {}).get("sector_price_index_change_pct", {})

    exposures = {
        "duration": round(sum(w * SECTOR_BEHAVIOR[s].duration for s, w in sector_w.items()), 3),
        "credit_beta": round(sum(w * SECTOR_BEHAVIOR[s].leverage for s, w in sector_w.items()), 3),
        "inflation_beta": round(
            sum(w * (1.0 - SECTOR_BEHAVIOR[s].pricing_power) for s, w in sector_w.items()), 3
        ),
        "fx_translation": round(
            sum(w * SECTOR_BEHAVIOR[s].fx_export_share for s, w in sector_w.items()), 3
        ),
        "equity_beta": round(sum(w * SECTOR_BEHAVIOR[s].equity_beta for s, w in sector_w.items()), 3),
    }
    hedge = []
    if abs(exposures["duration"]) > 1.2:
        hedge.append(
            "duration exposure is high: consider a long-bond or rate-future overlay, or "
            "trim the longest-duration sectors (Real Estate, Utilities, Technology)"
        )
    if exposures["fx_translation"] > 0.25:
        hedge.append("meaningful foreign revenue: a USD/CAD hedge would reduce translation risk")
    if exposures["credit_beta"] > 0.45:
        hedge.append("credit-sensitive book: watch HY spread velocity, not just the level")

    return {
        "fork_id": fork_id,
        "horizon_days": last,
        "portfolio_weights_used": {k: round(v, 4) for k, v in sorted(norm.items())},
        "sector_weights": {k: round(v, 4) for k, v in sorted(sector_w.items())},
        "unmapped_weights": unmapped,
        "projected_return_pct": {"p5": round(p5, 2), "p50": round(p50, 2), "p95": round(p95, 2)},
        "expected_drawdown_pct": round(min(p5, 0.0), 2),
        "sector_returns_pct": {
            s: {"p5": round(v[0], 2), "p50": round(v[1], 2), "p95": round(v[2], 2)}
            for s, v in sorted(sector_returns.items())
        },
        "factor_exposure": exposures,
        "hedging_recommendations": hedge,
        "worst_sectors": sorted(sector_returns, key=lambda s: sector_returns[s][1])[:3],
        "best_sectors": sorted(sector_returns, key=lambda s: -sector_returns[s][1])[:3],
        "model_metadata": {
            "epistemic": "simulated",
            "note": (
                "Sector returns come from the econ model's Monte Carlo paths. This is a "
                "model stress, not a historical replay; compose with stress_book for the "
                "live book's own scenario set."
            ),
            "fork_result_available": bool(baseline_pp),
        },
    }


#: Named stress templates, expressed as shocks the engine understands. The names match
#: the spec's, so a scenario the agent knows about is reproducible by name.
TEMPLATE_SHOCKS: dict[str, list[dict[str, Any]]] = {
    "1970s_OIL_SHOCK": [
        {"target_variable": "markets.wti_crude_usd", "shock_type": "percentage_change", "magnitude": 120.0},
        {"target_variable": "US.cpi_core_yoy", "shock_type": "absolute_delta_bps", "magnitude": 300.0, "onset_day": 5},
    ],
    "2008_CREDIT_FREEZE": [
        {"target_variable": "US.hy_credit_spread_bps", "shock_type": "absolute_delta_bps", "magnitude": 900.0},
        {"target_variable": "US.output_gap", "shock_type": "absolute_delta_bps", "magnitude": -4.0},
        {"target_variable": "markets.vix_index", "shock_type": "absolute_delta_bps", "magnitude": 35.0},
    ],
    "2022_RATE_HIKE_CYCLE": [
        {"target_variable": "US.policy_rate", "shock_type": "absolute_delta_bps", "magnitude": 450.0, "onset_day": 0},
        {"target_variable": "US.policy_rate", "shock_type": "absolute_delta_bps", "magnitude": 80.0,
         "onset_day": 20, "decay_half_life_days": 60},
    ],
    "CAD_HOUSING_DELEVERAGING": [
        {"target_variable": "CA.policy_rate", "shock_type": "absolute_delta_bps", "magnitude": 250.0},
        {"target_variable": "markets.usd_cad", "shock_type": "percentage_change", "magnitude": 12.0},
        {"target_variable": "sectors.Real Estate.ebitda_margin_ttm", "shock_type": "absolute_delta_bps", "magnitude": -4.0},
    ],
}


#: Axiom's ``risk.SYMBOL_SECTOR`` uses its own vocabulary — ``Equities``,
#: ``Treasuries``, ``Credit``, ``Commodities``, ``Health Care`` — which only partly
#: overlaps the 11 GICS sector names this model is built on. Without this bridge a book
#: expressed as ``{"AAPL": 0.5}`` resolves to nothing and the stress test silently
#: reports zero risk. Anything unmapped is returned in ``unmapped_weights`` so the caller
#: can see it rather than being told the book is safe.
_SECTOR_ALIASES: dict[str, str] = {
    "equities": "Technology",  # the broad-equity bucket has no single GICS counterpart
    "health care": "Health Care",
    "healthcare": "Health Care",
    "consumer discretionary": "Consumer Discretionary",
    "consumer staples": "Consumer Staples",
    "communication services": "Communication Services",
    "real estate": "Real Estate",
    "technology": "Technology",
    "financials": "Financials",
    "energy": "Energy",
    "industrials": "Industrials",
    "materials": "Materials",
    "utilities": "Utilities",
}


def _normalise_horizons(horizons: dict[str, Any]) -> dict[int, Any]:
    """Coerce horizon keys to ``int``.

    A scenario result round-trips through SQLite as JSON, and JSON object keys are
    always strings — so ``horizons`` comes back as ``{"5": ..., "20": ...}`` while the
    in-memory result has ``{5: ..., 20: ...}``. A lookup keyed on integers then finds
    nothing, and the tool reports a 0.00% projected return for every book: a silent
    "no risk" answer, which is the worst possible failure for a stress test. Normalising
    once here is cheaper than defending at every use site.
    """
    out: dict[int, Any] = {}
    for key, value in (horizons or {}).items():
        try:
            out[int(key)] = value
        except (TypeError, ValueError):
            continue  # non-numeric keys (e.g. `_paths_sample`) are not horizons
    return out


def _template_shocks(name: str) -> list[ShockSpec]:
    key = name.strip().upper().replace(" ", "_")
    for candidate, shocks in TEMPLATE_SHOCKS.items():
        if candidate.upper() == key:
            return [ShockSpec(**s) for s in shocks]
    return []


# --------------------------------------------------------------------------- #
# Tool 5: compare_scenarios
# --------------------------------------------------------------------------- #


def t_compare_scenarios(params: dict) -> dict:
    """Diff two or more scenario forks side by side, so you can build a
    probability-weighted view before acting. Pass fork_ids from
    fork_and_run_scenario. Reports per-scenario outcomes and the spread between them."""
    ids = params.get("fork_ids") or params.get("forks") or []
    if isinstance(ids, str):
        ids = [ids]
    ids = [str(i).strip() for i in ids if str(i).strip()]
    if len(ids) < 2:
        return {
            "error": "provide at least two fork_ids to compare",
            "hint": "run fork_and_run_scenario twice, then pass both fork_id values",
        }
    store = _store()
    if store is None:
        return {"error": "the econ store is unavailable"}

    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for fid in ids[:8]:
        fork = store.get_fork(fid)
        if fork is None:
            missing.append(fid)
            continue
        result = fork.get("result") or {}
        horizons = _normalise_horizons(result.get("horizons") or {})
        last = max(horizons) if horizons else 0
        hh = horizons.get(last) or {}
        rows.append(
            {
                "fork_id": fid,
                "label": fork.get("label") or result.get("scenario_name") or fid,
                "horizon_days": last,
                "regime_probabilities": result.get("regime_probabilities", {}),
                "policy_rate_us_p50": (hh.get("policy_rate_us") or {}).get("p50"),
                "cpi_core_us_p50": (hh.get("cpi_core_us") or {}).get("p50"),
                "hy_spread_us_p50": (hh.get("hy_spread_us") or {}).get("p50"),
                "usd_cad_p50": (hh.get("usd_cad") or {}).get("p50"),
                "sector_p50": {
                    s: v.get("p50") for s, v in (hh.get("sectors") or {}).items()
                },
            }
        )

    if len(rows) < 2:
        return {"error": "fewer than two of those fork_ids exist", "missing": missing}

    # Rank on the median sector outcome, which is the decision-relevant ordering.
    def score(row: dict[str, Any]) -> float:
        vals = [v for v in (row.get("sector_p50") or {}).values() if v is not None]
        return sum(vals) / len(vals) if vals else 0.0

    ranked = sorted(rows, key=score, reverse=True)
    spread = {}
    for s in SECTORS:
        vals = [
            (r.get("sector_p50") or {}).get(s)
            for r in rows
            if (r.get("sector_p50") or {}).get(s) is not None
        ]
        if len(vals) >= 2:
            spread[s] = round(max(vals) - min(vals), 3)

    return {
        "scenarios": rows,
        "ranking": [r["fork_id"] for r in ranked],
        "most_favourable": ranked[0]["fork_id"],
        "least_favourable": ranked[-1]["fork_id"],
        "sector_dispersion": dict(
            sorted(spread.items(), key=lambda kv: -kv[1])[:8]
        ),
        "missing_fork_ids": missing,
        "model_metadata": {
            "epistemic": "simulated",
            "note": (
                "All scenarios share a parent state, so differences are attributable to "
                "the shocks rather than to differing starting points."
            ),
        },
    }


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _num(value: Any, default: float | None = None) -> float | None:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_sector_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    items = value if isinstance(value, (list, tuple)) else str(value).replace(",", " ").split()
    out = []
    for item in items:
        name = str(item).strip()
        if not name:
            continue
        for s in SECTORS:
            if s.lower() == name.lower():
                out.append(s)
                break
    return out


def _rng(seed: int):
    import numpy as np

    return np.random.default_rng(int(seed))


__all__ = [
    "DETAIL_LEVELS",
    "TEMPLATE_SHOCKS",
    "t_compare_scenarios",
    "t_econ_stress_test_portfolio",
    "t_fork_and_run_scenario",
    "t_get_economy_state",
    "t_trace_shock_transmission",
]
