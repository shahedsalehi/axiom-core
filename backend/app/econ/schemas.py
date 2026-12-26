"""Pydantic v2 state models for the economic simulator.

The spec asked for "strict state validation" so states can be snapshotted, diffed and
dropped into prompts. This goes one step further, because it is the difference between
a model Axiom can reason over and one it can be *misled* by:

**Every numeric block carries its epistemic status.** Axiom's cardinal rule is that the
agent must not invent or mistake data. An economy simulator is the most dangerous thing
you could add to that system, because a simulated GDP path looks exactly like an
observed one once it is a float in a dict. So the distinction is structural rather than
a convention:

  * ``OBSERVED``  — came from a real data source, with the as-of date recorded
  * ``DERIVED``   — computed from observations by a stated formula (e.g. a z-score)
  * ``SIMULATED`` — produced by the model's own equations

The LLM tools surface this per field group, and the narrator prompt is written against
it. A snapshot whose calibration failed is explicitly ``uncalibrated`` rather than
silently starting from invented initial conditions.

Validation is strict where being loose would be a silent data bug: rates are bounded to
the ranges the params allow, probabilities must be a proper distribution, and the I-O
derived vectors must match the sector tuple in length and order.
"""

from __future__ import annotations

import time
import uuid
from datetime import date, datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .params import (
    BLOCS,
    MODEL_VERSION,
    REGIMES,
    SECTORS,
    TENOR_LABELS,
)

# --------------------------------------------------------------------------- #
# Epistemic status
# --------------------------------------------------------------------------- #

EpistemicStatus = Literal["observed", "derived", "simulated"]
RegimeType = Literal["GOLDILOCKS", "OVERHEATING", "STAGFLATION", "LIQUIDITY_CRISIS"]
BlocCode = Literal["US", "CA", "GLOBAL"]


class Block(BaseModel):
    """A group of values sharing one epistemic status and one provenance note.

    Tool responses are assembled from blocks rather than bare floats, so the model
    cannot be handed a number without also being handed what kind of number it is.
    """

    model_config = ConfigDict(frozen=True)

    status: EpistemicStatus
    values: dict[str, Any] = Field(default_factory=dict)
    source: str = Field("", description="Where the values came from (dataset, formula)")
    as_of: str = Field("", description="ISO timestamp/date of the underlying observation")
    note: str = ""


class Provenance(BaseModel):
    """Where a snapshot's anchor values came from, and how stale they are."""

    model_config = ConfigDict(frozen=True)

    calibrated: bool = Field(
        False,
        description="False when real data was unavailable; the snapshot then starts from "
        "the model's neutral defaults and says so rather than inventing anchors.",
    )
    as_of: str = Field("", description="ISO date of the newest observation used")
    age_days: float | None = Field(None, description="Age of the newest observation")
    sources: list[str] = Field(default_factory=list)
    missing: list[str] = Field(
        default_factory=list, description="Series that were unavailable, by name"
    )
    notes: list[str] = Field(default_factory=list)

    @property
    def is_stale(self) -> bool:
        """Older than a week of calendar days — long enough to matter for a daily model."""
        return self.age_days is not None and self.age_days > 7.0


class ModelMeta(BaseModel):
    """Identity of the run, carried on every snapshot and result.

    ``seed`` is what makes a fork reproducible for the audit trail: the same seed and
    the same parent snapshot must reproduce bit-identical paths (see
    ``simulate.py`` and ``test_econ_determinism``).
    """

    model_config = ConfigDict(frozen=True)

    model_version: str = MODEL_VERSION
    seed: int = 0
    created_at: float = Field(default_factory=time.time)
    epistemic: EpistemicStatus = "simulated"


# --------------------------------------------------------------------------- #
# Macro
# --------------------------------------------------------------------------- #


