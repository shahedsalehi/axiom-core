"""The economic simulator API.

Route inventory (under the module prefix ``/api``):

```
GET    /econ/state                 the canonical state + anomalies + calibration status
POST   /econ/state/refresh         re-derive from cached calibration (or live, opt-in)
GET    /econ/snapshots             stored states (metadata only)
GET    /econ/snapshots/{sid}       one stored state
GET    /econ/anomalies             just the detector's output
GET    /econ/targets               every shock target the engine understands
POST   /econ/scenario              fork, shock and roll Monte Carlo paths
GET    /econ/forks                 fork history (metadata only)
GET    /econ/forks/{fid}           one fork's full result
GET    /econ/forks/{fid}/lineage   a fork's ancestry
GET    /econ/transmission          how a change propagates, ranked
GET    /econ/library              named historical and hypothetical scenarios
GET    /econ/library/{id}         one scenario definition
GET    /econ/network              the sector input-output network
GET    /econ/validation           directional validation + parameter card
POST   /econ/sensitivity          tornado over shock magnitudes
POST   /econ/outlook              probability-weighted final outcome
GET    /econ/estimation           OLS Taylor/Phillips fit from cached FRED
GET    /econ/scenarios             the saved scenario library
POST   /econ/scenarios             save or update a scenario definition
DELETE /econ/scenarios/{id}        delete one
GET    /econ/briefing              the daily briefing (deterministic by default)
GET    /econ/counts                row counts, for diagnostics
```

Two deliberate constraints, both learned the expensive way:

**No route may trigger a network fetch by default.** An uncached FRED fetch is 75
seconds. A GET that can block for 75s is a broken endpoint, and it would blow the
frontend's request timeout. ``refresh=true`` is the explicit opt-in, and the response
always reports which calibration source it used so a reader can tell whether they are
looking at real anchors or neutral defaults.

**Listing routes never read a result blob.** ``/econ/snapshots`` and ``/econ/forks``
project explicit columns; the full documents are only served by their detail routes.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...econ import brief as econ_brief
from ...econ import report as econ_report
from ...econ import simulate as econ_sim
from ...econ.calibrate import calibrate_cached
from ...econ.orchestrator import initial_state, to_snapshot
from ...econ.rehydrate import state_from_snapshot
from ...econ.params import (
    MAX_HORIZON_DAYS,
    MAX_MONTE_CARLO_PATHS,
    MODEL_VERSION,
    SECTORS,
)
from ...econ.schemas import ShockSpec, json_safe
from ...econ.store import current_store

log = logging.getLogger("axiom.econ.api")

#: The `/api` prefix is declared HERE, not applied by the module registry — `register()`
#: only files the router for later inclusion. Omitting it put every econ route outside
#: `/api/*`, and `AuthMiddleware` guards exactly that prefix, so the whole simulator API
#: (states, forks, briefings) was reachable **without a session**. Every other module in
#: this package declares it too; this is the convention, not a local choice.
router = APIRouter(prefix="/api", tags=["econ"])


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #


class ShockBody(BaseModel):
    target_variable: str
    shock_type: str = "percentage_change"
    magnitude: float
    onset_day: int = 0
    decay_half_life_days: int = 0
    label: str = ""


class ScenarioBody(BaseModel):
    scenario_name: str = "scenario"
    horizon_days: int = Field(default=30, ge=1, le=MAX_HORIZON_DAYS)
    monte_carlo_paths: int = Field(default=200, ge=1, le=MAX_MONTE_CARLO_PATHS)
    seed: int = 0
    shocks: list[ShockBody] = Field(default_factory=list)
    include_paths: bool = False
    persist: bool = True


class ScenarioDefBody(BaseModel):
    name: str
    shocks: list[ShockBody] = Field(default_factory=list)
    description: str = ""
    horizon_days: int = Field(default=30, ge=1, le=MAX_HORIZON_DAYS)
    n_paths: int = Field(default=200, ge=1, le=MAX_MONTE_CARLO_PATHS)
    seed: int = 0
    kind: str = "custom"
    is_template: bool = False
    id: str = ""


class SensitivityBody(BaseModel):
    shocks: list[ShockBody] = Field(default_factory=list, max_length=24)
    horizon_days: int = Field(default=20, ge=1, le=MAX_HORIZON_DAYS)
    monte_carlo_paths: int = Field(default=30, ge=1, le=200)
    seed: int = 17
    metric: str = "output_gap_us"
    mode: str = "shocks"


class OutlookBody(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=24)
    horizon_days: int = Field(default=20, ge=1, le=MAX_HORIZON_DAYS)
    monte_carlo_paths: int = Field(default=10, ge=1, le=100)
    seed: int = 17


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #


def _provider_usable(cfg: Any) -> bool:
    """Whether a client can actually be built for this configuration.

    Two conditions, and getting either wrong is a bug this file has already had:

    * ``api_key()`` must return something — unless the provider needs no key at all
      (ollama, lmstudio, llamacpp, unsloth, and ``custom`` when its preset marks the key
      optional, which is how a user points Axiom at a local server).
    * **``api_key_set`` is not an attribute.** It is not defined on ``AgentConfig`` at all;
      it is a key in the settings payload derived from ``bool(self.api_key())``. So
      ``getattr(cfg, "api_key_set", False)`` returned a *bound method*, which is always
      truthy: the guard never fired, a keyless install went straight into ``make_client``,
      and the user got a raw provider error instead of the intended message.
    """
    try:
        if cfg.api_key():
            return True
        preset = cfg.preset() or {}
        return not (preset.get("env_key") or "")
    except Exception:  # noqa: BLE001 - an unreadable config means no provider
        return False


def _build_state(*, refresh: bool = False):
    """The canonical state, plus its calibration source.

    Prefers **today's stored snapshot** for the current model version, so repeated calls
    are stable and cheap. This is not only an optimisation: the snapshot id is part of a
    fork id, so a fresh id per request made the *same* scenario produce a different
    ``fork_id`` every time it was run — which breaks the reproducibility the audit trail
    depends on. Building fresh costs ~60 ms per request as well.

    ``refresh`` permits the 75-second FRED fetch; nothing else does.
    """
    from datetime import date as _date

    from ...econ.params import MODEL_VERSION

    store = current_store()
    if not refresh:
        try:
            today = _date.today().isoformat()
            for row in store.list_snapshots(limit=5):
                if row.get("sim_date") == today and row.get("model_version") == MODEL_VERSION:
                    snap = store.get_snapshot(row["snapshot_id"])
                    if snap is not None:
                        return snap, state_from_snapshot(snap), "stored"
        except Exception as exc:  # noqa: BLE001 - a store hiccup must not break the page
            log.warning("econ: stored-snapshot lookup failed: %s", exc)

    bloc, market, prov, source = calibrate_cached(allow_network=refresh)
    state = initial_state(
        sim_date=_date.today(),
        bloc_anchors=bloc,
        market_anchors=market,
        provenance=prov,
    )
    snap = to_snapshot(state)
    try:
        store.save_snapshot(snap)
    except Exception as exc:  # noqa: BLE001 - a failed write must not lose the response
        log.warning("econ: could not persist the snapshot: %s", exc)
    return snap, state, source


def _metadata(snap, source: str) -> dict[str, Any]:
    return {
        "epistemic": "simulated",
        "source": source,
        "model_version": snap.meta.model_version,
        "seed": snap.meta.seed,
        "calibrated": bool(snap.provenance.calibrated),
        "calibration_as_of": snap.provenance.as_of,
        "calibration_age_days": snap.provenance.age_days,
        "missing_anchors": list(snap.provenance.missing),
        "notes": list(snap.provenance.notes),
        "note": (
            "Model output, not observations. The simulator's values are not released "
            "data, and levels are only as good as the calibration above."
        ),
    }


def _state_payload(snap, source: str, *, detail_level: str = "summary") -> dict[str, Any]:
    """The state as the frontend needs it: the **full** models, not the prompt digest.

    This deliberately does not use ``to_prompt_dict()``. That helper exists to keep an
    LLM prompt small, so it emits abbreviated keys — ``hy_oas_bps`` instead of
    ``hy_credit_spread_bps``, and a flat ``curve`` dict instead of a nested
    ``yield_curve`` — and it drops most bloc fields entirely. The page was written
    against the model's real names, so reading the digest produced blanks with no error
    anywhere: the HY-spread tile showed an em dash and both yield-curve panels rendered
    empty.

    A UI has no reason to accept a lossy summary, so this returns every field of every
    bloc, every sector and the full market block. ``json_safe`` keeps it serialisable.
    """
    findings = econ_brief.detect_anomalies(snap)
    out: dict[str, Any] = {
        "sim_date": snap.sim_date.isoformat(),
        "snapshot_id": snap.snapshot_id,
        "regime": snap.current_regime,
        "regime_confidence": float(snap.regime_confidence),
        "regime_probabilities": dict(snap.regime_probabilities),
        "macro": {b: st.model_dump() for b, st in snap.macro_blocs.items()},
        "markets": snap.markets.model_dump(),
        "sectors": {s: sec.model_dump() for s, sec in snap.sectors.items()},
        "households": {
            c: h.model_dump() for c, h in (getattr(snap, "households", {}) or {}).items()
        },
        "blocks": getattr(snap, "blocks", {}) or {},
        "detail_level": detail_level,
        "anomalies": [f.to_dict() for f in findings],
        "model_metadata": _metadata(snap, source),
    }
    return json_safe(out)


def _prompt_payload(snap, source: str, *, detail_level: str = "summary") -> dict[str, Any]:
    """The compact digest, for callers that want a small payload.

    Retained deliberately: it is the same shape the LLM tools return, so anything that
    wants to compare "what the agent sees" with "what the page shows" can. The page uses
    :func:`_state_payload`.
    """
    out = snap.to_prompt_dict()
    out["detail_level"] = detail_level
    out["anomalies"] = [f.to_dict() for f in econ_brief.detect_anomalies(snap)]
    out["model_metadata"] = _metadata(snap, source)
    return json_safe(out)


@router.get("/econ/state")
def api_econ_state(detail_level: str = "summary", refresh: bool = False):
    """The canonical economic state with the anomaly detector's findings.

    ``refresh=true`` permits a live FRED fetch and **can take over a minute**; leave it
    false unless the calibration is known to be stale.
    """
    try:
        snap, _state, source = _build_state(refresh=bool(refresh))
    except Exception as exc:  # noqa: BLE001 - the page must still render
        log.warning("econ state build failed: %s", exc)
        raise HTTPException(status_code=503, detail=f"economy state unavailable: {exc}") from exc
    return _state_payload(snap, source, detail_level=detail_level)


@router.post("/econ/state/refresh")
def api_econ_refresh(payload: dict | None = None):
    """Re-derive the state, optionally permitting a live calibration fetch."""
    live = bool((payload or {}).get("allow_network"))
    snap, state, source = _build_state(refresh=live)
    store = current_store()
    stored_id = ""
    try:
        stored_id = store.save_snapshot(snap)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not persist the refreshed snapshot: %s", exc)
    return {
        "snapshot_id": stored_id or snap.snapshot_id,
        "sim_date": snap.sim_date.isoformat(),
        "calibration_source": source,
        "model_version": MODEL_VERSION,
        "state": _state_payload(snap, source),
    }


@router.get("/econ/anomalies")
def api_econ_anomalies(limit: int = 12):
    """Just the detector's findings, ranked. Deterministic — no model involved."""
    snap, _state, source = _build_state()
    findings = econ_brief.detect_anomalies(snap, max_findings=max(1, min(limit, 40)))
    return json_safe(
        {
            "sim_date": snap.sim_date.isoformat(),
            "regime": snap.current_regime,
            "regime_confidence": round(float(snap.regime_confidence), 4),
            "calibration_source": source,
            "count": len(findings),
            "findings": [f.to_dict() for f in findings],
            "epistemic": "simulated",
        }
    )


