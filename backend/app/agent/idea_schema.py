"""The trade-idea schema (v2) and a tolerant parser.

A brief's `## TRADE PLAN` used to be free-form JSON: no holding period, no bucket, no
invalidation rule, and a `size` string the executor guessed at. An exit decision needs those
fields, and an executor needs them typed, so an idea is normalised here before anything
downstream touches it.

Design rules:

* **Tolerant parse, strict shape.** Anything the model actually wrote is accepted; a field
  that cannot be interpreted marks the idea `rejected_reason` and keeps the rest, so the UI can
  explain the rejection instead of showing nothing.
* **v1 stays readable.** `entry`/`stop`/`target`/`size`/`risk_pct` from the old brief are
  upgraded, not discarded, and the v1 keys are still present in the output (the existing
  TradeTicket component reads them).
* **The model never fills `computed`.** Size, R:R and the policy verdict are written by the
  executor (``app.execution.oms``), so a model cannot claim a size it did not earn.
"""

from __future__ import annotations

import logging
import re
from typing import Any

log = logging.getLogger("axiom.agent.idea_schema")

ACTIONS = ("open", "add", "trim", "close", "tighten_stop", "hold")
BUCKETS = ("core", "satellite", "speculative")
INSTRUMENTS = ("stock", "etf", "inverse_etf", "option_long_call", "option_long_put")
SETUP_TYPES = (
    "pullback_in_uptrend",
    "breakout_base",
    "relative_strength_leader",
    "sector_rotation",
    "mean_reversion_oversold_quality",
    "speculative_momentum",
    "bearish_expression",
    "earnings",
    "other",
)

_OCC_RE = re.compile(r"^\d{6}[CP]\d{8}$")


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        if isinstance(value, str):
            value = value.replace(",", "").replace("$", "").strip()
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _instrument(raw: Any, symbol: str) -> str:
    text = str(raw or "").lower().strip()
    if text in ("call", "option_long_call", "option_call", "long_call"):
        return "option_long_call"
    if text in ("put", "option_long_put", "option_put", "long_put"):
        return "option_long_put"
    if text in ("option", "options"):
        return "option_long_call"
    if text in ("inverse_etf", "inverse-etf", "inverse"):
        return "inverse_etf"
    if text == "etf":
        return "etf"
    if _OCC_RE.match(str(symbol or "")):
        return "option_long_call"
    return "stock"


def _targets(raw: dict, target: float | None) -> list[dict]:
    items = raw.get("targets")
    out: list[dict] = []
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                price = _f(item.get("price"))
                frac = _f(item.get("fraction"))
                if price is not None:
                    out.append({"price": price, "fraction": frac if frac and 0 < frac <= 1 else 1.0})
            else:
                price = _f(item)
                if price is not None:
                    out.append({"price": price, "fraction": 1.0})
    if not out and target is not None:
        out.append({"price": target, "fraction": 1.0})
    return out


