"""The economic simulator's daily briefing: anomaly detection, narrative, storage.

Two halves, deliberately separated:

**The anomaly detector is deterministic and needs no model.** It reads a
``DailyEconomySnapshot`` and returns ranked, typed findings. That matters for three
reasons: it always works (no API key, no network, no latency), it is unit-testable
without mocking a provider, and the same findings are then handed *to* the narrator as
its evidence — so the prose is anchored to something specific rather than being a model's
impression of a table of numbers. A briefing the LLM wrote from scratch would be
unreproducible and unauditable; a briefing that narrates a fixed finding list is neither.

**The narrator uses the prompt registry**, like every other prompt in Axiom, so the body
is editable at ``/prompts`` (id ``econ.daily_briefing``) and each stored briefing records
the ``prompt_id`` and ``prompt_version`` that produced it. That is what makes a briefing
auditable rather than anonymous prose.

If no model is configured, or the call fails, the deterministic summary is returned
instead. A briefing that degrades is far better than a briefing that raises, and these
run inside the morning pipeline.
"""

from __future__ import annotations

import json
import logging
import math
import threading
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .schemas import DailyEconomySnapshot, DailyMacroBriefing, json_safe

log = logging.getLogger("axiom.econ.brief")

#: Cache for the injected economy block, keyed by (sim date, finding count). The block is
#: deterministic and changes at most daily, and it is asked for by the morning brief, the
#: weekly brief, the debate and the research loop within one session — so building it once
#: per (day, size) is faster *and* guarantees every caller sees byte-identical text.
_BLOCK_CACHE: dict[tuple[Any, int], str] = {}
_BLOCK_LOCK = threading.Lock()

#: The registry id for the narrator prompt.
PROMPT_ID = "econ.daily_briefing"

#: Severities, ordered. `critical` means the regime itself is in question.
SEVERITY_ORDER = {"critical": 3, "warning": 2, "info": 1}


@dataclass
class Finding:
    """One detected anomaly, in the shape the narrator needs to write about it."""

    kind: str
    severity: str
    subject: str
    message: str
    value: float | None = None
    score: float = 0.0
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "subject": self.subject,
            "message": self.message,
            "value": None if self.value is None else round(float(self.value), 4),
            "score": round(float(self.score), 4),
            "evidence": json_safe(self.evidence),
        }


# --------------------------------------------------------------------------- #
# Anomaly detection
# --------------------------------------------------------------------------- #