@router.get("/econ/targets")
def api_econ_targets():
    """Every shock target the engine understands, grouped for a UI picker.

    Exposed so the page can build a shock editor from the engine's own list rather than
    hardcoding one that drifts the moment a field is added.
    """
    from ...econ.ensemble import VALID_TARGETS, resolve_target

    groups: dict[str, list[dict[str, str]]] = {"bloc": [], "market": [], "sector": []}
    for target in VALID_TARGETS:
        resolved = resolve_target(target)
        if resolved is None:
            continue
        scope, key, field_name = resolved
        label = f"{key} · {field_name}" if scope != "market" else field_name
        groups.setdefault(scope, []).append({"target": target, "label": label, "scope": scope})
    return {
        "blocs": ["US", "CA", "GLOBAL"],
        "sectors": list(SECTORS),
        "targets": groups,
        "counts": {k: len(v) for k, v in groups.items()},
        "shock_types": ["absolute_delta_bps", "percentage_change", "override_value"],
        "limits": {
            "max_horizon_days": MAX_HORIZON_DAYS,
            "max_monte_carlo_paths": MAX_MONTE_CARLO_PATHS,
        },
    }


# --------------------------------------------------------------------------- #
# Snapshots
# --------------------------------------------------------------------------- #


@router.get("/econ/snapshots")
def api_econ_snapshots(limit: int = 50, regime: str = ""):
    """Stored states. Metadata only — the payloads come from the detail route."""
    store = current_store()
    return {"snapshots": json_safe(store.list_snapshots(limit=limit, regime=regime))}


