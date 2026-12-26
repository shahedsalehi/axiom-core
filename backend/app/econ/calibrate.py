"""Calibration: anchor the model to observed reality, or say that it could not.

This is the module that keeps the simulator honest, and it is the most important
Axiom-specific addition to the spec. A DSGE model with free initial conditions is a
plausible-looking fiction, and Axiom's cardinal rule is that the agent must never
present an invented number as an observation. So:

**Nothing here invents a value.** Every anchor is either taken from a real observation,
or left at an explicitly-labelled neutral default and recorded in
``Provenance.missing``. A caller reading the snapshot can always tell which fields are
anchored to data (`provenance.calibrated`, `provenance.as_of`) and which are the model's
neutral assumption.

**Observed inputs are fetched through Axiom's existing clients**, never a new one:
``data.fred`` for macro series (it already caches, and already degrades per-series
rather than raising) and the local bar cache for market prices. Anything that did need
the network would go via ``http_client`` to stay inside the audit seam.

**Observations are mapped onto the model's own vocabulary explicitly.** FRED gives CPI
as an index and the funds rate as a percent; the model wants year-over-year rates and a
policy rate. Each mapping is written out so a units error is a visible bug rather than a
subtle bias.

When the network is unavailable — which is the normal case in CI and on a plane — this
module still produces a usable, internally-consistent set of neutral anchors, and the
snapshot says `calibrated: false`. That is what lets the test suite run the full
simulator offline without any test having to mock a data source.
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timezone
from typing import Any

from .params import BLOCS, COHORTS, MODEL_VERSION, SECTORS, SECTOR_BEHAVIOR
from .schemas import Provenance, json_safe

#: Neutral, explicitly-labelled fallbacks. These are NOT predictions and are never
#: presented as observations — they exist so the simulator is usable offline, and every
#: one that gets used is listed in ``Provenance.missing``.
NEUTRAL_DEFAULTS: dict[str, dict[str, float]] = {
    "US": {
        "gdp_growth_yoy": 2.0,
        "output_gap": 0.0,
        "cpi_headline_yoy": 2.5,
        "cpi_core_yoy": 2.5,
        "unemployment_rate": 4.2,
        "wage_growth_yoy": 3.5,
        "policy_rate": 4.0,
        "ig_credit_spread_bps": 120.0,
        "hy_credit_spread_bps": 380.0,
        "consumer_sentiment_index": 70.0,
        "pmi_manufacturing": 50.0,
        "pmi_services": 50.0,
        "primary_deficit_pct_gdp": 6.0,
    },
    "CA": {
        "gdp_growth_yoy": 1.8,
        "output_gap": -0.2,
        "cpi_headline_yoy": 2.4,
        "cpi_core_yoy": 2.4,
        "unemployment_rate": 6.5,
        "wage_growth_yoy": 3.6,
        "policy_rate": 3.5,
        "ig_credit_spread_bps": 140.0,
        "hy_credit_spread_bps": 420.0,
        "consumer_sentiment_index": 65.0,
        "pmi_manufacturing": 49.5,
        "pmi_services": 50.0,
        "primary_deficit_pct_gdp": 2.0,
    },
    "GLOBAL": {
        "gdp_growth_yoy": 2.4,
        "output_gap": 0.0,
        "cpi_headline_yoy": 3.0,
        "cpi_core_yoy": 2.8,
        "unemployment_rate": 5.5,
        "wage_growth_yoy": 3.2,
        "policy_rate": 3.0,
        "ig_credit_spread_bps": 130.0,
        "hy_credit_spread_bps": 400.0,
        "consumer_sentiment_index": 68.0,
        "pmi_manufacturing": 50.0,
        "pmi_services": 50.5,
        "primary_deficit_pct_gdp": 4.0,
    },
}

#: Neutral market anchors. Observable in principle; used when the cache is empty.
NEUTRAL_MARKETS: dict[str, float] = {
    "wti_crude_usd": 75.0,
    "gold_oz_usd": 2400.0,
    "copper_ton_usd": 9000.0,
    "usd_cad": 1.36,
    "dxy_index": 104.0,
    "vix_index": 16.0,
    "systemic_liquidity_index": 1.0,
}

#: FRED series -> (bloc, model field). The mapping is the calibration contract.
FRED_TO_MODEL: dict[str, tuple[str, str]] = {
    "FEDFUNDS": ("US", "policy_rate"),
    "DGS10": ("US", "ten_year_yield"),
    "UNRATE": ("US", "unemployment_rate"),
    "BAMLH0A0HYM2": ("US", "hy_credit_spread_bps"),
    "BAMLC0A0CM": ("US", "ig_credit_spread_bps"),
    "UMCSENT": ("US", "consumer_sentiment_index"),
    "FYFSGDA188S": ("US", "primary_deficit_pct_gdp"),
}

#: Series whose value is reported in percentage points on FRED and stored in bps by the model.
_FRED_PCT_TO_BPS = frozenset({"BAMLH0A0HYM2", "BAMLC0A0CM"})

#: Bank of Canada Valet series -> CA bloc field.
BOC_TO_MODEL: dict[str, str] = {
    "V39079": "policy_rate",
    "BD.CDN.10YR.DQ.YLD": "ten_year_yield",
    "V41690973": "cpi_headline_yoy",
}

#: Series whose value is an index and must be converted to year-over-year before use.
YOY_SERIES: dict[str, tuple[str, str]] = {
    "CPIAUCSL": ("US", "cpi_headline_yoy"),
    "PCEPILFE": ("US", "cpi_core_yoy"),
}

#: Bar symbols used for the market block, if the local cache holds them.
MARKET_SYMBOLS: dict[str, str] = {
    "CL=F": "wti_crude_usd",
    "GC=F": "gold_oz_usd",
    "HG=F": "copper_ton_usd",
    "CAD=X": "usd_cad",
    "DX-Y.NYB": "dxy_index",
    "^VIX": "vix_index",
}


def _clamp(v: float, lo: float, hi: float) -> float:
    return float(min(max(v, lo), hi))


def fetch_boc_macro(*, timeout: float = 10.0) -> dict[str, float]:
    """Fetch latest Canadian macro observations from the Bank of Canada Valet API (keyless)."""
    from ..data import http_client

    out: dict[str, float] = {}
    for series_id, field in BOC_TO_MODEL.items():
        try:
            url = f"https://www.bankofcanada.ca/valet/observations/{series_id}/json?recent=1"
            resp = http_client.get(url, timeout=timeout)
            resp.raise_for_status()
            payload = resp.json() or {}
            obs = payload.get("observations") or []
            if not obs:
                continue
            latest = obs[-1]
            val_obj = latest.get(series_id)
            raw_v = val_obj.get("v") if isinstance(val_obj, dict) else val_obj
            if raw_v not in (None, ""):
                out[field] = float(raw_v)
        except Exception:  # noqa: BLE001 — fail soft per series
            continue
    return out


def calibrate(
    *,
    as_of: date | None = None,
    allow_network: bool = True,
    market: dict[str, float] | None = None,
    macro: dict[str, Any] | None = None,
    boc: dict[str, float] | None = None,
) -> tuple[dict[str, dict[str, float]], dict[str, float], Provenance]:
    """Build anchor values for the blocs and markets, with provenance.

    Returns ``(bloc_anchors, market_anchors, provenance)``.

    ``market`` and ``macro`` may be supplied directly (tests, replay, a scenario that
    pins its own starting point); otherwise they are fetched if ``allow_network`` is
    true and the fetch degrades per-series exactly as Axiom's clients already do.
    """
    sources: list[str] = []
    missing: list[str] = []
    notes: list[str] = []
    observation_dates: list[str] = []

    blocs: dict[str, dict[str, float]] = {
        b: dict(NEUTRAL_DEFAULTS[b]) for b in BLOCS
    }
    markets: dict[str, float] = dict(NEUTRAL_MARKETS)

    # ---- macro ----------------------------------------------------------- #
    if macro is None and allow_network:
        try:
            from ..data.fred import macro_snapshot

            macro = macro_snapshot()
            sources.append("fred")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"FRED unavailable: {exc}")
            macro = None
    if isinstance(macro, dict) and macro:
        as_of_str = str(macro.get("_as_of") or "")
        if as_of_str:
            observation_dates.append(as_of_str)
        for sid, (bloc, field) in FRED_TO_MODEL.items():
            entry = macro.get(sid)
            if isinstance(entry, dict) and entry.get("latest") is not None:
                val = float(entry["latest"])
                if sid in _FRED_PCT_TO_BPS and val < 30.0:
                    val *= 100.0
                if sid == "FYFSGDA188S":
                    val = abs(val)
                blocs[bloc][field] = val
        for sid, (bloc, field) in YOY_SERIES.items():
            entry = macro.get(sid)
            if isinstance(entry, dict) and entry.get("yoy") is not None:
                blocs[bloc][field] = float(entry["yoy"])
            elif isinstance(entry, dict):
                missing.append(f"{sid}.yoy")

    # ---- Canada (Bank of Canada Valet) ----------------------------------- #
    if boc is None and allow_network:
        try:
            boc = fetch_boc_macro()
        except Exception as exc:  # noqa: BLE001
            notes.append(f"BoC Valet unavailable: {exc}")
            boc = None
    if isinstance(boc, dict) and boc:
        applied_ca = False
        for field, raw_val in boc.items():
            if raw_val is None:
                continue
            if field in blocs["CA"] or field == "ten_year_yield":
                blocs["CA"][field] = float(raw_val)
                applied_ca = True
        if applied_ca:
            sources.append("boc-valet")

    # The 10Y observation becomes the curve's level anchor, not a bloc field.
    ten_year = blocs["US"].pop("ten_year_yield", None)
    blocs["CA"].pop("ten_year_yield", None)

    # ---- markets --------------------------------------------------------- #
    if market:
        for k, v in market.items():
            if k in markets and v is not None:
                markets[k] = float(v)
        sources.append("supplied")

    if not market and allow_network:
        fetched = _fetch_market_from_cache()
        if fetched:
            markets.update(fetched)
            sources.append("bar-cache")

    # ---- what is still at its default? ----------------------------------- #
    for b in BLOCS:
        defaults = NEUTRAL_DEFAULTS[b]
        for field, neutral in defaults.items():
            if abs(blocs[b].get(field, neutral) - neutral) < 1e-12:
                missing.append(f"{b}.{field}")
    for k, neutral in NEUTRAL_MARKETS.items():
        if abs(markets.get(k, neutral) - neutral) < 1e-12:
            missing.append(f"markets.{k}")

    # Derived anchors that need more than one observation are computed here rather than
    # invented: the output gap is inferred from unemployment via a simple Okun relation
    # (a real, if crude, mapping) so the gap is not simply zeroed.
    for b in BLOCS:
        unemp = blocs[b].get("unemployment_rate", 4.2)
        natural = 4.4 if b == "US" else (6.2 if b == "CA" else 5.2)
        gap = -0.5 * (unemp - natural)
        blocs[b]["output_gap"] = _clamp(gap, -8.0, 8.0)

    calibration_date = (as_of or date.today()).isoformat()
    age_days: float | None = None
    if observation_dates:
        parsed = _parse_date(observation_dates[0])
        if parsed:
            age_days = (datetime.now(timezone.utc).date() - parsed).days
            calibration_date = parsed.isoformat()

    calibrated = bool(sources) and len(missing) < len(BLOCS) * len(NEUTRAL_DEFAULTS["US"])
    if not calibrated:
        notes.append(
            "No live macro data; using explicitly-labelled neutral anchors. "
            "Simulated paths are internally consistent but not anchored to observations."
        )
    if ten_year is not None:
        notes.append(f"observed US 10Y {ten_year:.2f}% used as the curve level anchor")

    prov = Provenance(
        calibrated=calibrated,
        as_of=calibration_date,
        age_days=age_days,
        sources=sources,
        missing=sorted(set(missing)),
        notes=notes,
    )
    if ten_year is not None:
        # Not part of Provenance's schema, but the caller needs it to seed the curve.
        markets["_observed_ten_year"] = float(ten_year)
    return blocs, markets, prov


def _parse_date(text: str) -> date | None:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _fetch_market_from_cache() -> dict[str, float]:
    """Read the market block from Axiom's local bar cache.

    Best-effort and silent on failure: calibration must never be the reason a snapshot
    cannot be produced. Uses the same ``LocalCache`` the rest of the app reads, so no new
    data path is introduced.
    """
    out: dict[str, float] = {}
    try:
        from ..data.local_cache import LocalCache

        cache = LocalCache()
    except Exception:  # noqa: BLE001
        return out
    for symbol, field in MARKET_SYMBOLS.items():
        try:
            df = cache.load(symbol)
            if df is None or df.empty:
                continue
            close = float(df["close"].iloc[-1])
            if close > 0:
                out[field] = close
        except Exception:  # noqa: BLE001 - one bad symbol must not stop calibration
            continue
    if "copper_ton_usd" in out:
        # Copper is quoted in USD/lb on some feeds; the model's unit is USD/tonne.
        lb = out["copper_ton_usd"]
        if lb < 100:
            out["copper_ton_usd"] = lb * 2204.62
    return out


def sector_defaults() -> dict[str, dict[str, float]]:
    """Neutral starting fundamentals per sector, derived from the behaviour table.

    Margins start inversely related to labour share and leverage (a capital-light,
    high-pricing-power sector earns more), which keeps the initial state internally
    consistent instead of every sector starting at an arbitrary 18%.
    """
    out: dict[str, dict[str, float]] = {}
    for s in SECTORS:
        beh = SECTOR_BEHAVIOR[s]
        margin = 22.0 - 14.0 * beh.labor_share - 12.0 * beh.leverage + 6.0 * beh.pricing_power
        out[s] = {
            "ebitda_margin_ttm": _clamp(margin, 4.0, 45.0),
            "capacity_utilization": 80.0,
            "inventory_to_sales_ratio": 1.35,
            "input_cost_pressure_index": 1.0,
            "forward_eps_growth_est": 4.0,
            "market_price_index": 100.0,
        }
    return out


def cohort_defaults() -> dict[str, dict[str, float]]:
    return {
        c.name: {
            "population_share": c.population_share,
            "income_share": c.income_share,
            "mpc": c.mpc,
            "excess_savings_months": c.excess_savings,
            "delinquency_rate": c.delinquency_rate,
        }
        for c in COHORTS
    }


#: How long a fetched calibration is considered fresh. Macro anchors move on monthly
#: releases, so six hours is conservative; the point is only to bound how often the
#: 75-second FRED fetch is paid.
CALIBRATION_TTL_HOURS = 6.0


def calibrate_cached(
    *,
    max_age_hours: float = CALIBRATION_TTL_HOURS,
    allow_network: bool = False,
    force: bool = False,
) -> tuple[dict[str, dict[str, float]], dict[str, float], Provenance, str]:
    """Calibration anchors, served from a durable cache.

    Returns ``(bloc_anchors, market_anchors, provenance, source)`` where ``source`` is
    ``"cache"``, ``"cache-stale"``, ``"network"`` or ``"neutral"``.

    **Why the network is off by default.** ``fred.macro_snapshot()`` takes 75 seconds and
    caches nothing. An agent tool call that blocks for 75s is unusable, and it blocks
    inside a research loop where the model may call it repeatedly. Real anchors are worth
    having, but they must be fetched *ahead of* the call, not during it — so a tool reads
    the cache and something with time to spare refreshes it.

    ``allow_network=True`` is the explicit opt-in for that refresh. It still prefers a
    fresh cache entry, so a repeated refresh inside the TTL costs nothing.
    """
    key = _cache_key()
    now = time.time()

    if not force:
        cached = _cache_read(key)
        if cached is not None:
            age_hours = (now - cached["fetched_at"]) / 3600.0
            if age_hours <= max_age_hours:
                return (
                    cached["bloc_anchors"],
                    cached["market_anchors"],
                    cached["provenance"],
                    "cache",
                )
            if not allow_network:
                # Stale-but-real beats fresh-but-invented: serve it and say how old it is.
                # Provenance is frozen: copy-with-update rather than mutate.
                prov = cached["provenance"].model_copy(
                    update={
                        "notes": list(cached["provenance"].notes)
                        + [
                            f"anchors are {age_hours:.1f}h old, beyond the "
                            f"{max_age_hours:.0f}h preference window; no refresh was "
                            "permitted, so these are served as-is rather than replaced "
                            "with invented values"
                        ]
                    }
                )
                return (
                    cached["bloc_anchors"],
                    cached["market_anchors"],
                    prov,
                    "cache-stale",
                )

    if not allow_network:
        bloc, market, prov = calibrate(allow_network=False)
        return bloc, market, prov, "neutral"

    bloc, market, prov = calibrate(allow_network=True)
    _cache_write(key, bloc, market, prov)
    return bloc, market, prov, "network"


def _cache_key() -> str:
    """Fingerprint of *what we are asking for*.

    Derived from the model version and the requested series rather than being a fixed
    string, so changing the request cannot silently serve an answer to the old one.
    """
    import hashlib

    material = "|".join(
        [MODEL_VERSION]
        + sorted(FRED_TO_MODEL)
        + sorted(YOY_SERIES)
        + sorted(MARKET_SYMBOLS)
        + sorted(NEUTRAL_DEFAULTS)
    )
    return "cal-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _cache_read(key: str) -> dict[str, Any] | None:
    """Read the cache. Degrades to ``None`` on any storage problem."""
    try:
        from ..core import db

        with db.connect(None) as conn:
            row = conn.execute(
                "SELECT * FROM econ_calibration_cache WHERE cache_key = :k", {"k": key}
            ).fetchone()
    except Exception:  # noqa: BLE001 - a missing cache is normal, not an error
        return None
    if not row:
        return None
    try:
        row = dict(row)
        prov_data = json.loads(row.get("provenance") or "{}")
        return {
            "fetched_at": float(row.get("fetched_at") or 0.0),
            "bloc_anchors": json.loads(row.get("bloc_anchors") or "{}"),
            "market_anchors": json.loads(row.get("market_anchors") or "{}"),
            "provenance": Provenance(
                calibrated=bool(row.get("calibrated")),
                as_of=prov_data.get("as_of") or row.get("as_of") or "",
                sources=prov_data.get("sources") or [],
                missing=prov_data.get("missing") or [],
                notes=prov_data.get("notes") or [],
                age_days=prov_data.get("age_days"),
            ),
        }
    except Exception:  # noqa: BLE001 - a corrupt row must not break the tool
        return None


def _cache_write(
    key: str,
    bloc_anchors: dict[str, dict[str, float]],
    market_anchors: dict[str, float],
    prov: Provenance,
) -> None:
    """Persist a freshly fetched calibration. Fail-soft, like every other cache."""
    try:
        from ..core import db

        with db.connect(None) as conn:
            conn.execute(
                """
                INSERT INTO econ_calibration_cache (
                    cache_key, fetched_at, as_of, calibrated, bloc_anchors,
                    market_anchors, provenance, sources, missing
                ) VALUES (
                    :key, :fetched_at, :as_of, :calibrated, :bloc, :market, :prov,
                    :sources, :missing
                )
                ON CONFLICT(cache_key) DO UPDATE SET
                    fetched_at = excluded.fetched_at,
                    as_of = excluded.as_of,
                    calibrated = excluded.calibrated,
                    bloc_anchors = excluded.bloc_anchors,
                    market_anchors = excluded.market_anchors,
                    provenance = excluded.provenance,
                    sources = excluded.sources,
                    missing = excluded.missing
                """,
                {
                    "key": key,
                    "fetched_at": time.time(),
                    "as_of": prov.as_of or "",
                    "calibrated": 1 if prov.calibrated else 0,
                    "bloc": json.dumps(json_safe(bloc_anchors)),
                    "market": json.dumps(json_safe(market_anchors)),
                    "prov": json.dumps(
                        {
                            "as_of": prov.as_of,
                            "sources": list(prov.sources),
                            "missing": list(prov.missing),
                            "notes": list(prov.notes),
                            "age_days": prov.age_days,
                        }
                    ),
                    "sources": json.dumps(list(prov.sources)),
                    "missing": json.dumps(list(prov.missing)),
                },
            )
    except Exception:  # noqa: BLE001 - a cache write is never worth failing a run
        pass


def calibration_age_hours(prov: Provenance) -> float | None:
    """Age of the calibration in hours, for a freshness gate in the UI/tools."""
    if prov.age_days is None:
        return None
    return float(prov.age_days) * 24.0


__all__ = [
    "FRED_TO_MODEL",
    "MARKET_SYMBOLS",
    "NEUTRAL_DEFAULTS",
    "NEUTRAL_MARKETS",
    "YOY_SERIES",
    "calibrate",
    "calibration_age_hours",
    "cohort_defaults",
    "sector_defaults",
]