def detect_anomalies(
    snap: DailyEconomySnapshot,
    *,
    previous: DailyEconomySnapshot | None = None,
    steps: int = 1,
    max_findings: int = 12,
) -> list[Finding]:
    """Ranked economic findings from one state, optionally against a previous one.

    Thresholds are chosen to be *notable* rather than merely non-zero: a detector that
    flags a 2bp spread move trains the reader to ignore it, and then misses the crisis.
    Every finding carries the number it was derived from so a reader can disagree with
    the threshold rather than having to trust it.
    """
    findings: list[Finding] = []
    us = snap.macro_blocs.get("US")
    ca = snap.macro_blocs.get("CA")

    # ---- regime instability ---------------------------------------------- #
    conf = snap.regime_confidence
    if conf < 0.35:
        findings.append(
            Finding(
                kind="regime_uncertainty",
                severity="critical" if conf < 0.22 else "warning",
                subject=snap.current_regime,
                message=(
                    f"Regime conviction is only {conf:.0%}: the model cannot separate "
                    f"{snap.current_regime} from its alternatives, so regime-conditional "
                    "positioning is not well supported right now."
                ),
                value=conf,
                score=(1.0 - conf) * 3.0,
            )
        )
    spread = sorted(snap.regime_probabilities.values(), reverse=True)
    if len(spread) >= 2 and spread[0] - spread[1] < 0.10:
        findings.append(
            Finding(
                kind="regime_near_tie",
                severity="warning",
                subject="regime probabilities",
                message=(
                    f"The top two regimes are separated by only "
                    f"{(spread[0] - spread[1]):.0%}, which is inside the model's own "
                    "switching margin -- treat this as a transition, not a state."
                ),
                value=spread[0] - spread[1],
                score=(0.10 - (spread[0] - spread[1])) * 8.0,
            )
        )

    # ---- curve ----------------------------------------------------------- #
    if us is not None:
        curve = us.yield_curve
        s_2y = curve.spread_10y_2y
        if curve.inverted:
            findings.append(
                Finding(
                    kind="curve_inversion",
                    severity="critical" if s_2y < -0.75 else "warning",
                    subject="US 10y-2y",
                    message=(
                        f"The US curve is inverted at {s_2y:+.2f}pp (10y-2y). In this "
                        "model inversion is driven by the Taylor-implied rate sitting "
                        "well below the actual policy rate, i.e. policy is restrictive "
                        "relative to what the economy needs."
                    ),
                    value=s_2y,
                    score=abs(s_2y) * 2.0,
                )
            )
        elif s_2y > 1.75:
            findings.append(
                Finding(
                    kind="curve_steepness",
                    severity="info",
                    subject="US 10y-2y",
                    message=(
                        f"The US curve is unusually steep at {s_2y:+.2f}pp, which the "
                        "model reads as an easing path being priced against a still-"
                        "positive output gap."
                    ),
                    value=s_2y,
                    score=s_2y,
                )
            )

    # ---- credit ---------------------------------------------------------- #
    if us is not None:
        hy = us.hy_credit_spread_bps
        if hy >= 700:
            findings.append(
                Finding(
                    kind="credit_stress",
                    severity="critical" if hy >= 950 else "warning",
                    subject="US HY spread",
                    message=(
                        f"US high-yield spreads are at {hy:.0f}bp, in blow-out "
                        "territory. Credit is the model's fastest-moving stress channel, "
                        "so this will dominate every scenario from here."
                    ),
                    value=hy,
                    score=hy / 250.0,
                )
            )
        elif hy <= 260:
            findings.append(
                Finding(
                    kind="credit_complacency",
                    severity="info",
                    subject="US HY spread",
                    message=(
                        f"US high-yield spreads are tight at {hy:.0f}bp, which leaves "
                        "little cushion: the model has more room to widen than to tighten."
                    ),
                    value=hy,
                    score=(300.0 - hy) / 100.0,
                )
            )

    # ---- sector valuation dispersion ------------------------------------- #
    ranked = sorted(snap.sectors.items(), key=lambda kv: -kv[1].valuation_gap_pct)
    if ranked:
        richest, rich_gap = ranked[0][0], ranked[0][1].valuation_gap_pct
        cheapest, cheap_gap = ranked[-1][0], ranked[-1][1].valuation_gap_pct
        dispersion = rich_gap - cheap_gap
        if rich_gap > 8.0:
            findings.append(
                Finding(
                    kind="sector_rich",
                    severity="warning" if rich_gap > 15.0 else "info",
                    subject=richest,
                    message=(
                        f"{richest} screens {rich_gap:+.1f}% rich against the model's own "
                        f"fair value (a {rich_gap - cheap_gap:.1f}pp spread to the "
                        f"cheapest, {cheapest})."
                    ),
                    value=rich_gap,
                    score=rich_gap,
                    evidence={"cheapest_sector": cheapest, "cheapest_gap_pct": cheap_gap},
                )
            )
        if cheap_gap < -8.0:
            findings.append(
                Finding(
                    kind="sector_cheap",
                    severity="warning" if cheap_gap < -15.0 else "info",
                    subject=cheapest,
                    message=(
                        f"{cheapest} screens {cheap_gap:+.1f}% cheap against the model's "
                        "fair value."
                    ),
                    value=cheap_gap,
                    score=abs(cheap_gap),
                )
            )
        if dispersion > 25.0:
            findings.append(
                Finding(
                    kind="valuation_dispersion",
                    severity="info",
                    subject="cross-sector",
                    message=(
                        f"Cross-sector valuation dispersion is wide at {dispersion:.1f}pp "
                        f"({richest} to {cheapest}), which the model reads as a "
                        "sector-selection environment rather than a beta one."
                    ),
                    value=dispersion,
                    score=dispersion / 10.0,
                )
            )

    # ---- sector margin / price divergence -------------------------------- #
    for name, sec in snap.sectors.items():
        if sec.ebitda_margin_ttm < 6.0:
            findings.append(
                Finding(
                    kind="margin_compression",
                    severity="warning",
                    subject=name,
                    message=(
                        f"{name} EBITDA margin is down to {sec.ebitda_margin_ttm:.1f}%, "
                        "where cost pass-through can no longer absorb further input "
                        "inflation."
                    ),
                    value=sec.ebitda_margin_ttm,
                    score=(6.0 - sec.ebitda_margin_ttm) * 2.0,
                )
            )
        if sec.debt_service_coverage_ratio < 2.0:
            findings.append(
                Finding(
                    kind="leverage_stress",
                    severity="critical" if sec.debt_service_coverage_ratio < 1.2 else "warning",
                    subject=name,
                    message=(
                        f"{name} interest coverage has fallen to "
                        f"{sec.debt_service_coverage_ratio:.1f}x, so refinancing risk is "
                        "now a first-order driver rather than a footnote."
                    ),
                    value=sec.debt_service_coverage_ratio,
                    score=(2.0 - sec.debt_service_coverage_ratio) * 4.0,
                )
            )

    # ---- real vs nominal rate -------------------------------------------- #
    if us is not None:
        real = us.policy_rate - us.cpi_core_yoy
        neutral_real = us.policy_rate * 0.0 + 2.0  # the model's long-run real neutral
        gap = real - neutral_real
        if abs(gap) > 2.0:
            restrictive = gap > 0
            findings.append(
                Finding(
                    kind="policy_stance",
                    severity="warning",
                    subject="US real policy rate",
                    message=(
                        f"The US real policy rate is {real:+.2f}%, {abs(gap):.1f}pp "
                        f"{'above' if restrictive else 'below'} neutral. The model treats "
                        f"this as {'restrictive' if restrictive else 'accommodative'}, and "
                        "it is the single largest driver of the output gap over the next "
                        "20 days."
                    ),
                    value=gap,
                    score=abs(gap) * 1.5,
                )
            )

    # ---- FX --------------------------------------------------------------- #
    if ca is not None:
        if ca.cpi_core_yoy - (us.cpi_core_yoy if us else 2.0) > 1.0:
            findings.append(
                Finding(
                    kind="inflation_divergence",
                    severity="info",
                    subject="CA vs US",
                    message=(
                        f"Canadian core inflation is {ca.cpi_core_yoy - us.cpi_core_yoy:+.1f}pp "
                        "versus the US, which the model feeds back into the policy "
                        "differential and therefore USD/CAD."
                    ),
                    value=ca.cpi_core_yoy - us.cpi_core_yoy,
                    score=abs(ca.cpi_core_yoy - us.cpi_core_yoy),
                )
            )

    # ---- change versus a previous state ---------------------------------- #
    if previous is not None:
        findings.extend(_change_findings(previous, snap, steps=steps))

    findings.sort(key=lambda f: (-SEVERITY_ORDER.get(f.severity, 0), -f.score))
    return findings[:max_findings]