@router.get("/econ/snapshots/{snapshot_id}")
def api_econ_snapshot(snapshot_id: str):
    """One stored state, validated on read."""
    store = current_store()
    snap = store.get_snapshot(snapshot_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="Snapshot not found.")
    return _state_payload(snap, "stored")


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #


@router.post("/econ/scenario")
def api_econ_scenario(body: ScenarioBody):
    """Fork the state, apply shocks, roll Monte Carlo paths, and return percentiles.

    Never mutates the canonical state: the fork is a copy by construction. Results are
    persisted with the fork id so a scenario can be reproduced and cited later.
    """
    snap, state, source = _build_state()
    shocks = [
        ShockSpec(
            target_variable=s.target_variable,
            shock_type=s.shock_type,  # type: ignore[arg-type]
            magnitude=s.magnitude,
            onset_day=s.onset_day,
            decay_half_life_days=s.decay_half_life_days,
            label=s.label,
        )
        for s in body.shocks
    ]
    fork_id = econ_sim.recompute_fork_id(snap.snapshot_id, body.seed, body.scenario_name)
    # `run_scenario`'s `baseline` parameter is an *EngineState*, not a snapshot — it reads
    # `baseline.blocs[...].policy_rate`. Building one from the snapshot and passing it
    # directly is what a caller should do, and the parameter is now annotated so the
    # mistake fails at the boundary rather than deep inside `_divergence` as an
    # AttributeError on an object that only looks right.
    baseline = state_from_snapshot(snap)
    result = econ_sim.run_scenario(
        state,
        scenario_name=body.scenario_name,
        shocks=shocks,
        horizon_days=body.horizon_days,
        monte_carlo_paths=body.monte_carlo_paths,
        seed=body.seed,
        fork_id=fork_id,
        baseline=baseline,
        include_paths=body.include_paths,
    )
    payload = result.to_dict()
    payload["parent_snapshot_id"] = snap.snapshot_id
    payload["calibration_source"] = source
    payload["regime_shift"] = econ_sim.transition_probability_shift(
        result.baseline_regime_probabilities, result.regime_probabilities
    )
    payload["baseline_sector_prices"] = {
        s: round(snap.sectors[s].market_price_index, 6) for s in SECTORS
    }
    if body.persist:
        store = current_store()
        try:
            store.record_fork(
                fork_id=fork_id,
                parent_snapshot_id=snap.snapshot_id,
                shocks=payload.get("shocks", []),
                result=payload,
                label=body.scenario_name,
                seed=body.seed,
                horizon_days=body.horizon_days,
                n_paths=body.monte_carlo_paths,
                elapsed_ms=result.elapsed_ms,
                model_version=snap.meta.model_version,
            )
        except Exception as exc:  # noqa: BLE001 - a scenario is not lost to a failed write
            log.warning("could not persist the fork: %s", exc)
    return json_safe(payload)


