"""Rebuild a mutable engine state from a persisted snapshot.

This exists because the simulator deliberately has **two representations**:

* ``DailyEconomySnapshot`` — frozen, validated, JSON-safe, what the store keeps and the
  API/tools return. It is the contract with the outside world.
* ``EngineState`` — mutable, fast, plain floats, what ``step()`` and ``run_scenario()``
  operate on. It is the contract with the maths.

Something has to cross between them, and it needs to live in exactly one place. Two
near-identical copies appeared during development (one in the tool layer, one in the API
router) and they promptly diverged: the router's copy built a *snapshot* where
``run_scenario(baseline=...)`` wanted an *EngineState*, which type-checked as ``Any`` and
failed deep inside the divergence calculation as an ``AttributeError`` on an object that
looked almost right. One implementation, one test.
"""

from __future__ import annotations

from .calibrate import NEUTRAL_DEFAULTS
from .orchestrator import EngineState, initial_state
from .params import BLOCS
from .schemas import DailyEconomySnapshot


def state_from_snapshot(snap: DailyEconomySnapshot) -> EngineState:
    """Rebuild a mutable :class:`EngineState` from a frozen snapshot.

    Reconstructed from the snapshot's **public** fields rather than by pickling
    internals, so the store's schema and the engine's internals stay independently
    evolvable: a new private attribute on ``EngineState`` needs a sensible default, not a
    storage migration.
    """
    anchors: dict[str, dict[str, float]] = {}
    for bloc in BLOCS:
        st = snap.macro_blocs.get(bloc)
        if st is None:
            anchors[bloc] = dict(NEUTRAL_DEFAULTS[bloc])
            continue
        anchors[bloc] = {
            "gdp_growth_yoy": st.gdp_growth_yoy,
            "output_gap": st.output_gap,
            "cpi_headline_yoy": st.cpi_headline_yoy,
            "cpi_core_yoy": st.cpi_core_yoy,
            "unemployment_rate": st.unemployment_rate,
            "wage_growth_yoy": st.wage_growth_yoy,
            "policy_rate": st.policy_rate,
            "ig_credit_spread_bps": st.ig_credit_spread_bps,
            "hy_credit_spread_bps": st.hy_credit_spread_bps,
            "consumer_sentiment_index": st.consumer_sentiment_index,
            "pmi_manufacturing": st.pmi_manufacturing,
            "pmi_services": st.pmi_services,
            "primary_deficit_pct_gdp": st.primary_deficit_pct_gdp,
            "ten_year_yield": st.yield_curve.tenor_10y,
        }

    markets = {
        "wti_crude_usd": snap.markets.wti_crude_usd,
        "gold_oz_usd": snap.markets.gold_oz_usd,
        "copper_ton_usd": snap.markets.copper_ton_usd,
        "usd_cad": snap.markets.usd_cad,
        "dxy_index": snap.markets.dxy_index,
        "vix_index": snap.markets.vix_index,
        "systemic_liquidity_index": snap.markets.systemic_liquidity_index,
    }

    state = initial_state(
        sim_date=snap.sim_date,
        bloc_anchors=anchors,
        market_anchors=markets,
        provenance=snap.provenance,
        regime_name=snap.current_regime,
        seed=snap.meta.seed,
    )

    # Persisted v3 blocks are state, not derivations: carry them across so a fork starts where
    # the user actually was. Older snapshots have no blocks, in which case the seeded defaults
    # from `initial_state` stand.
    if getattr(snap, "blocks", None):
        for block, by_bloc in snap.blocks.items():
            state.blocks.setdefault(block, {})
            for bloc, fields in (by_bloc or {}).items():
                try:
                    state.blocks[block][bloc] = {str(k): float(v) for k, v in fields.items()}
                except (TypeError, ValueError):
                    continue

    # Carry the persisted sector state across rather than re-deriving it, so a scenario
    # forks the state that was actually stored and shown to the user.
    for name, sec in snap.sectors.items():
        target = state.sectors.get(name)
        if target is None:
            continue
        target.ebitda_margin_ttm = sec.ebitda_margin_ttm
        target.market_price_index = sec.market_price_index
        target.fair_value_multiple_pe = sec.fair_value_multiple_pe
        target.capacity_utilization = sec.capacity_utilization
        target.inventory_to_sales_ratio = sec.inventory_to_sales_ratio
        target.forward_eps_growth_est = sec.forward_eps_growth_est
        target.debt_service_coverage_ratio = sec.debt_service_coverage_ratio
        target.input_cost_inflation_pct = sec.input_cost_inflation_pct

    state.snapshot_id = snap.snapshot_id
    return state


__all__ = ["state_from_snapshot"]