def _change_findings(
    previous: DailyEconomySnapshot, snap: DailyEconomySnapshot, *, steps: int = 1
) -> list[Finding]:
    """Moves between two observed states, big enough to be worth naming.

    ``steps`` is how many simulated days separate the two states. It matters for honesty:
    the first version hardcoded "in one day", so a cumulative move over a month was
    reported as a single-day change — overstating the velocity by an order of magnitude,
    which for a credit-velocity signal is precisely the number that matters.
    """
    out: list[Finding] = []
    window = "in one day" if steps <= 1 else f"over {steps} days"
    pu, cu = previous.macro_blocs.get("US"), snap.macro_blocs.get("US")
    if pu is not None and cu is not None:
        d_hy = cu.hy_credit_spread_bps - pu.hy_credit_spread_bps
        # The threshold scales with the window: 25bp is notable in a day, but over a
        # month it is noise, and flagging it would train the reader to ignore the signal.
        hy_threshold = 25.0 * math.sqrt(max(steps, 1))
        if abs(d_hy) >= hy_threshold:
            out.append(
                Finding(
                    kind="credit_velocity",
                    severity="critical" if abs(d_hy) >= hy_threshold * 3 else "warning",
                    subject="US HY spread",
                    message=(
                        f"US high-yield spreads moved {d_hy:+.0f}bp {window}. The model "
                        "treats credit *velocity*, not its level, as the leading signal — "
                        "it is the fastest-moving variable in the system."
                    ),
                    value=d_hy,
                    score=abs(d_hy) / (hy_threshold / 2.5),
                    evidence={"steps": steps, "threshold_bp": round(hy_threshold, 1)},
                )
            )
        d_rate = cu.policy_rate - pu.policy_rate
        rate_threshold = 0.20 * math.sqrt(max(steps, 1))
        if abs(d_rate) >= rate_threshold:
            out.append(
                Finding(
                    kind="policy_move",
                    severity="warning",
                    subject="US policy rate",
                    message=(
                        f"The US policy rate moved {d_rate * 100:+.0f}bp {window}. The "
                        "model's rule smooths, so a move this size means the implied rate "
                        "moved considerably further."
                    ),
                    value=d_rate,
                    score=abs(d_rate) / max(rate_threshold, 1e-6) * 2.0,
                    evidence={"steps": steps, "threshold_pp": round(rate_threshold, 3)},
                )
            )
    pm, cm = previous.markets, snap.markets
    d_wti = (cm.wti_crude_usd / max(pm.wti_crude_usd, 1e-9) - 1.0) * 100.0
    wti_threshold = 4.0 * math.sqrt(max(steps, 1))
    if abs(d_wti) >= wti_threshold:
        out.append(
            Finding(
                kind="commodity_move",
                severity="warning" if abs(d_wti) >= wti_threshold * 2 else "info",
                subject="WTI",
                message=(
                    f"WTI moved {d_wti:+.1f}% {window}, which feeds headline inflation and, "
                    "through the input-output matrix, every sector's cost base."
                ),
                value=d_wti,
                score=abs(d_wti) / max(wti_threshold, 1e-6) * 2.0,
                evidence={"steps": steps, "threshold_pct": round(wti_threshold, 2)},
            )
        )
    return out