class YieldCurve(BaseModel):
    """A sovereign curve at Axiom's six tenors, in percent."""

    model_config = ConfigDict(frozen=True)

    tenor_3m: float
    tenor_1y: float
    tenor_2y: float
    tenor_5y: float
    tenor_10y: float
    tenor_30y: float

    def as_dict(self) -> dict[str, float]:
        return {
            "3M": self.tenor_3m,
            "1Y": self.tenor_1y,
            "2Y": self.tenor_2y,
            "5Y": self.tenor_5y,
            "10Y": self.tenor_10y,
            "30Y": self.tenor_30y,
        }

    def vector(self) -> list[float]:
        return [
            self.tenor_3m, self.tenor_1y, self.tenor_2y,
            self.tenor_5y, self.tenor_10y, self.tenor_30y,
        ]

    @property
    def spread_10y_2y(self) -> float:
        """The classic inversion signal. Negative == inverted."""
        return self.tenor_10y - self.tenor_2y

    @property
    def spread_10y_3m(self) -> float:
        return self.tenor_10y - self.tenor_3m

    @property
    def inverted(self) -> bool:
        return self.spread_10y_2y < 0.0 or self.spread_10y_3m < 0.0


class MacroBlocState(BaseModel):
    """One economy. Field names follow the spec so the two documents line up."""

    model_config = ConfigDict(frozen=True)

    bloc_code: BlocCode
    gdp_growth_yoy: float = Field(..., ge=-30.0, le=40.0, description="Real GDP growth %")
    output_gap: float = Field(..., ge=-25.0, le=25.0, description="% from potential")
    cpi_headline_yoy: float = Field(..., ge=-20.0, le=100.0)
    cpi_core_yoy: float = Field(..., ge=-20.0, le=60.0)
    unemployment_rate: float = Field(..., ge=0.0, le=60.0)
    wage_growth_yoy: float = Field(..., ge=-20.0, le=60.0)
    policy_rate: float = Field(..., ge=0.0, le=30.0, description="Overnight target %")
    qt_qe_pace_billions_monthly: float = Field(0.0, ge=-500.0, le=500.0)
    yield_curve: YieldCurve
    ig_credit_spread_bps: float = Field(..., ge=0.0, le=2000.0)
    hy_credit_spread_bps: float = Field(..., ge=0.0, le=4000.0)
    consumer_sentiment_index: float = Field(..., ge=0.0, le=200.0)
    pmi_manufacturing: float = Field(..., ge=0.0, le=100.0)
    pmi_services: float = Field(..., ge=0.0, le=100.0)
    #: True when the policy rate is pinned at the effective lower bound. The agent has
    #: to know this: at the ZLB a further negative shock cannot be met with a cut, so
    #: the historical policy response is unavailable.
    at_zero_lower_bound: bool = False
    #: Fiscal stance: primary deficit as % of GDP. Drives the term premium.
    primary_deficit_pct_gdp: float = Field(0.0, ge=-20.0, le=40.0)
    #: Rolling standard deviation of the daily policy-rate change, used for z-scores.
    policy_rate_vol_bps: float = Field(0.0, ge=0.0, le=500.0)

    @field_validator("yield_curve", mode="before")
    @classmethod
    def _accept_plain_dict(cls, v: Any) -> Any:
        """Allow a bare dict with the public keys, so callers can build states cheaply."""
        if isinstance(v, dict) and "tenor_3m" not in v:
            mapped = {
                "tenor_3m": v.get("3M"),
                "tenor_1y": v.get("1Y"),
                "tenor_2y": v.get("2Y"),
                "tenor_5y": v.get("5Y"),
                "tenor_10y": v.get("10Y"),
                "tenor_30y": v.get("30Y"),
            }
            if all(x is not None for x in mapped.values()):
                return mapped
        return v


# --------------------------------------------------------------------------- #
# Micro
# --------------------------------------------------------------------------- #