def normalize_idea(raw: dict, *, default_bucket: str = "satellite") -> dict:
    """One idea dict → the v2 shape, with `rejected_reason` when it cannot be executed."""
    if not isinstance(raw, dict):
        return {"symbol": "", "rejected_reason": "idea is not an object", "action": "open"}

    symbol = str(raw.get("symbol") or raw.get("ticker") or "").upper().strip()
    side = str(raw.get("side") or raw.get("direction") or "long").lower()
    if side in ("buy", "long", "bullish", "bull"):
        side = "long"
    elif side in ("sell", "short", "bearish", "bear"):
        side = "short"

    action = str(raw.get("action") or "open").lower().strip()
    if action in ("buy", ""):
        action = "open"
    if action in ("reduce", "sell"):
        action = "trim"
    if action == "close_position":
        action = "close"

    instrument = _instrument(raw.get("instrument"), symbol)
    entry_raw = raw.get("entry")
    if isinstance(entry_raw, dict):
        entry = _f(entry_raw.get("price"))
        entry_kind = str(entry_raw.get("type") or "limit").lower()
        valid_days = int(_f(entry_raw.get("valid_days")) or 2)
    else:
        entry = _f(entry_raw)
        entry_kind = "limit" if entry is not None else "market"
        valid_days = int(_f(raw.get("valid_days")) or 2)

    stop = _f(raw.get("stop"))
    target = _f(raw.get("target"))
    targets = _targets(raw, target)
    fraction = _f(raw.get("fraction"))
    if fraction is None and action == "trim":
        from ..data.alpaca import _parse_fraction

        fraction = _parse_fraction(raw.get("size"))
    if fraction is not None and not (0 < float(fraction) <= 1):
        fraction = None
    new_stop = _f(raw.get("new_stop")) or (_f(raw.get("stop")) if action in ("tighten_stop", "stop") else None)

    # Structured invalidation (Q2-8) with the prose kept for display. A model may write either
    # `{"invalidation": {"type": "close_below", "level": 88.1}}` or the old sentence.
    inval_raw = raw.get("invalidation")
    inval_rule: dict = {}
    inval_text = ""
    if isinstance(inval_raw, dict):
        inval_rule = {
            "type": str(inval_raw.get("type") or "close_below").lower(),
            "level": _f(inval_raw.get("level")),
            "ref_symbol": str(inval_raw.get("ref_symbol") or "").upper() or None,
        }
        inval_text = str(inval_raw.get("text") or raw.get("invalidation_text") or "")
    else:
        inval_text = str(inval_raw or raw.get("invalidation_text") or "")
        inval_rule = {"type": "prose", "level": None, "ref_symbol": None}

    bucket = str(raw.get("bucket") or default_bucket).lower().strip()
    if bucket not in BUCKETS:
        bucket = default_bucket

    setup = str(raw.get("setup_type") or raw.get("setup") or "").lower().strip()
    if setup not in SETUP_TYPES:
        setup = setup or "other"

    conviction = str(raw.get("conviction") or raw.get("confidence") or "medium").lower()
    if conviction not in ("high", "medium", "low"):
        conviction = "medium"

    option = raw.get("option") if isinstance(raw.get("option"), dict) else {}
    if instrument.startswith("option"):
        option = {
            "occ": str(option.get("occ") or raw.get("occ") or symbol if _OCC_RE.match(symbol) else option.get("occ") or raw.get("occ") or ""),
            "strike": _f(option.get("strike")) or _f(raw.get("strike")),
            "expiry": option.get("expiry") or raw.get("expiry"),
            "dte": _f(option.get("dte")) or _f(raw.get("dte")),
            "delta": _f(option.get("delta")) or _f(raw.get("delta")),
            "premium": _f(option.get("premium")) or _f(raw.get("premium")),
            "iv": _f(option.get("iv")) or _f(raw.get("iv")),
            "spread_pct": _f(option.get("spread_pct")) or _f(raw.get("spread_pct")),
        }

    idea: dict[str, Any] = {
        "symbol": symbol,
        "instrument": instrument,
        "side": side,
        "short_via": raw.get("short_via")
        or ("inverse_etf" if instrument == "inverse_etf" else ("long_put" if instrument == "option_long_put" else None)),
        "action": action,
        "bucket": bucket,
        "setup_type": setup,
        "entry": entry,
        "entry_type": entry_kind,
        "valid_days": valid_days,
        "stop": stop,
        "stop_basis": str(raw.get("stop_basis") or ""),
        "stop_atr": _f(raw.get("stop_atr")),
        "target": targets[0]["price"] if targets else target,
        "targets": targets,
        "size": raw.get("size") if raw.get("size") not in (None, "") else raw.get("size_text"),
        "fraction": fraction,
        "new_stop": new_stop,
        "underlying": str(raw.get("underlying") or "").upper() or None,
        "direction": str(raw.get("direction") or side).lower(),
        "risk_pct": _f(raw.get("risk_pct")),
        "horizon_days": int(_f(raw.get("horizon_days")) or 15),
        "holding_days_max": int(_f(raw.get("holding_days_max")) or 0) or None,
        "catalyst": str(raw.get("catalyst") or ""),
        "earnings_date": raw.get("earnings_date"),
        "earnings_in_days": _f(raw.get("earnings_in_days")),
        "earnings_idea": bool(raw.get("earnings_idea", False)),
        "invalidation": inval_text,
        "invalidation_rule": inval_rule,
        "invalidation_level": inval_rule.get("level"),
        "invalidation_text": inval_text,
        "conviction": conviction,
        "confidence": conviction,  # v1 alias, still read by the UI and grading
        "thesis": str(raw.get("thesis") or raw.get("rationale") or ""),
        "evidence_ids": list(raw.get("evidence_ids") or []),
        "option": option or None,
        "ledger_id": raw.get("ledger_id") or None,
        "sizing": raw.get("sizing"),
        "risk_score": raw.get("risk_score"),
        "risk_verdict": raw.get("risk_verdict"),
        # Never trusted from the model: the executor overwrites this.
        "computed": raw.get("computed") if isinstance(raw.get("computed"), dict) else {},
        "rejected_reason": "",
    }

    # --- executable checks (reject explicitly, never half-execute) ---------------
    reasons: list[str] = []
    if not symbol:
        reasons.append("no symbol")
    if action not in ACTIONS:
        reasons.append(f"unknown action '{action}'")
    if action in ("open", "add") and side == "short":
        reasons.append("short selling is disabled — use an inverse ETF or a long put")
    if action == "trim":
        if not idea.get("ledger_id"):
            reasons.append("a trim needs the ledger_id of the position")
        if fraction is None:
            reasons.append("a trim needs a fraction of the position (e.g. 0.5)")
    if action in ("tighten_stop", "stop"):
        if not idea.get("ledger_id"):
            reasons.append("a stop change needs the ledger_id of the position")
        if not new_stop:
            reasons.append("a stop change needs new_stop")
    if instrument in ("option_long_call", "option_long_put"):
        occ = (idea.get("option") or {}).get("occ") or ""
        premium = (idea.get("option") or {}).get("premium")
        # Q2-8: an idea without a contract is valid when the underlying + direction + an
        # invalidation are present; the OMS selects and prices the contract deterministically.
        if not occ and not (idea.get("underlying") and inval_rule.get("level") is not None):
            reasons.append("an option idea needs an OCC contract, or an underlying + invalidation level")
        if not premium and not idea.get("underlying"):
            reasons.append("an option idea needs the premium (it is the max loss)")
    elif action in ("open", "add"):
        if entry is not None and stop is None:
            reasons.append("an entry needs a stop")
        if entry is not None and stop is not None and entry == stop:
            reasons.append("entry and stop are identical")
    if targets and stop is not None and entry is not None:
        for t in targets:
            if side == "long" and t["price"] <= stop and stop < entry:
                reasons.append("a target is below the stop")
                break
    idea["rejected_reason"] = "; ".join(reasons)
    return idea