# --------------------------------------------------------------------------- #
# The narrator
# --------------------------------------------------------------------------- #


def _deterministic_briefing(
    snap: DailyEconomySnapshot, findings: list[Finding]
) -> DailyMacroBriefing:
    """A briefing built only from the findings, with no model involved.

    This is the fallback when no provider is configured, and the structure it produces is
    also the contract the narrator fills: the same fields, the same evidence. That keeps
    the two paths interchangeable for every consumer downstream.
    """
    top = findings[:3]
    if top:
        drivers = [f.subject for f in top]
        headline = f"{snap.current_regime}: {top[0].message.split('.')[0]}"
    else:
        drivers = ["no threshold breached"]
        headline = f"{snap.current_regime}: no material anomaly detected"

    us = snap.macro_blocs.get("US")
    summary_lines = [
        f"**Regime:** {snap.current_regime} "
        f"(conviction {snap.regime_confidence:.0%}).",
    ]
    if us is not None:
        summary_lines.append(
            f"**US:** policy {us.policy_rate:.2f}%, core inflation "
            f"{us.cpi_core_yoy:.2f}%, output gap {us.output_gap:+.2f}%, HY "
            f"{us.hy_credit_spread_bps:.0f}bp, 10y-2y "
            f"{us.yield_curve.spread_10y_2y:+.2f}pp."
        )
    if findings:
        summary_lines.append("")
        summary_lines.append("**Findings, most material first:**")
        for f in findings[:8]:
            summary_lines.append(f"- *{f.severity}* — {f.message}")
    else:
        summary_lines.append(
            "No finding crossed its threshold. That is itself informative: the model sees "
            "no dislocation to act on, and the honest response is to wait."
        )

    ranked = sorted(snap.sectors.items(), key=lambda kv: -kv[1].valuation_gap_pct)
    winners = {s: "rich vs model" for s, v in ranked[:3] if v.valuation_gap_pct > 2.0}
    losers = {s: "cheap vs model" for s, v in ranked[-3:] if v.valuation_gap_pct < -2.0}

    return DailyMacroBriefing(
        sim_date=snap.sim_date,
        headline_title=headline[:200],
        executive_summary_md="\n".join(summary_lines),
        dominant_regime_narrative=(
            f"The simulator places the economy in {snap.current_regime} with "
            f"{snap.regime_confidence:.0%} conviction. Probabilities: "
            + ", ".join(f"{k} {v:.0%}" for k, v in sorted(snap.regime_probabilities.items()))
            + ". This is a model classification, not an observation."
        ),
        top_3_macro_drivers=drivers,
        sector_winners_and_losers={**winners, **losers},
        cross_asset_divergences_flagged=[f.message for f in findings if f.kind.startswith("valuation")][:3],
        suggested_sandbox_experiments=_suggested_experiments(findings),
        conviction_score_macro_clarity=round(float(snap.regime_confidence), 4),
        evidence={
            "epistemic": "simulated",
            "finding_count": len(findings),
            "findings": [f.to_dict() for f in findings],
            "note": "deterministic: generated without a language model",
        },
        prompt_id=PROMPT_ID,
        prompt_version=0,
    )