class SectorMicroState(BaseModel):
    """A GICS sector's operating and valuation state."""

    model_config = ConfigDict(frozen=True)

    sector_name: str
    capacity_utilization: float = Field(..., ge=0.0, le=120.0, description="%")
    inventory_to_sales_ratio: float = Field(..., ge=0.0, le=10.0)
    input_cost_pressure_index: float = Field(
        ..., ge=0.0, le=10.0, description="1.0 == neutral; >1 means inputs inflating"
    )
    pricing_power_score: float = Field(..., ge=0.0, le=1.0)
    ebitda_margin_ttm: float = Field(..., ge=-100.0, le=90.0, description="%")
    forward_eps_growth_est: float = Field(..., ge=-80.0, le=120.0, description="%")
    debt_service_coverage_ratio: float = Field(..., ge=0.0, le=50.0)
    implied_equity_risk_premium: float = Field(..., ge=0.0, le=40.0)
    fair_value_multiple_pe: float = Field(..., ge=0.0, le=200.0)
    market_price_index: float = Field(..., gt=0.0, description="Normalised, 100 == base")
    #: (market premium over fair value) - 1. Positive == expensive vs the model.
    valuation_gap_pct: float = Field(0.0, ge=-95.0, le=400.0)
    #: Direct + indirect input cost change this step, percent, from the I-O propagation.
    input_cost_inflation_pct: float = Field(0.0, ge=-50.0, le=150.0)

    @field_validator("sector_name")
    @classmethod
    def _known_sector(cls, v: str) -> str:
        if v not in SECTORS:
            raise ValueError(f"unknown sector {v!r}; expected one of {list(SECTORS)}")
        return v


class HouseholdCohortState(BaseModel):
    """One income tier. Kept as a state because MPC asymmetry is a real mechanism."""

    model_config = ConfigDict(frozen=True)

    name: str
    population_share: float = Field(..., ge=0.0, le=1.0)
    income_share: float = Field(..., ge=0.0, le=1.0)
    mpc: float = Field(..., ge=0.0, le=1.0)
    excess_savings_months: float = Field(..., ge=0.0, le=24.0)
    delinquency_rate: float = Field(..., ge=0.0, le=1.0)
    #: Aggregate consumption impulse this cohort contributes, in % of baseline spend.
    consumption_impulse_pct: float = Field(0.0, ge=-50.0, le=50.0)


# --------------------------------------------------------------------------- #
# Markets
# --------------------------------------------------------------------------- #


class GlobalCommoditiesAndFX(BaseModel):
    """Cross-asset block. These ARE the observed inputs when calibration succeeds."""

    model_config = ConfigDict(frozen=True)

    wti_crude_usd: float = Field(..., gt=0.0, le=1000.0)
    gold_oz_usd: float = Field(..., gt=0.0, le=50000.0)
    copper_ton_usd: float = Field(..., gt=0.0, le=100000.0)
    usd_cad: float = Field(..., gt=0.0, le=10.0)
    dxy_index: float = Field(..., gt=0.0, le=400.0)
    vix_index: float = Field(..., ge=0.0, le=200.0)
    systemic_liquidity_index: float = Field(
        ..., ge=0.0, le=10.0, description="1.0 == normal; >1 means funding stress"
    )


# --------------------------------------------------------------------------- #
# The snapshot
# --------------------------------------------------------------------------- #


def new_snapshot_id() -> str:
    return f"econ-{uuid.uuid4().hex[:16]}"


