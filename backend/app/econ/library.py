"""A named scenario library for the economy sandbox.

A simulator with a shock builder is a tool; a simulator with a library is a way to think. These
are *stylised* historical and hypothetical episodes, expressed in the model's own shock vocabulary
so they are reproducible, comparable, and honest about being model input rather than a replay of
history. Each carries a narrative, the channels it exercises, and what to watch.

The library is intentionally small and opinionated. Adding a scenario is a data edit, not a code
path; the validation below refuses a target the engine cannot actually shock, so a typo cannot
silently produce a no-op.
"""

from __future__ import annotations

from typing import Any

from .ensemble import resolve_target


def _shock(
    target: str,
    magnitude: float,
    *,
    shock_type: str = "absolute_delta_bps",
    onset_day: int = 0,
    decay_half_life_days: int = 0,
    label: str = "",
) -> dict[str, Any]:
    return {
        "target_variable": target,
        "shock_type": shock_type,
        "magnitude": float(magnitude),
        "onset_day": int(onset_day),
        "decay_half_life_days": int(decay_half_life_days),
        "label": label,
    }


SCENARIOS: tuple[dict[str, Any], ...] = (
    {
        "id": "gfc_2008",
        "name": "Global Financial Crisis (2008)",
        "category": "Historical",
        "date": "2008-09",
        "horizon_days": 60,
        "tags": ["credit", "housing", "recession", "systemic"],
        "description": "A credit shock becomes a demand shock: spreads gap out, liquidity drains, "
        "equity and housing wealth fall, and the central bank cuts into a recession.",
        "narrative": "The model's channels: the HY spread blows out and the financial-conditions "
        "drag hits the IS curve; VIX and liquidity stress feed the regime layer; policy turns "
        "accommodative but the real rate stays high because inflation is falling.",
        "watch": ["HY spread", "output gap", "liquidity", "policy rate", "Financials"],
        "shocks": [
            _shock("US.hy_credit_spread_bps", 950, label="Credit spreads gap out"),
            _shock("US.ig_credit_spread_bps", 350, label="IG follows HY"),
            _shock("markets.vix_index", 45, shock_type="absolute_delta_bps", label="Volatility spike"),
            _shock("markets.systemic_liquidity_index", -0.65, shock_type="percentage_change", label="Liquidity drains"),
            _shock("US.output_gap", -4.0, shock_type="absolute_delta_bps", label="Demand collapses"),
            _shock("US.policy_rate", -250, label="Emergency cuts"),
            _shock("sectors.Financials.market_price_index", -30, shock_type="percentage_change", label="Banks re-rate"),
            _shock("sectors.Real Estate.market_price_index", -28, shock_type="percentage_change", label="Housing wealth falls"),
        ],
    },
    {
        "id": "covid_2020",
        "name": "COVID shutdown (2020)",
        "category": "Historical",
        "date": "2020-03",
        "horizon_days": 45,
        "tags": ["pandemic", "supply", "fiscal", "liquidity"],
        "description": "A simultaneous supply and demand shock, followed by extraordinary policy "
        "support. The oil price collapse is as important as the virus.",
        "narrative": "Activity stops, unemployment jumps, and the liquidity and credit channels "
        "seize. The scenario shows why a demand-only model misses the inflation that followed: "
        "the supply side and the fiscal response are both explicit.",
        "watch": ["unemployment", "output gap", "WTI", "liquidity", "Consumer Discretionary"],
        "shocks": [
            _shock("US.output_gap", -8.0, shock_type="absolute_delta_bps", label="Activity stops"),
            _shock("US.unemployment_rate", 8.0, shock_type="absolute_delta_bps", label="Job losses"),
            _shock("markets.wti_crude_usd", -55, shock_type="percentage_change", label="Oil demand collapse"),
            _shock("markets.vix_index", 50, label="Volatility spike"),
            _shock("markets.systemic_liquidity_index", -0.5, shock_type="percentage_change", label="Liquidity stress"),
            _shock("US.policy_rate", -150, label="Emergency easing"),
            _shock("US.primary_deficit_pct_gdp", 8.0, shock_type="absolute_delta_bps", label="Fiscal support"),
            _shock("sectors.Consumer Discretionary.market_price_index", -25, shock_type="percentage_change", label="Discretionary demand"),
        ],
    },
    {
        "id": "inflation_2022",
        "name": "Inflation shock (2022)",
        "category": "Historical",
        "date": "2022-03",
        "horizon_days": 60,
        "tags": ["inflation", "energy", "rates", "curve"],
        "description": "An energy and goods-price shock meets a slow central bank; policy then "
        "hikes hard enough to invert the curve.",
        "narrative": "Headline inflation leads core, the real rate is negative at first, and the "
        "curve inverts as the market prices the hiking cycle. This is the scenario that tests "
        "whether the model understands the difference between a supply shock and demand.",
        "watch": ["headline vs core", "10y-2y", "HY spread", "Energy", "Utilities"],
        "shocks": [
            _shock("markets.wti_crude_usd", 65, shock_type="percentage_change", label="Energy shock"),
            _shock("US.cpi_core_yoy", 2.5, shock_type="absolute_delta_bps", label="Core goods inflation"),
            _shock("US.policy_rate", 425, label="Hiking cycle"),
            _shock("US.hy_credit_spread_bps", 180, label="Credit reprices"),
            _shock("sectors.Energy.market_price_index", 25, shock_type="percentage_change", label="Energy outperforms"),
        ],
    },
    {
        "id": "volcker_1980",
        "name": "Volcker disinflation (1980)",
        "category": "Historical",
        "date": "1980-01",
        "horizon_days": 90,
        "tags": ["inflation", "rates", "recession", "labor"],
        "description": "A central bank accepts a deep recession to break inflation. The curve "
        "inverts, unemployment rises, and the recovery is slow.",
        "narrative": "This is the hard-landing counterfactual to a soft landing: the model's "
        "Phillips curve, Okun's law and policy inertia all matter, and the pain is in the labour "
        "market rather than in a single quarter's GDP print.",
        "watch": ["policy rate", "unemployment", "core CPI", "10y-2y", "Consumer Staples"],
        "shocks": [
            _shock("US.policy_rate", 800, label="Volcker shock"),
            _shock("US.cpi_core_yoy", 3.0, shock_type="absolute_delta_bps", label="Entrenched inflation"),
            _shock("US.output_gap", -5.0, shock_type="absolute_delta_bps", label="Hard landing"),
            _shock("US.unemployment_rate", 4.0, shock_type="absolute_delta_bps", label="Labour-market pain"),
            _shock("US.hy_credit_spread_bps", 250, label="Credit stress"),
        ],
    },
    {
        "id": "stagflation",
        "name": "Stagflation",
        "category": "Hypothetical",
        "date": "now",
        "horizon_days": 60,
        "tags": ["inflation", "supply", "recession"],
        "description": "Oil doubles while growth stalls. The central bank is trapped between "
        "inflation and unemployment.",
        "narrative": "A supply shock with a weak demand backdrop: headline inflation rises, the "
        "output gap falls, and the policy rule cannot satisfy both sides of its mandate.",
        "watch": ["headline CPI", "output gap", "unemployment", "Energy", "pricing power"],
        "shocks": [
            _shock("markets.wti_crude_usd", 100, shock_type="percentage_change", label="Oil doubles"),
            _shock("US.cpi_core_yoy", 2.0, shock_type="absolute_delta_bps", label="Core pass-through"),
            _shock("US.output_gap", -3.0, shock_type="absolute_delta_bps", label="Growth stalls"),
            _shock("US.policy_rate", 150, label="Partial tightening"),
        ],
    },
    {
        "id": "dotcom_2000",
        "name": "Dot-com unwind (2000)",
        "category": "Historical",
        "date": "2000-03",
        "horizon_days": 75,
        "tags": ["equity", "valuation", "recession"],
        "description": "A valuation shock concentrated in Technology, with a slower demand hit "
        "and an easing cycle.",
        "narrative": "The model's sector valuation block carries the story: the Technology price "
        "index falls far more than the macro shock alone would imply, then the wealth and "
        "confidence channels feed back into activity.",
        "watch": ["Technology", "valuation gap", "output gap", "policy rate"],
        "shocks": [
            _shock("sectors.Technology.market_price_index", -40, shock_type="percentage_change", label="Tech de-rates"),
            _shock("sectors.Communication Services.market_price_index", -20, shock_type="percentage_change", label="Adjacent de-rating"),
            _shock("US.output_gap", -2.5, shock_type="absolute_delta_bps", label="Demand cools"),
            _shock("markets.vix_index", 25, label="Volatility rises"),
            _shock("US.policy_rate", -250, label="Easing cycle"),
        ],
    },
    {
        "id": "housing_credit",
        "name": "Housing and credit correction",
        "category": "Hypothetical",
        "date": "now",
        "horizon_days": 75,
        "tags": ["housing", "credit", "banks", "recession"],
        "description": "House prices and bank equities fall together, tightening lending and "
        "hitting construction and consumption.",
        "narrative": "A balance-sheet recession: the financial-conditions drag and the Real Estate "
        "sector do the work, while the central bank cuts but cannot immediately repair the "
        "credit channel.",
        "watch": ["Real Estate", "Financials", "HY spread", "output gap", "policy rate"],
        "shocks": [
            _shock("sectors.Real Estate.market_price_index", -30, shock_type="percentage_change", label="Housing correction"),
            _shock("sectors.Financials.market_price_index", -22, shock_type="percentage_change", label="Bank equity falls"),
            _shock("US.hy_credit_spread_bps", 550, label="Credit tightens"),
            _shock("markets.vix_index", 30, label="Volatility rises"),
            _shock("US.output_gap", -3.0, shock_type="absolute_delta_bps", label="Demand slows"),
            _shock("US.policy_rate", -150, label="Policy easing"),
        ],
    },
    {
        "id": "china_slowdown",
        "name": "China slowdown",
        "category": "Hypothetical",
        "date": "now",
        "horizon_days": 60,
        "tags": ["global", "commodities", "trade"],
        "description": "A global growth shock hits commodities and materials first, then the "
        "export-sensitive blocs.",
        "narrative": "The GLOBAL bloc and the Materials/Industrials sectors carry the transmission. "
        "Lower oil is a terms-of-trade gain for the US consumer and a loss for Canada.",
        "watch": ["GLOBAL output", "WTI", "Materials", "USD/CAD", "CA output"],
        "shocks": [
            _shock("GLOBAL.output_gap", -4.0, shock_type="absolute_delta_bps", label="Global demand falls"),
            _shock("markets.wti_crude_usd", -25, shock_type="percentage_change", label="Commodity demand falls"),
            _shock("sectors.Materials.market_price_index", -18, shock_type="percentage_change", label="Materials de-rate"),
            _shock("sectors.Industrials.market_price_index", -10, shock_type="percentage_change", label="Capex slows"),
            _shock("CA.output_gap", -2.0, shock_type="absolute_delta_bps", label="Canada exports weaken"),
        ],
    },
    {
        "id": "trade_war",
        "name": "Trade war",
        "category": "Hypothetical",
        "date": "now",
        "horizon_days": 60,
        "tags": ["trade", "inflation", "supply", "fx"],
        "description": "Tariffs raise import costs and slow global trade; the dollar and CAD "
        "diverge and supply-chain sectors feel it first.",
        "narrative": "A cost-push shock with a demand drag. The model shows the inflation/activity "
        "trade-off and why a small open economy with high import pass-through feels it more.",
        "watch": ["headline CPI", "USD/CAD", "Materials", "GLOBAL output", "CA CPI"],
        "shocks": [
            _shock("GLOBAL.output_gap", -3.0, shock_type="absolute_delta_bps", label="Trade volumes fall"),
            _shock("US.cpi_core_yoy", 1.2, shock_type="absolute_delta_bps", label="Tariff pass-through"),
            _shock("CA.cpi_core_yoy", 1.5, shock_type="absolute_delta_bps", label="Import costs rise"),
            _shock("markets.usd_cad", 6, shock_type="percentage_change", label="CAD weakens"),
            _shock("sectors.Materials.market_price_index", -12, shock_type="percentage_change", label="Cyclicals de-rate"),
        ],
    },
    {
        "id": "ai_boom",
        "name": "AI productivity boom",
        "category": "Hypothetical",
        "date": "now",
        "horizon_days": 90,
        "tags": ["technology", "productivity", "growth"],
        "description": "A demand-led technology boom: activity rises, tech equities lead, and "
        "inflation is initially contained by productivity.",
        "narrative": "This is deliberately optimistic and explicitly stylised: the model has no "
        "endogenous productivity block, so the scenario is a joint demand/valuation/supply "
        "experiment rather than a claim about AI's measured effect.",
        "watch": ["output gap", "Technology", "core CPI", "unemployment", "policy rate"],
        "shocks": [
            _shock("US.output_gap", 3.0, shock_type="absolute_delta_bps", label="Investment boom"),
            _shock("sectors.Technology.market_price_index", 30, shock_type="percentage_change", label="Tech re-rates"),
            _shock("US.cpi_core_yoy", -0.6, shock_type="absolute_delta_bps", label="Productivity offsets costs"),
            _shock("US.unemployment_rate", -0.5, shock_type="absolute_delta_bps", label="Labour demand rises"),
        ],
    },
    {
        "id": "soft_landing",
        "name": "Soft landing",
        "category": "Hypothetical",
        "date": "now",
        "horizon_days": 60,
        "tags": ["rates", "inflation", "goldilocks"],
        "description": "Inflation cools without a recession; the central bank eases gradually "
        "and credit stays calm.",
        "narrative": "The benign counterfactual. It is useful as a baseline: if a bearish "
        "scenario looks like this one, the shock did not transmit.",
        "watch": ["core CPI", "output gap", "HY spread", "policy rate", "regime"],
        "shocks": [
            _shock("US.cpi_core_yoy", -0.8, shock_type="absolute_delta_bps", label="Inflation cools"),
            _shock("US.policy_rate", -100, label="Gradual easing"),
            _shock("US.output_gap", 0.5, shock_type="absolute_delta_bps", label="Activity holds"),
            _shock("US.hy_credit_spread_bps", -60, label="Credit calm"),
        ],
    },
    {
        "id": "oil_embargo",
        "name": "Oil embargo",
        "category": "Historical",
        "date": "1973-10",
        "horizon_days": 75,
        "tags": ["energy", "inflation", "supply", "geopolitics"],
        "description": "A physical energy shock: oil triples, inflation broadens, and the "
        "energy sector is the only winner.",
        "narrative": "The input-output network is the point: Energy's cost shock propagates "
        "through every sector's margin while headline inflation spikes.",
        "watch": ["WTI", "headline CPI", "Energy", "Industrials", "output gap"],
        "shocks": [
            _shock("markets.wti_crude_usd", 180, shock_type="percentage_change", label="Oil triples"),
            _shock("US.cpi_core_yoy", 3.5, shock_type="absolute_delta_bps", label="Core pass-through"),
            _shock("US.output_gap", -3.5, shock_type="absolute_delta_bps", label="Real incomes fall"),
            _shock("sectors.Energy.market_price_index", 35, shock_type="percentage_change", label="Energy wins"),
            _shock("sectors.Industrials.market_price_index", -15, shock_type="percentage_change", label="Input costs bite"),
        ],
    },
    {
        "id": "liquidity_crisis",
        "name": "Liquidity crisis",
        "category": "Hypothetical",
        "date": "now",
        "horizon_days": 45,
        "tags": ["liquidity", "credit", "systemic", "vix"],
        "description": "A funding shock without a fundamental demand shock: liquidity and "
        "volatility move first, credit follows.",
        "narrative": "Tests the non-linear part of the model: the regime transition and the "
        "financial-conditions drag, not a slow IS-curve adjustment.",
        "watch": ["liquidity", "VIX", "HY spread", "regime", "Financials"],
        "shocks": [
            _shock("markets.systemic_liquidity_index", -0.7, shock_type="percentage_change", label="Funding dries up"),
            _shock("markets.vix_index", 40, label="Volatility spike"),
            _shock("US.hy_credit_spread_bps", 600, label="Credit risk reprices"),
            _shock("sectors.Financials.market_price_index", -18, shock_type="percentage_change", label="Banks under pressure"),
        ],
    },
    {
        "id": "canadian_housing",
        "name": "Canadian housing correction",
        "category": "Hypothetical",
        "date": "now",
        "horizon_days": 75,
        "tags": ["canada", "housing", "fx", "rates"],
        "description": "A Canadian housing and rate shock with a weaker loonie and a US "
        "spillover through trade and financial conditions.",
        "narrative": "The CA bloc has a higher import pass-through and a policy rule that reacts "
        "to the exchange rate; this scenario makes those choices visible.",
        "watch": ["CA output", "USD/CAD", "CA CPI", "Real Estate", "CA policy rate"],
        "shocks": [
            _shock("CA.policy_rate", 250, label="BoC hikes"),
            _shock("markets.usd_cad", 10, shock_type="percentage_change", label="CAD weakens"),
            _shock("CA.output_gap", -3.0, shock_type="absolute_delta_bps", label="Housing drag"),
            _shock("sectors.Real Estate.market_price_index", -22, shock_type="percentage_change", label="Housing correction"),
            _shock("CA.cpi_core_yoy", 1.0, shock_type="absolute_delta_bps", label="Import inflation"),
        ],
    },
    {
        "id": "climate_transition",
        "name": "Climate transition (carbon price)",
        "category": "Hypothetical",
        "date": "now",
        "horizon_days": 90,
        "tags": ["climate", "energy", "supply", "structural"],
        "description": "A carbon price rises and the energy mix shifts. Energy costs feed "
        "through the economy while transition investment supports activity.",
        "narrative": "The climate block is deliberately small: a carbon cost, a renewable share "
        "and transition investment. It is a scenario about relative prices and investment, not "
        "a climate IAM.",
        "watch": ["carbon price", "renewable share", "headline CPI", "Energy", "Utilities"],
        "shocks": [
            _shock("blocks.climate.GLOBAL.carbon_price", 150, label="Carbon price rises"),
            _shock("US.output_gap", -1.0, shock_type="absolute_delta_bps", label="Cost pressure"),
            _shock("sectors.Energy.market_price_index", -15, shock_type="percentage_change", label="Fossil de-rates"),
            _shock("sectors.Utilities.market_price_index", 12, shock_type="percentage_change", label="Transition capex"),
            _shock("blocks.firms.GLOBAL.small_margin", -3.0, label="Small firms squeezed"),
        ],
    },
)