def _suggested_experiments(findings: list[Finding]) -> list[str]:
    """Concrete scenarios implied by the findings.

    Bounded to three: a list of ten suggestions is a list nobody runs, and each of these
    is directly executable through ``fork_and_run_scenario``.
    """
    out: list[str] = []
    kinds = {f.kind for f in findings}
    if "credit_stress" in kinds or "credit_velocity" in kinds:
        out.append("another +150bp on US HY spreads, 20 days, to see if the regime flips")
    if "curve_inversion" in kinds or "policy_stance" in kinds:
        out.append("-100bp on the US policy rate, 20 days, to price the easing path")
    if "commodity_move" in kinds:
        out.append("+20% on WTI crude, 20 days, and check which sectors absorb it")
    if "sector_rich" in kinds:
        rich = next((f.subject for f in findings if f.kind == "sector_rich"), "")
        if rich:
            out.append(f"a 10% drawdown in {rich} to test the book's concentration")
    if not out:
        out.append("a +100bp hawkish shock as a neutral stress probe; nothing is flagged")
    return out[:3]


def narrate(
    snap: DailyEconomySnapshot,
    findings: list[Finding],
    *,
    client: Any | None = None,
) -> DailyMacroBriefing:
    """Produce a briefing, using the registry prompt if a model is available.

    Never raises: on any failure it returns the deterministic briefing, because this runs
    inside the morning pipeline and a missing narrative must not cost the user their brief.
    """
    fallback = _deterministic_briefing(snap, findings)
    if client is None:
        return fallback

    try:
        # These live in app.agent, not here: the briefing is produced by the agent layer,
        # so the imports go up and across. A `.llm` here resolved to `app.econ.llm`, which
        # does not exist — and because this block is inside a try/except (correctly, so a
        # briefing never fails the pipeline) the ImportError was SWALLOWED and narration
        # silently never ran at all. A test asserting the model's reply is actually used
        # is what caught it; every other assertion passed on the deterministic fallback.
        from ..agent.llm import call
        from ..agent.prompts import active_body, prompt_registry

        # NARRATOR_SYSTEM is a module-level constant defined below; referencing it here
        # resolves at call time, which is correct. `agent.brief` holds a *different*
        # constant (PARSE_SYSTEM): importing that one raised inside this try/except and
        # silently disabled narration -- the same swallowed-failure shape as the `.llm`
        # bug above, and the reason the test asserts the model's reply is really used.
        registry = prompt_registry()
        tmpl = registry.get(PROMPT_ID)
        version = int(getattr(tmpl, "version", 0) or 0) if tmpl is not None else 0
        body = active_body(
            PROMPT_ID,
            fallback=NARRATOR_SYSTEM,
            regime=snap.current_regime,
            regime_confidence=f"{snap.regime_confidence:.0%}",
            state_json=json.dumps(snap.to_prompt_dict(), indent=1, default=str)[:12000],
            findings_json=json.dumps([f.to_dict() for f in findings], indent=1, default=str)[:6000],
            suggested_experiments=json.dumps(_suggested_experiments(findings)),
        )
        if not body:
            return fallback

        resp = call(
            client,
            [{"role": "system", "content": body}],
            role="econ_briefing",
            prompt_id=PROMPT_ID,
            prompt_version=int(version or 0),
        )
        text = _extract_text(resp)
        if not text:
            return fallback

        parsed = _parse_narrative(text)
        if not parsed.get("headline_title"):
            # Prose with no usable JSON is not a briefing. Marking it "narrated" would
            # claim the model produced something it did not, and the deterministic text
            # would be mislabelled as its output.
            return fallback
        return DailyMacroBriefing(
            sim_date=snap.sim_date,
            headline_title=str(parsed.get("headline_title") or fallback.headline_title)[:200],
            executive_summary_md=str(parsed.get("executive_summary_md") or fallback.executive_summary_md),
            dominant_regime_narrative=str(
                parsed.get("dominant_regime_narrative") or fallback.dominant_regime_narrative
            ),
            top_3_macro_drivers=list(parsed.get("top_3_macro_drivers") or fallback.top_3_macro_drivers)[:5],
            sector_winners_and_losers=dict(
                parsed.get("sector_winners_and_losers") or fallback.sector_winners_and_losers
            ),
            cross_asset_divergences_flagged=list(
                parsed.get("cross_asset_divergences_flagged")
                or fallback.cross_asset_divergences_flagged
            )[:6],
            suggested_sandbox_experiments=list(
                parsed.get("suggested_sandbox_experiments") or fallback.suggested_sandbox_experiments
            )[:5],
            conviction_score_macro_clarity=float(snap.regime_confidence),
            evidence={
                "epistemic": "simulated",
                "finding_count": len(findings),
                "findings": [f.to_dict() for f in findings],
                "note": "narrated from the deterministic findings above",
            },
            prompt_id=PROMPT_ID,
            prompt_version=int(version or 0),
        )
    except Exception as exc:  # noqa: BLE001 - a briefing must never fail the pipeline
        log.warning("econ: narration failed, using the deterministic briefing: %s", exc)
        return fallback