class DailyEconomySnapshot(BaseModel):
    """The complete economic state for one simulated day.

    Immutable by configuration: a snapshot is a record, not a scratchpad. Forking
    produces a *new* snapshot (see ``simulate.py``), which is what keeps the canonical
    timeline safe from every counterfactual the agent runs.
    """

    model_config = ConfigDict(frozen=True)

    snapshot_id: str = Field(default_factory=new_snapshot_id)
    sim_date: date
    parent_snapshot_id: str | None = None
    is_sandbox_fork: bool = False
    current_regime: RegimeType
    regime_probabilities: dict[str, float]
    macro_blocs: dict[str, MacroBlocState]
    sectors: dict[str, SectorMicroState]
    households: dict[str, HouseholdCohortState] = Field(default_factory=dict)
    #: v3 blocks: ``block -> bloc -> field`` (banking, housing, fiscal, expectations, external,
    #: climate, firms). Kept as a nested map so a new field does not require a schema migration.
    blocks: dict[str, Any] = Field(default_factory=dict)
    markets: GlobalCommoditiesAndFX
    active_exogenous_shocks: list[str] = Field(default_factory=list)
    provenance: Provenance = Field(default_factory=Provenance)
    meta: ModelMeta = Field(default_factory=ModelMeta)

    @field_validator("regime_probabilities")
    @classmethod
    def _probs_are_a_distribution(cls, v: dict[str, float]) -> dict[str, float]:
        if not v:
            raise ValueError("regime_probabilities must not be empty")
        unknown = set(v) - set(REGIMES)
        if unknown:
            raise ValueError(f"unknown regime(s) {sorted(unknown)}; expected {list(REGIMES)}")
        total = sum(v.values())
        if not 0.99 <= total <= 1.01:
            raise ValueError(f"regime probabilities sum to {total:.4f}, expected 1.0")
        if any(p < -1e-9 for p in v.values()):
            raise ValueError("regime probabilities must be non-negative")
        return v

    @model_validator(mode="after")
    def _shape_is_consistent(self) -> "DailyEconomySnapshot":
        if set(self.macro_blocs) != set(BLOCS):
            raise ValueError(
                f"macro_blocs must be exactly {list(BLOCS)}, got {sorted(self.macro_blocs)}"
            )
        if set(self.sectors) != set(SECTORS):
            raise ValueError(
                f"sectors must be exactly the {len(SECTORS)} GICS sectors, "
                f"missing {sorted(set(SECTORS) - set(self.sectors))}"
            )
        if self.current_regime not in self.regime_probabilities:
            raise ValueError("current_regime must appear in regime_probabilities")
        return self

    # -- convenience accessors used by the tools and the narrator ------------- #

    @property
    def regime_confidence(self) -> float:
        """Probability mass on the chosen regime — how sure the model is."""
        return float(self.regime_probabilities.get(self.current_regime, 0.0))

    def curve(self, bloc: str) -> YieldCurve:
        return self.macro_blocs[bloc].yield_curve

    def to_prompt_dict(self, *, sectors: list[str] | None = None) -> dict[str, Any]:
        """A compact, JSON-safe view for a prompt.

        Deliberately narrower than ``model_dump()``: it drops the meta block and any
        sector the caller did not ask for, because context is the scarce resource and
        the full dump is an order of magnitude larger.
        """
        wanted = sectors or list(SECTORS)
        return {
            "sim_date": self.sim_date.isoformat(),
            "regime": self.current_regime,
            "regime_confidence": round(self.regime_confidence, 4),
            "regime_probabilities": {
                k: round(float(v), 4) for k, v in self.regime_probabilities.items()
            },
            "macro": {
                b: {
                    "gdp_growth_yoy": round(s.gdp_growth_yoy, 3),
                    "output_gap": round(s.output_gap, 3),
                    "cpi_headline_yoy": round(s.cpi_headline_yoy, 3),
                    "cpi_core_yoy": round(s.cpi_core_yoy, 3),
                    "unemployment_rate": round(s.unemployment_rate, 3),
                    "policy_rate": round(s.policy_rate, 3),
                    "at_zlb": s.at_zero_lower_bound,
                    "curve": {k: round(v, 3) for k, v in s.yield_curve.as_dict().items()},
                    "spread_10y_2y": round(s.yield_curve.spread_10y_2y, 3),
                    "hy_oas_bps": round(s.hy_credit_spread_bps, 1),
                }
                for b, s in self.macro_blocs.items()
            },
            "markets": {
                "wti": round(self.markets.wti_crude_usd, 2),
                "gold": round(self.markets.gold_oz_usd, 2),
                "usd_cad": round(self.markets.usd_cad, 4),
                "vix": round(self.markets.vix_index, 2),
                "liquidity_index": round(self.markets.systemic_liquidity_index, 3),
            },
            "blocks": {
                block: {
                    b: {k: round(float(v), 3) for k, v in fields.items()}
                    for b, fields in by_bloc.items()
                    if b in ("US", "GLOBAL")
                }
                for block, by_bloc in self.blocks.items()
            },
            "sectors": {
                s: {
                    "ebitda_margin_ttm": round(self.sectors[s].ebitda_margin_ttm, 3),
                    "fair_pe": round(self.sectors[s].fair_value_multiple_pe, 2),
                    "price_index": round(self.sectors[s].market_price_index, 2),
                    "valuation_gap_pct": round(self.sectors[s].valuation_gap_pct, 2),
                }
                for s in wanted
            },
            "calibration": {
                "calibrated": self.provenance.calibrated,
                "as_of": self.provenance.as_of,
            },
        }