@router.get("/econ/forks")
def api_econ_forks(limit: int = 50, session_id: str = ""):
    """Fork history. Metadata only — results come from the detail route."""
    store = current_store()
    return {"forks": json_safe(store.list_forks(limit=limit, session_id=session_id))}


@router.get("/econ/forks/{fork_id}")
def api_econ_fork(fork_id: str):
    store = current_store()
    row = store.get_fork(fork_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Fork not found.")
    return json_safe(row)


@router.get("/econ/forks/{fork_id}/lineage")
def api_econ_fork_lineage(fork_id: str):
    """Walk a fork back to its canonical root."""
    store = current_store()
    chain = store.fork_lineage(fork_id)
    if not chain:
        raise HTTPException(status_code=404, detail="Fork not found.")
    return {
        "fork_id": fork_id,
        "depth": len(chain),
        "chain": json_safe(
            [
                {
                    "fork_id": c.get("fork_id"),
                    "label": c.get("label"),
                    "parent_snapshot_id": c.get("parent_snapshot_id"),
                    "parent_fork_id": c.get("parent_fork_id"),
                    "seed": c.get("seed"),
                    "created_at": c.get("created_at"),
                }
                for c in chain
            ]
        ),
    }


@router.get("/econ/transmission")
def api_econ_transmission(source_variable: str, delta_pct: float, max_order: int = 3):
    """How a change in one variable propagates, ranked by elasticity."""
    if not source_variable:
        raise HTTPException(status_code=400, detail="source_variable is required.")
    return json_safe(
        econ_sim.trace_transmission(
            source_variable, float(delta_pct), max_order=max(1, min(int(max_order), 4))
        )
    )


# --------------------------------------------------------------------------- #
# Scenario library
# --------------------------------------------------------------------------- #


@router.get("/econ/library")
def api_econ_library():
    """Named historical and hypothetical scenarios for the sandbox.

    Each entry is a set of shocks in the engine's own vocabulary plus a narrative and the
    channels it exercises. The page can load one into the shock builder or run it directly;
    nothing here is persisted until the user runs it."""
    from ...econ import library as scenario_library

    return {
        "scenarios": scenario_library.library(),
        "count": len(scenario_library.library()),
        "model_metadata": {
            "epistemic": "scenario-definition",
            "note": "Stylised scenarios, not historical replays. Shocks are model inputs.",
        },
    }


@router.get("/econ/library/{scenario_id}")
def api_econ_library_one(scenario_id: str):
    """One scenario definition by id."""
    from ...econ import library as scenario_library

    spec = scenario_library.get(scenario_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"unknown scenario {scenario_id!r}")
    return spec


@router.get("/econ/network")
def api_econ_network():
    """The sector input-output network, for a force/flow visual.

    Direct requirements are edges (who buys from whom); node size is the sector's total
    requirement weight. This is the same matrix the simulator propagates costs through, exposed
    read-only so a chart cannot drift from the model.
    """
    from ...econ.micro import TOTAL_REQUIREMENTS
    from ...econ.params import IO_MATRIX, SECTORS

    nodes = []
    for i, name in enumerate(SECTORS):
        nodes.append(
            {
                "name": name,
                "direct_inputs": float(IO_MATRIX[:, i].sum()),
                "total_requirements": float(TOTAL_REQUIREMENTS[:, i].sum()),
            }
        )
    links = []
    for i, source in enumerate(SECTORS):
        for j, target in enumerate(SECTORS):
            weight = float(IO_MATRIX[i, j])
            if weight > 0.0005:
                links.append({"source": source, "target": target, "value": round(weight, 5)})
    return {
        "nodes": nodes,
        "links": links,
        "counts": {"nodes": len(nodes), "links": len(links)},
        "model_metadata": {
            "epistemic": "model-structure",
            "note": "Leontief direct requirements; the simulator uses the full inverse for propagation.",
        },
    }


@router.get("/econ/validation")
def api_econ_validation():
    """Directional validation of every library episode plus the coefficient card.

    This is a sign test against an unshocked simulation, not a forecast-error backtest. It is the
    regression test that catches a dead channel (a credit shock that does not widen spreads, a
    recession that lowers unemployment) and the audit surface for the assumptions.
    """
    from ...econ.validation import report

    _snap, state, source = _build_state()
    payload = report(state)
    payload["calibration_source"] = source
    return json_safe(payload)


@router.get("/econ/estimation")
def api_econ_estimation(refresh: bool = False):
    """Estimate a Taylor rule and a reduced-form Phillips curve from cached FRED data.

    Cache-only by default: no page request triggers the 75-second FRED fetch. `refresh=true` is an
    explicit operator action and fetches the three series first. This is a diagnostic, not a
    structural DSGE estimate."""
    from ...econ.estimation import estimate

    return json_safe(estimate(refresh=bool(refresh)))


@router.post("/econ/sensitivity")
def api_econ_sensitivity(body: SensitivityBody):
    """A tornado over the supplied shocks: how much does each lever move the final outcome?"""
    from ...econ.sensitivity import structural_tornado, tornado

    _snap, state, source = _build_state()
    study = structural_tornado if body.mode == "structural" else tornado
    payload = study(
        [s.model_dump() for s in body.shocks],
        horizon_days=body.horizon_days,
        monte_carlo_paths=body.monte_carlo_paths,
        seed=body.seed,
        metric=body.metric,
        state=state,
    )
    payload["calibration_source"] = source
    return json_safe(payload)


@router.post("/econ/outlook")
def api_econ_outlook(body: OutlookBody):
    """Probability-weighted final outcome across the library (or a selected subset).

    The weights are explicit subjective priors; the per-scenario rows are returned so the
    weighted number can be challenged, not just consumed."""
    from ...econ.outlook import weighted_outlook

    _snap, state, source = _build_state()
    payload = weighted_outlook(
        body.ids,
        horizon_days=body.horizon_days,
        monte_carlo_paths=body.monte_carlo_paths,
        seed=body.seed,
        state=state,
    )
    payload["calibration_source"] = source
    return json_safe(payload)


@router.get("/econ/scenarios")
def api_econ_scenarios(kind: str = "", scope: str = "", limit: int = 100):
    store = current_store()
    return {"scenarios": json_safe(store.list_scenarios(kind=kind, scope=scope, limit=limit))}


@router.post("/econ/scenarios")
def api_econ_save_scenario(body: ScenarioDefBody):
    store = current_store()
    sid = store.save_scenario(
        name=body.name,
        shocks=[s.model_dump() for s in body.shocks],
        description=body.description,
        horizon_days=body.horizon_days,
        n_paths=body.n_paths,
        seed=body.seed,
        kind=body.kind,
        is_template=body.is_template,
        scenario_id=body.id,
    )
    return {"id": sid, "saved": True}


@router.delete("/econ/scenarios/{scenario_id}")
def api_econ_delete_scenario(scenario_id: str):
    store = current_store()
    if not store.delete_scenario(scenario_id):
        raise HTTPException(status_code=404, detail="Scenario not found.")
    return {"deleted": True, "id": scenario_id}


# --------------------------------------------------------------------------- #
# Briefing
# --------------------------------------------------------------------------- #


@router.get("/econ/briefing")
def api_econ_briefing(narrate: bool = False, store_briefing: bool = False):
    """The daily briefing.

    ``narrate=false`` (the default) returns the deterministic briefing, which needs no
    model and cannot fail. ``narrate=true`` asks the configured provider to write it —
    and still falls back to the deterministic text if that fails.
    """
    snap, _state, source = _build_state()
    client = None
    if narrate:
        try:
            from ...agent.config import AgentConfig
            from ...agent.llm import make_client

            # `AgentConfig()` — there is no `AgentConfig.load()`. The briefing path called
            # one, and because this block is guarded by try/except the AttributeError was
            # swallowed and narration quietly fell back to the deterministic text every
            # single time, so `narrate=true` could never have worked.
            cfg = AgentConfig()
            if _provider_usable(cfg):
                client = make_client(cfg)
        except Exception as exc:  # noqa: BLE001 - no provider means the deterministic path
            log.warning("econ briefing: no narration client (%s)", exc)
            client = None

    briefing = econ_brief.build_briefing(snap, client=client, use_llm=bool(client is not None))
    out = json_safe(briefing.model_dump())
    out["calibration_source"] = source
    out["prompt_template_id"] = econ_brief.PROMPT_ID
    if store_briefing:
        b, bid = econ_brief.generate_and_store(
            snap, client=client, use_llm=bool(client is not None)
        )
        out["stored_briefing_id"] = bid
    return out


@router.get("/econ/briefings")
def api_econ_briefings(limit: int = 50):
    store = current_store()
    return {"briefings": json_safe(store.list_briefings(limit=limit))}


def _configured_tool_budget() -> int:
    """The report's tool-call budget from the Settings page, with a safe fallback."""
    try:
        from ...agent.config import AgentConfig

        return AgentConfig().econ_report_max_tool_calls()
    except Exception as exc:  # noqa: BLE001 - a bad config must not block a report
        log.warning("econ report: could not read the tool-call budget: %s", exc)
        return econ_report.DEFAULT_MAX_TOOL_CALLS


#: Upper bound on rounds for a report. A safety net, not the limit: the tool-call budget governs.
#: Sized so the largest configurable budget (200 calls) can always be spent even by a model that
#: asks for one call per round, which is 10x the DEFAULT_MAX_TOOL_CALLS the settings field ships.
_REPORT_MAX_ROUNDS = 220


class ReportBody(BaseModel):
    focus: str = ""
    #: A safety net so a model returning one tool call per round cannot loop forever. The real
    #: limit is `max_tool_calls`; the two are deliberately not the same control.
    max_rounds: int = Field(default=_REPORT_MAX_ROUNDS, ge=1, le=_REPORT_MAX_ROUNDS)
    #: How many tool calls the report may make. `None` means "use the configured budget"
    #: (Settings -> Economy report tool calls), so the UI does not have to send it.
    max_tool_calls: int | None = Field(default=None, ge=1, le=200)
    #: Sector weights so the report can stress the user's own book. Optional.
    portfolio_weights: dict[str, float] = Field(default_factory=dict)
    #: Run against the deterministic briefing instead of an LLM. Used by the UI's
    #: "no provider configured" path and by tests.
    deterministic_only: bool = False
    #: File the finished report as an agent session so it appears on the research page
    #: beside the plans. Default true: a report nobody can find again is a report nobody
    #: will cite.
    store_session: bool = True
    #: Owner bucket for the session (the memory-partition convention).
    actor: str = ""


@router.post("/econ/report")
def api_econ_report(body: ReportBody):
    """Write an investigative report on the economy using the five econ tools.

    This is a *bounded agent loop*, not a single completion: the model sees the tool
    schemas, calls them, reads the results, runs scenarios, and only then writes. That is
    why it can take a minute or two — the response carries ``rounds`` and ``tool_calls`` so
    the caller can see the working, and ``elapsed_ms``.

    Two modes, deliberately distinct:

    * ``deterministic_only=true`` returns the anomaly-detector briefing. No provider, no
      cost, instant. This is what the daily pipeline uses.
    * the default runs the LLM loop, and *degrades* to a clear error when no provider is
      configured rather than returning an empty report that reads as "nothing to report".
    """
    snap, _state, source = _build_state()

    if body.deterministic_only:
        briefing = econ_brief.build_briefing(snap, use_llm=False)
        return json_safe(
            {
                "ok": True,
                "mode": "deterministic",
                "title": briefing.headline_title,
                "report_md": briefing.executive_summary_md,
                "findings": [f.to_dict() for f in econ_brief.detect_anomalies(snap)],
                "suggested_experiments": briefing.suggested_sandbox_experiments,
                "tool_calls": [],
                "calibration_source": source,
                "prompt_id": econ_brief.PROMPT_ID,
                "model_metadata": _metadata(snap, source),
            }
        )

    client = None
    provider_error = ""
    try:
        from ...agent.config import AgentConfig
        from ...agent.llm import make_client

        cfg = AgentConfig()
        if _provider_usable(cfg):
            client = make_client(cfg)
        else:
            provider_error = f"no API key is configured for provider {cfg.provider()!r}"
    except Exception as exc:  # noqa: BLE001 - a missing provider is not a 500
        provider_error = str(exc)
        client = None

    if client is None:
        # Degrade to the briefing rather than failing: the user asked for a report and a
        # deterministic one is strictly better than an error page.
        briefing = econ_brief.build_briefing(snap, use_llm=False)
        return json_safe(
            {
                "ok": False,
                "mode": "deterministic_fallback",
                "error": (
                    "No LLM provider is available, so no investigative report could be "
                    f"written ({provider_error}). The deterministic briefing is shown "
                    "instead; configure a provider in Settings to get the full report."
                ),
                "title": briefing.headline_title,
                "report_md": briefing.executive_summary_md,
                "findings": [f.to_dict() for f in econ_brief.detect_anomalies(snap)],
                "tool_calls": [],
                "calibration_source": source,
                "prompt_id": econ_brief.PROMPT_ID,
                "model_metadata": _metadata(snap, source),
            }
        )

    tool_budget = body.max_tool_calls or _configured_tool_budget()
    # The session is opened BEFORE the investigation so every LLM call can be attributed to it
    # through `audit_context`, which is what makes the report auditable on the Research page: the
    # Console reads the audit ledger by session id, and a call recorded without one cannot be
    # joined back to the report it produced.
    session_id = ""
    if body.store_session:
        session_id = econ_report.open_report_session(
            actor=body.actor, focus=body.focus, budget=tool_budget
        )
    result = econ_report.generate_report(
        client=client,
        focus=body.focus,
        max_rounds=body.max_rounds,
        max_tool_calls=tool_budget,
        include_portfolio=body.portfolio_weights or None,
        on_session=lambda: session_id,
    )
    payload = result.to_dict()
    payload["mode"] = "llm"
    payload["calibration_source"] = source
    payload["snapshot_id"] = snap.snapshot_id
    payload["anomalies"] = [f.to_dict() for f in econ_brief.detect_anomalies(snap)]
    payload["model_metadata"] = {
        **payload.get("model_metadata", {}),
        **_metadata(snap, source),
    }
    # File it on the research page so the report sits beside the plans, with its tool
    # transcript readable as the session's working. Fail-soft: the caller gets the report
    # regardless, and a storage failure must not turn a good investigation into an error.
    if session_id:
        econ_report.complete_report_session(session_id, result, focus=body.focus)
        payload["session_id"] = session_id
    return json_safe(payload)


@router.get("/econ/reports")
def api_econ_reports(limit: int = 25):
    """The stored briefings, newest first. Metadata only."""
    store = current_store()
    return {"reports": json_safe(store.list_briefings(limit=limit))}


@router.get("/econ/report/settings")
def api_econ_report_settings():
    """The report's current budget, so the page can display what it will actually do."""
    return {
        "max_tool_calls": _configured_tool_budget(),
        "default_max_tool_calls": econ_report.DEFAULT_MAX_TOOL_CALLS,
        "max_rounds": econ_report.MAX_ROUNDS,
    }


@router.get("/econ/counts")
def api_econ_counts():
    """Row counts per table, for the diagnostics strip."""
    store = current_store()
    return {"counts": store.counts(), "model_version": MODEL_VERSION}