def _extract_text(resp: Any) -> str:
    if not isinstance(resp, dict):
        return ""
    for key in ("content", "text", "message"):
        val = resp.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict) and isinstance(val.get("content"), str):
            return val["content"].strip()
    choices = resp.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            return msg["content"].strip()
    return ""


def _parse_narrative(text: str) -> dict[str, Any]:
    """Pull the JSON block out of the model's reply, tolerating prose around it."""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        parsed = json.loads(text[start : end + 1])
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #


def build_briefing(
    snap: DailyEconomySnapshot,
    *,
    previous: DailyEconomySnapshot | None = None,
    steps: int = 1,
    client: Any | None = None,
    use_llm: bool = True,
) -> DailyMacroBriefing:
    """Detect, narrate and return. The one entry point callers should use."""
    findings = detect_anomalies(snap, previous=previous, steps=steps)
    if not use_llm:
        return _deterministic_briefing(snap, findings)
    return narrate(snap, findings, client=client)


def generate_and_store(
    snap: DailyEconomySnapshot,
    *,
    previous: DailyEconomySnapshot | None = None,
    steps: int = 1,
    client: Any | None = None,
    use_llm: bool = True,
) -> tuple[DailyMacroBriefing, str]:
    """Build a briefing and persist it. Returns ``(briefing, briefing_id)``.

    Storage is fail-soft and the id is empty when it fails, so a caller can tell the
    difference between "stored" and "generated but not recorded" instead of assuming.
    """
    briefing = build_briefing(snap, previous=previous, steps=steps, client=client, use_llm=use_llm)
    briefing_id = ""
    try:
        from .store import current_store

        store = current_store()
        if store is not None:
            briefing_id = store.save_briefing(
                briefing, snapshot_id=snap.snapshot_id, regime=snap.current_regime
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("econ: could not store the briefing: %s", exc)
    return briefing, briefing_id


def macro_block(
    *,
    max_findings: int = 5,
    sim_date: date | None = None,
    use_cache: bool = True,
) -> str:
    """A compact economy block for prompt injection, from anywhere in the app.

    The single entry point for "give me the simulator's state as text a model can read",
    so the morning brief, the weekly brief, the debate and the research loop all inject the
    *same* block rather than four call sites each building a slightly different summary
    that then drifts apart.

    Three guarantees, each because the alternative broke something:

    * **No network.** Calibration comes from the cache. An uncached FRED fetch is 75
      seconds, and every one of these call sites runs inside a user-facing pipeline with
      its own time budget — the morning snapshot has a hard timeout, so an optional extra
      section could serve the user a stale brief.
    * **No model call.** The text is deterministic, so it cannot fail on a missing API key
      or a provider outage.
    * **Never raises.** Returns ``""`` on any failure. A caller that gets ``""`` omits its
      section; it does not produce a broken prompt.
    """
    global _BLOCK_CACHE
    key = (sim_date or date.today(), max_findings)
    if use_cache:
        with _BLOCK_LOCK:
            hit = _BLOCK_CACHE.get(key)
        if hit is not None:
            return hit
    try:
        from .calibrate import calibrate_cached
        from .orchestrator import initial_state, to_snapshot

        bloc, market, prov, _source = calibrate_cached(allow_network=False)
        snap = to_snapshot(
            initial_state(
                sim_date=sim_date or date.today(),
                bloc_anchors=bloc,
                market_anchors=market,
                provenance=prov,
            )
        )
        text = prompt_block(snap, max_findings=max_findings)
    except Exception as exc:  # noqa: BLE001 - an extra section is never worth an exception
        log.warning("econ: could not build the macro block: %s", exc)
        return ""
    if use_cache:
        with _BLOCK_LOCK:
            _BLOCK_CACHE[key] = text
    return text


def reset_block_cache() -> None:
    """Drop the cached block (tests, and after a forced refresh)."""
    with _BLOCK_LOCK:
        _BLOCK_CACHE.clear()


def prompt_block(snap: DailyEconomySnapshot, *, max_findings: int = 5) -> str:
    """A compact markdown block for injection into the morning/weekly brief prompts.

    Bounded by design. The morning brief already has a large snapshot and a tool budget;
    handing it the whole 11-sector state plus every finding would crowd out the market
    context it mainly needs. This is the summary a reader would want first, and it states
    its own epistemic status so the model cannot present it as observed data.
    """
    findings = detect_anomalies(snap, max_findings=max_findings)
    us = snap.macro_blocs.get("US")
    lines = [
        "### Economic simulator (MODEL OUTPUT — not observed data)",
        f"Regime: **{snap.current_regime}** (conviction {snap.regime_confidence:.0%}). "
        "This is the simulator's classification of the current state.",
    ]
    if us is not None:
        lines.append(
            f"US: policy {us.policy_rate:.2f}%, core CPI {us.cpi_core_yoy:.2f}%, "
            f"output gap {us.output_gap:+.2f}%, unemployment {us.unemployment_rate:.1f}%, "
            f"HY {us.hy_credit_spread_bps:.0f}bp, 10y-2y {us.yield_curve.spread_10y_2y:+.2f}pp."
        )
    if findings:
        lines.append("Flagged by the anomaly detector:")
        for f in findings:
            lines.append(f"- [{f.severity}] {f.message}")
    else:
        lines.append("No threshold breached — no dislocation for the model to flag.")
    rich = max(snap.sectors.items(), key=lambda kv: kv[1].valuation_gap_pct)
    cheap = min(snap.sectors.items(), key=lambda kv: kv[1].valuation_gap_pct)
    lines.append(
        f"Valuation extremes vs the model's fair value: {rich[0]} "
        f"{rich[1].valuation_gap_pct:+.1f}%, {cheap[0]} {cheap[1].valuation_gap_pct:+.1f}%."
    )
    lines.append(
        "Use `get_economy_state`, `fork_and_run_scenario`, `trace_shock_transmission`, "
        "`stress_test_portfolio` and `compare_scenarios` to interrogate this further."
    )
    if snap.provenance.missing:
        lines.append(
            f"Not calibrated on: {', '.join(sorted(snap.provenance.missing)[:6])} — "
            "levels are illustrative, relative changes are the signal."
        )
    return "\n".join(lines)


#: The shipped narrator prompt (registry version 0).
#:
#: Substitution mode is ``replace``, not ``format``: the body embeds a literal
#: single-braced JSON example the model is meant to copy, and running ``str.format``
#: over it would raise on the first brace. A "fix" that escaped the braces would
#: silently rewrite the example instead — which is exactly the failure the registry's
#: ``format_mode`` field exists to prevent.
NARRATOR_SYSTEM = """\
You are the macro narrator for a systematic trading desk. You write the daily economic
briefing from a model-generated state and a set of findings that were computed WITHOUT a
language model.

Today's regime classification: {regime} (model conviction {regime_confidence}).

## The model state
{state_json}

## Findings already computed by the anomaly detector
{findings_json}

## Your job
Write the briefing. The rules are not negotiable:

1. **These are model outputs, not observations.** Never write "inflation rose to 2.4%"
   as though a statistical agency released it. Write "the model places core inflation at
   2.4%". A reader must never be able to mistake this for released data.
2. **Do not invent numbers.** Every figure you cite must appear in the state or the
   findings above. If you want a number that is not there, say what you would need
   instead of estimating it.
3. **Lead with what changed and what it implies**, not with a restatement of levels. The
   reader has the table; they need the interpretation.
4. **Name the strongest counter-argument.** If the findings point one way, say what would
   have to be true for them to be misleading. A briefing with no uncertainty is a sales
   pitch, not analysis.
5. **Do not recommend a trade.** State what the model implies and what would falsify it.
   Position sizing and execution are not your job.
6. Be concrete and terse. No filler, no "in conclusion", no restating these rules.

## Suggested scenarios to run next
{suggested_experiments}

## Output
Reply with ONE JSON object and nothing else:

{
  "headline_title": "under 90 characters, stating the single most material point",
  "executive_summary_md": "3-5 short paragraphs of markdown; lead with the change and its implication",
  "dominant_regime_narrative": "1-2 sentences on what the regime means and how firm it is",
  "top_3_macro_drivers": ["driver 1", "driver 2", "driver 3"],
  "sector_winners_and_losers": {"SectorName": "one line on why"},
  "cross_asset_divergences_flagged": ["a divergence worth watching"],
  "suggested_sandbox_experiments": ["a scenario worth running, phrased as a shock"]
}
"""


#: The shipped prompt for the *investigative* report (`econ.report.generate_report`).
#:
#: Distinct from NARRATOR_SYSTEM above, and the difference is the whole point: the narrator
#: describes a state it was handed, while this one decides which scenarios to run. It drives
#: a bounded agent loop over five tools, so the prompt has to define the reply protocol as
#: well as the voice.
REPORT_SYSTEM = """\
You are the macro strategist at a systematic trading desk. You have Axiom's economic
simulator and five tools over it. Investigate the economy and write a report a portfolio
manager can act on.

Today's date: {today}. You have {max_rounds} rounds of tool calls.

## Portfolio to stress (if supplied)
{portfolio_note}

## Focus
{focus}

## The single most important rule
**Model output must never be presented as observed data.** Everything the simulator
returns is a *simulation*, not a statistic. Never write "inflation is 2.5%"; write "the
model places core inflation at 2.5%". A reader must never mistake a simulated level for a
released number. Every figure you cite must come from a tool result in this conversation —
if you want a number you do not have, run a tool or say you could not obtain it. Do not
invent, extrapolate or estimate a number.

## Reply protocol
Reply with EXACTLY ONE JSON object and nothing else, in one of two forms.

To call tools (up to 3 per round):
{{"tool_calls": [{{"name": "get_economy_state", "args": {{}}}}, {{"name":
"fork_and_run_scenario", "args": {{"scenario_name": "oil shock", "shocks":
[{{"target_variable": "markets.wti_crude_usd", "shock_type": "percentage_change",
"magnitude": 40}}]}}}}]}}

To finish:
{{"title": "short title", "report": "the full report in markdown"}}

## How to investigate (do not waste rounds)
1. **`get_economy_state`** first, always. It returns both the US and Canadian blocs, all 11
   sectors, yield curves, credit spreads, FX and commodities, plus the deterministic
   anomaly findings.
2. **`trace_shock_transmission`** to explain *why* a shock hits one sector harder than
   another. A sector or commodity move travels the supply chain; a rate or credit move
   travels the discount-rate channel scaled by duration. Different mechanisms — do not
   conflate them.
3. **`fork_and_run_scenario`** to test a thesis. Shocks are `absolute_delta_bps` for rates
   and spreads (200 means +200bp) or `percentage_change` for prices. Give each scenario a
   distinct `scenario_name` so you can compare them.
4. **`compare_scenarios`** to weigh two or more forks, then **`stress_test_portfolio`** to
   translate the winner into a projected return and drawdown for the portfolio above.

## What the report must contain
- **A headline claim** in the title, not a topic: "Credit is mispricing a 30% recession
  probability", not "Credit conditions".
- **The state** in two or three sentences, with the numbers that matter.
- **The US and Canada separately.** They differ in policy rate, inflation, credit spreads
  and curve shape. Say where they diverge and what it implies for USD/CAD.
- **At least two scenarios you actually ran**, with percentile outcomes. Report the 5th and
  95th as well as the median — a thesis without a downside distribution is not a thesis.
- **Which sectors win and lose**, and the mechanism, citing a transmission result.
- **What would falsify this.** Name the specific observation that would prove you wrong.
- **Portfolio implications** if weights were supplied: projected return, drawdown, and the
  factor exposures that explain it.

## Style
Terse and concrete. Use markdown headings. Attribute every figure to the tool it came from,
inline, like "(get_economy_state)". If a tool failed, say so rather than working around it
silently. No filler and no restating these instructions.
"""


__all__ = [
    "NARRATOR_SYSTEM",
    "REPORT_SYSTEM",
    "PROMPT_ID",
    "SEVERITY_ORDER",
    "Finding",
    "build_briefing",
    "detect_anomalies",
    "generate_and_store",
    "narrate",
    "prompt_block",
]