def normalize_plan(payload: Any, *, default_bucket: str = "satellite") -> list[dict]:
    """Accept a bare list, `{"ideas": [...]}`, or a report-shaped dict."""
    if isinstance(payload, dict):
        items = payload.get("ideas")
        if items is None:
            items = payload.get("trade_plan") or []
    else:
        items = payload or []
    if not isinstance(items, list):
        return []
    return [normalize_idea(item, default_bucket=default_bucket) for item in items]


def validate_for_publication(
    ideas: list[dict],
    policy: dict | None = None,
) -> list[dict]:
    """Pure pre-publication sanity check (BACKLOG #1): annotate ideas below min R:R.

    Never deletes an idea and makes no network/broker calls; adds ``rejected_reason``
    so non-executable ideas do not look like live candidates on the plan card.
    """
    risk = (policy or {}).get("risk") if isinstance(policy, dict) else {}
    min_rr = _f((risk or {}).get("min_reward_risk"))
    if min_rr is None or min_rr <= 0:
        min_rr = 2.0
    for idea in ideas or []:
        if not isinstance(idea, dict) or idea.get("rejected_reason"):
            continue
        if str(idea.get("action") or "open").lower() not in ("open", "add"):
            continue
        if str(idea.get("instrument") or "stock").startswith("option"):
            continue
        entry = _f(idea.get("entry"))
        stop = _f(idea.get("stop"))
        target = _f(idea.get("target"))
        if target is None and isinstance(idea.get("targets"), list) and idea["targets"]:
            first = idea["targets"][0]
            target = _f(first.get("price") if isinstance(first, dict) else first)
        if entry is None or stop is None or target is None:
            continue
        risk_dist = abs(entry - stop)
        if risk_dist <= 0:
            continue
        rr = abs(target - entry) / risk_dist
        if rr < min_rr:
            idea["rejected_reason"] = f"R:R {rr:.2f} is below the {min_rr:g} minimum"
    return ideas


def executable(ideas: list[dict]) -> list[dict]:
    """The subset that may be sent to the executor (no rejection, no hold)."""
    return [i for i in ideas if not i.get("rejected_reason") and i.get("action") in ("open", "add")]


def to_prompt_block(ideas: list[dict], limit: int = 5) -> str:
    """A compact deterministic digest of the plan for an exit-review prompt."""
    lines: list[str] = []
    for idea in (ideas or [])[:limit]:
        lines.append(
            "- {sym} {inst} {side} entry {entry} stop {stop} target {tgt} ({bucket}, {setup}, "
            "{horizon}d){why}".format(
                sym=idea.get("symbol") or "?",
                inst=str(idea.get("instrument") or "stock"),
                side=str(idea.get("side") or "long"),
                entry=idea.get("entry"),
                stop=idea.get("stop"),
                tgt=idea.get("target"),
                bucket=idea.get("bucket") or "?",
                setup=idea.get("setup_type") or "?",
                horizon=idea.get("horizon_days") or "?",
                why=" — " + idea["rejected_reason"] if idea.get("rejected_reason") else "",
            )
        )
    return "\n".join(lines)