# --------------------------------------------------------------------------- #
# Shocks and scenario results
# --------------------------------------------------------------------------- #

ShockType = Literal["absolute_delta_bps", "percentage_change", "override_value"]


class ShockSpec(BaseModel):
    """One exogenous intervention on a branch.

    ``target_variable`` uses a dotted path into the snapshot (``US.policy_rate``,
    ``markets.wti_crude_usd``, ``sectors.Energy.input_cost_pressure_index``). Paths are
    validated against the snapshot when the shock is applied, not here, because the
    target set is a property of the state rather than of the schema.
    """

    model_config = ConfigDict(frozen=True)

    target_variable: str = Field(..., min_length=3, description="Dotted path, e.g. 'US.policy_rate'")
    shock_type: ShockType = "percentage_change"
    magnitude: float = Field(
        ..., description="Interpretation depends on shock_type; bps for delta_bps"
    )
    onset_day: int = Field(0, ge=0, le=252)
    decay_half_life_days: int = Field(
        0, ge=0, le=504, description="0 == the shock persists for the whole horizon"
    )
    label: str = ""

    @property
    def is_permanent(self) -> bool:
        return self.decay_half_life_days <= 0


class ScenarioSpec(BaseModel):
    """A named, reproducible experiment: a parent, a shock set, a horizon, a seed."""

    model_config = ConfigDict(frozen=True)

    scenario_name: str = Field(..., min_length=1, max_length=120)
    horizon_days: int = Field(30, ge=1, le=252)
    monte_carlo_paths: int = Field(200, ge=1, le=1000)
    shocks: list[ShockSpec] = Field(default_factory=list, max_length=24)
    seed: int = 0
    description: str = ""


# --------------------------------------------------------------------------- #
# Briefing (spec §6 stage 2)
# --------------------------------------------------------------------------- #


class DailyMacroBriefing(BaseModel):
    """The structured daily intelligence object.

    ``sim_date`` and the conviction score are validated ranges; the free-text fields are
    written by the narrator. ``suggested_sandbox_experiments`` is the feedback loop the
    spec asks for: the summariser hands the trading agent concrete hypotheses to test.
    """

    model_config = ConfigDict(frozen=True)

    sim_date: date
    headline_title: str = Field(..., max_length=200)
    executive_summary_md: str
    dominant_regime_narrative: str
    top_3_macro_drivers: list[str] = Field(default_factory=list, max_length=6)
    sector_winners_and_losers: dict[str, str] = Field(default_factory=dict)
    cross_asset_divergences_flagged: list[str] = Field(default_factory=list)
    suggested_sandbox_experiments: list[str] = Field(default_factory=list, max_length=5)
    conviction_score_macro_clarity: float = Field(..., ge=0.0, le=1.0)
    #: Populated by the pipeline, not the model: which numbers the briefing asserted and
    #: where they came from, so the claim linter can verify them.
    evidence: dict[str, Any] = Field(default_factory=dict)
    generated_at: float = Field(default_factory=time.time)
    prompt_id: str = ""
    prompt_version: int | None = None


# --------------------------------------------------------------------------- #
# Serialisation helpers
# --------------------------------------------------------------------------- #


def json_safe(obj: Any) -> Any:
    """Recursively make a value JSON-safe.

    Mirrors ``agent.tools._clean``: NaN/Inf become ``None``. The simulator is numeric and
    a NaN in a tool response would reach the model as the literal string ``NaN``.
    """
    import math

    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, BaseModel):
        return json_safe(obj.model_dump())
    return obj


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = [
    "BLOCS",
    "TENOR_LABELS",
    "BlocCode",
    "Block",
    "DailyEconomySnapshot",
    "DailyMacroBriefing",
    "EpistemicStatus",
    "GlobalCommoditiesAndFX",
    "HouseholdCohortState",
    "MacroBlocState",
    "ModelMeta",
    "Provenance",
    "RegimeType",
    "ScenarioSpec",
    "SectorMicroState",
    "ShockSpec",
    "ShockType",
    "YieldCurve",
    "json_safe",
    "new_snapshot_id",
    "utc_now_iso",
]