def _validated() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for spec in SCENARIOS:
        bad = [s["target_variable"] for s in spec["shocks"] if resolve_target(s["target_variable"]) is None]
        if bad:
            # A library entry that cannot shock its target is a bug in the data, not a runtime
            # error for the page: drop the invalid shocks and state it on the card.
            spec = {**spec, "shocks": [s for s in spec["shocks"] if resolve_target(s["target_variable"]) is not None]}
            spec["warnings"] = [f"unknown target dropped: {t}" for t in bad]
        out.append(spec)
    return out


#: Subjective prior weights for the probability-weighted outlook. They sum to 1 and are a
#: communication device, not a forecast: a reader can see which episodes the page treats as
#: more likely and disagree with the weighting explicitly.
PRIOR_WEIGHTS: dict[str, float] = {
    "gfc_2008": 0.08,
    "covid_2020": 0.08,
    "inflation_2022": 0.09,
    "volcker_1980": 0.04,
    "stagflation": 0.07,
    "dotcom_2000": 0.06,
    "housing_credit": 0.07,
    "china_slowdown": 0.07,
    "trade_war": 0.07,
    "ai_boom": 0.06,
    "soft_landing": 0.10,
    "oil_embargo": 0.06,
    "liquidity_crisis": 0.04,
    "canadian_housing": 0.06,
    "climate_transition": 0.05,
}


def library() -> list[dict[str, Any]]:
    """Every scenario, with derived metadata the UI can render without parsing shocks."""
    items = _validated()
    return [
        {
            **spec,
            "probability": PRIOR_WEIGHTS.get(str(spec["id"]), 0.0),
            "shock_count": len(spec["shocks"]),
            "targets": sorted({s["target_variable"] for s in spec["shocks"]}),
        }
        for spec in items
    ]


def get(scenario_id: str) -> dict[str, Any] | None:
    for spec in library():
        if spec["id"] == scenario_id:
            return spec
    return None
