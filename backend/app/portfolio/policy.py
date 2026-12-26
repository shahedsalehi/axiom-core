"""Portfolio policy: the single place the owner's trading philosophy lives.

This module is the contract between the brief (which proposes levels) and the execution
service (which sizes and gates). It is deliberately **pure** except for :func:`load` /
:func:`save`: every rule takes a policy dict and a proposal/book dict and returns a verdict,
so it can be unit-tested without a broker, a database or a model.

Defaults encode the owner's stated philosophy (plan §3.2 rev. 2):

* core index ETFs at 70% (band 70-90%), held **externally** (Questrade) and traded by hand;
* satellite (sectors/themes/stocks) 10-20%;
* speculative 5-10%, always with a broker-side stop;
* risk budget per trade, a **soft** weekly trade count, bounded-risk instruments only.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import time
from typing import Any

log = logging.getLogger("axiom.portfolio.policy")

BUCKETS: tuple[str, ...] = ("core", "satellite", "speculative")

#: Instruments the executor may place. Bearish exposure is an inverse ETF or a long put —
#: never a short sale (plan §8.3).
EXECUTABLE_INSTRUMENTS: tuple[str, ...] = (
    "stock",
    "etf",
    "inverse_etf",
    "option_long_call",
    "option_long_put",
)

#: Inverse-ETF registry (review #2 F25). Membership decides "inverse_etf" regardless of what the
#: model called it, so the decay/holding rules cannot be bypassed by a mislabel.
INVERSE_ETFS: frozenset[str] = frozenset(
    {
        "SH", "SDS", "SPXU", "SPXS", "UPRO", "TQQQ", "SQQQ", "PSQ", "QID", "DOG", "DXD",
        "SDOW", "RWM", "TWM", "TZA", "SRTY", "SOXS", "LABD", "YANG", "YINN", "FNGD",
        "TBF", "TBT", "TMV", "TTT", "GLL", "DGLD", "UGLD", "ERY", "DRIP", "DUG",
        "REW", "SKF", "FAZ", "EUO", "YCS", "SJB", "WEBS", "VIXY", "UVXY", "SVXY",
    }
)

DEFAULT_POLICY: dict[str, Any] = {
    "version": 1,
    "buckets": {
        "core": {
            "target": 0.70,
            "min": 0.70,
            "max": 0.90,
            "universe": ["VTI", "VOO", "SPY", "QQQ", "IWM", "VXUS", "XIC.TO", "XEQT.TO", "VEQT.TO"],
            "stops": "none",
        },
        "satellite": {"target": 0.15, "min": 0.00, "max": 0.20, "stops": "required"},
        "speculative": {"target": 0.07, "min": 0.00, "max": 0.10, "stops": "required"},
    },
    "risk": {
        "risk_per_trade_pct": {"satellite": 0.75, "speculative": 0.50},
        "nav_basis": "household",
        "max_account_position_pct": 35.0,
        "require_verified_facts_for": ["speculative"],
        "max_open_risk_pct": 4.0,
        "max_position_pct": {"satellite": 7.0, "speculative": 2.5},
        "max_correlated_cluster_pct": 12.0,
        "min_reward_risk": 2.0,
        "min_stop_atr": 1.0,
        "max_stop_atr": 4.0,
        "avoid_earnings_within_days": 5,
        "daily_loss_halt_pct": 2.0,
        "drawdown_halt_pct": 8.0,
    },
    "cadence": {
        "max_trades_per_week": 10,
        "budget_is_soft": True,
        "max_new_ideas_per_day": 3,
        "holding_days": {"min": 3, "max": 30},
        "count_broker_exits_as_trades": False,
        "count_core_rebalances_as_trades": False,
    },
    "instruments": {
        "stocks": True,
        "etfs": True,
        "inverse_etfs": True,
        "options": "long_single_leg_only",
        "short_selling": False,
        "options_max_premium_pct_nav": 1.0,
        "options_min_dte": 21,
        "options_max_dte": 75,
        "options_max_spread_pct": 8.0,
    },
    "account": {
        "type": "cash",
        "assume_settled_funds": False,
        "max_open_entries_same_session": 2,
    },
    "core_external": {
        "enabled": True,
        "broker_label": "questrade",
        "instrument": "index_etf",
        "source": "csv_import",
        "notify_on_drift": True,
    },
    "execution": {
        "mode": "paper",
        "auto_execute": "off",
        "entry_style": "limit_at_or_better",
        "entry_valid_days": 2,
        "tif": "gtc",
        "whole_shares": True,
    },
}


def _merge(base: dict, patch: dict) -> dict:
    """Deep-merge ``patch`` over ``base`` without mutating either."""
    out = copy.deepcopy(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def normalize(policy: dict | None) -> dict:
    """Return a complete policy: defaults, overlaid with what the caller supplied."""
    merged = _merge(DEFAULT_POLICY, policy or {})
    # A band that is inverted would silently block every trade; fall back to the default.
    for name in BUCKETS:
        band = merged["buckets"].get(name) or {}
        lo, hi = band.get("min"), band.get("max")
        if lo is not None and hi is not None and float(lo) > float(hi):
            merged["buckets"][name]["min"], merged["buckets"][name]["max"] = hi, lo
    return merged


def load(owner: str = "") -> dict:
    """The stored policy for ``owner`` (defaults when none was saved yet)."""
    try:
        from ..core import db

        with db.connect_ready() as conn:
            row = conn.execute(
                "SELECT doc FROM portfolio_policy WHERE owner_user = :owner",
                {"owner": owner or ""},
            ).fetchone()
        if row and row["doc"]:
            return normalize(json.loads(row["doc"]))
    except Exception as exc:  # noqa: BLE001 — a policy read must never break a page
        log.warning("could not read the portfolio policy: %s", exc)
    return normalize(None)


def save(policy: dict, owner: str = "") -> dict:
    """Validate, merge over the current policy, and persist. Returns the stored policy."""
    current = load(owner)
    merged = normalize(_merge(current, policy or {}))
    merged["version"] = int(current.get("version") or 0) + 1
    from ..core import db

    with db.connect_ready() as conn:
        conn.execute(
            "INSERT INTO portfolio_policy (owner_user, version, updated_at, doc) "
            "VALUES (:owner, :version, :at, :doc) "
            "ON CONFLICT(owner_user) DO UPDATE SET version = excluded.version, "
            "updated_at = excluded.updated_at, doc = excluded.doc",
            {
                "owner": owner or "",
                "version": merged["version"],
                "at": time.time(),
                "doc": json.dumps(merged, sort_keys=True),
            },
        )
    return merged


def bucket_of(symbol: str, policy: dict | None = None) -> str:
    """Which bucket a symbol belongs to by rule (core universe membership, else satellite)."""
    pol = policy or DEFAULT_POLICY
    sym = str(symbol or "").upper()
    core = {str(s).upper() for s in (pol.get("buckets", {}).get("core", {}).get("universe") or [])}
    return "core" if sym in core else "satellite"


def instrument_of(idea: dict, policy: dict | None = None) -> str:
    """Normalise the idea's instrument into the executable vocabulary.

    Uses the **caller's** policy for the core list (F25) and an inverse-ETF registry, so a model
    that labels SQQQ an "etf" cannot dodge the inverse-ETF rules by naming it wrong.
    """
    raw = str(idea.get("instrument") or "").lower().strip()
    sym = str(idea.get("symbol") or "").upper()
    if sym in INVERSE_ETFS or raw in ("inverse_etf", "inverse-etf", "inverse"):
        return "inverse_etf"
    if raw in ("option", "call", "option_long_call"):
        return "option_long_call"
    if raw in ("put", "option_long_put"):
        return "option_long_put"
    if raw in ("etf",):
        return "etf"
    if raw in ("stock", "equity"):
        return "stock"
    pol = normalize(policy) if policy else DEFAULT_POLICY
    core = {str(s).upper() for s in (pol.get("buckets", {}).get("core", {}).get("universe") or [])}
    return "etf" if sym in core else "stock"


def instrument_allowed(policy: dict, instrument: str) -> tuple[bool, str]:
    """Whether the policy permits this instrument, with the reason when it does not."""
    inst = policy.get("instruments", {})
    if instrument == "stock" and not inst.get("stocks", True):
        return False, "stock ideas are disabled in the policy"
    if instrument == "etf" and not inst.get("etfs", True):
        return False, "ETF ideas are disabled in the policy"
    if instrument == "inverse_etf" and not inst.get("inverse_etfs", True):
        return False, "inverse-ETF ideas are disabled in the policy"
    if instrument.startswith("option"):
        if str(inst.get("options") or "off") in ("off", "none", ""):
            return False, "options are disabled in the policy"
    if instrument not in EXECUTABLE_INSTRUMENTS:
        return False, f"instrument '{instrument}' is not executable"
    return True, ""


def risk_budget_pct(policy: dict, bucket: str) -> float:
    """Percent of NAV the policy allows to be lost if this trade's stop is hit."""
    per = (policy.get("risk") or {}).get("risk_per_trade_pct") or {}
    try:
        return float(per.get(bucket, per.get("satellite", 0.5)))
    except (TypeError, ValueError):
        return 0.5


def max_position_pct(policy: dict, bucket: str) -> float:
    per = (policy.get("risk") or {}).get("max_position_pct") or {}
    try:
        return float(per.get(bucket, per.get("satellite", 7.0)))
    except (TypeError, ValueError):
        return 7.0


def _finite(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def size_position(
    policy: dict,
    idea: dict,
    equity: float,
    *,
    price: float | None = None,
    premium: float | None = None,
    account_equity: float | None = None,
    risk_multiplier: float = 1.0,
) -> dict:
    """Deterministic position size from the risk budget. The model never does this.

    Equity: ``qty = floor(risk_budget / |entry − stop|)``, capped by ``max_position_pct`` **and**
    by what the tradable account can fund (``risk.max_account_position_pct``). Two NAVs, two jobs
    (review #2 §4.1): ``equity`` is the household NAV the *risk* is measured against, while
    ``account_equity`` is the Alpaca account that has to hold the position. A $250k household with
    a $25k account sizes the risk on 250k and caps the position on 25k, and says which cap bound.

    Option: ``contracts = floor(risk_budget / (premium × 100))`` — the premium *is* the max loss.

    Returns ``{qty, contracts, risk_dollars, risk_pct_nav, position_pct_nav, position_dollars,
    binding_cap, reject_reason}``. A rejected size keeps the numbers that were computed so the
    caller can explain *why* it does not fit.
    """
    pol = normalize(policy)
    bucket = str(idea.get("bucket") or bucket_of(idea.get("symbol"), pol))
    if bucket not in BUCKETS:
        bucket = "satellite"
    mult = max(0.0, float(risk_multiplier or 1.0))
    budget_pct = risk_budget_pct(pol, bucket) * mult
    budget_dollars = max(0.0, float(equity or 0.0)) * budget_pct / 100.0
    cap_pct = max_position_pct(pol, bucket)
    nav_basis = str((pol.get("risk") or {}).get("nav_basis") or "household").lower()
    band_nav = float(equity or 0.0)
    cap_dollars = max(0.0, band_nav) * cap_pct / 100.0
    # The account is a hard funding cap, whatever the bands say.
    account_cap_pct = float((pol.get("risk") or {}).get("max_account_position_pct", 35.0))
    account_cap_dollars = (
        max(0.0, float(account_equity)) * account_cap_pct / 100.0 if account_equity else None
    )

    entry = _finite(idea.get("entry")) or _finite(price)
    stop = _finite(idea.get("stop"))
    instrument = instrument_of(idea, pol)

    out: dict[str, Any] = {
        "bucket": bucket,
        "instrument": instrument,
        "risk_budget_pct": budget_pct,
        "risk_budget_dollars": round(budget_dollars, 2),
        "qty": 0.0,
        "contracts": None,
        "risk_dollars": 0.0,
        "risk_pct_nav": 0.0,
        "position_dollars": 0.0,
        "position_pct_nav": 0.0,
        "binding_cap": "",
        "nav_basis": nav_basis,
        "reject_reason": "",
    }

    if instrument.startswith("option"):
        prem = _finite(premium) or _finite(idea.get("premium"))
        if not prem or prem <= 0:
            out["reject_reason"] = "no option premium available — cannot size the contract"
            return out
        contracts = int(budget_dollars // (prem * 100.0))
        if account_cap_dollars is not None:
            account_contracts = int(account_cap_dollars // (prem * 100.0))
            if account_contracts < contracts:
                contracts = account_contracts
                out["binding_cap"] = "account"
        risk_dollars = contracts * prem * 100.0
        out.update(
            {
                "contracts": contracts,
                "risk_dollars": round(risk_dollars, 2),
                "position_dollars": round(risk_dollars, 2),
                "risk_pct_nav": round(risk_dollars / equity * 100.0, 3) if equity else 0.0,
                "position_pct_nav": round(risk_dollars / equity * 100.0, 3) if equity else 0.0,
            }
        )
        premium_cap = float((pol.get("instruments") or {}).get("options_max_premium_pct_nav", 1.0))
        if out["risk_pct_nav"] > premium_cap:
            out["reject_reason"] = (
                f"one contract risks {out['risk_pct_nav']:.2f}% of NAV, above the "
                f"{premium_cap:g}% option premium limit"
            )
        elif contracts < 1:
            out["reject_reason"] = (
                f"the cheapest contract (${prem * 100:,.0f}) exceeds the "
                f"${budget_dollars:,.0f} risk budget"
            )
        return out

    if not entry or entry <= 0:
        out["reject_reason"] = "no entry price — cannot size the position"
        return out
    if not stop or stop <= 0 or stop == entry:
        out["reject_reason"] = "no stop level — an equity position is sized from its stop"
        return out
    per_share_risk = abs(entry - stop)
    risk_qty = budget_dollars / per_share_risk
    cap_qty = cap_dollars / entry if entry else risk_qty
    qty = min(risk_qty, cap_qty)
    out["binding_cap"] = "position" if cap_qty < risk_qty else "risk"
    if account_cap_dollars is not None:
        account_qty = account_cap_dollars / entry
        if account_qty < qty:
            qty = account_qty
            out["binding_cap"] = "account"
    whole = bool((pol.get("execution") or {}).get("whole_shares", True))
    qty = float(int(qty)) if whole else round(qty, 4)
    risk_dollars = qty * per_share_risk
    out.update(
        {
            "qty": qty,
            "risk_dollars": round(risk_dollars, 2),
            "position_dollars": round(qty * entry, 2),
            "risk_pct_nav": round(risk_dollars / equity * 100.0, 3) if equity else 0.0,
            "position_pct_nav": round(qty * entry / equity * 100.0, 3) if equity else 0.0,
        }
    )
    if qty < 1:
        out["reject_reason"] = (
            f"one share risks ${per_share_risk:,.2f}, which does not fit the "
            f"${budget_dollars:,.0f} risk budget"
        )
        if out["binding_cap"] == "account":
            out["reject_reason"] = (
                f"the tradable account cannot fund one share at ${entry:,.2f} "
                f"(account position cap ${account_cap_dollars:,.0f})"
            )
    return out


def _check(rule: str, status: str, message: str, severity: str = "block") -> dict:
    return {"rule": rule, "severity": severity, "status": status, "message": message}


def check(policy: dict | None, proposal: dict, book: dict | None = None) -> dict:
    """Gate one sized proposal against the policy.

    ``proposal`` is what :func:`size_position` returned plus the idea's levels:
    ``bucket, instrument, risk_pct_nav, position_pct_nav, rr, stop_atr, earnings_in_days,
    trades_this_week, bucket_after_pct, open_risk_after_pct, side``.
    ``book`` may carry ``halted`` and ``trades_this_week``.

    Returns ``{pass, checks, warnings}`` where a blocking check is
    ``severity="block", status="fail"``. Soft rules (the weekly count) are ``warn``.
    """
    pol = normalize(policy)
    book = book or {}
    checks: list[dict] = []
    bucket = str(proposal.get("bucket") or "satellite")
    instrument = str(proposal.get("instrument") or "stock")

    if book.get("halted"):
        checks.append(_check("halt", "fail", "trading is halted (kill switch or a risk breach)"))

    allowed, why = instrument_allowed(pol, instrument)
    if not allowed:
        checks.append(_check("instrument", "fail", why))

    # Q2-5: a speculative idea whose facts could not be computed from data is not tradable.
    require_facts = set((pol.get("risk") or {}).get("require_verified_facts_for") or [])
    if bucket in require_facts and not proposal.get("facts_verified"):
        checks.append(
            _check(
                "facts",
                "fail",
                "the stop distance and earnings date could not be verified from data",
            )
        )

    if str(proposal.get("side") or "long").lower() in ("short", "sell") and not (
        (pol.get("instruments") or {}).get("short_selling")
    ):
        checks.append(
            _check(
                "short_selling",
                "fail",
                "short selling is disabled — express a bearish view as an inverse ETF or a long put",
            )
        )

    if proposal.get("reject_reason"):
        checks.append(_check("size", "fail", str(proposal["reject_reason"])))

    risk_pct = _finite(proposal.get("risk_pct_nav")) or 0.0
    budget = risk_budget_pct(pol, bucket)
    if risk_pct > budget + 0.01:
        checks.append(
            _check(
                "risk_per_trade",
                "fail",
                f"risks {risk_pct:.2f}% of NAV; the {bucket} budget is {budget:g}%",
            )
        )

    open_risk_after = _finite(proposal.get("open_risk_after_pct"))
    max_open = float((pol.get("risk") or {}).get("max_open_risk_pct", 4.0))
    if open_risk_after is not None and open_risk_after > max_open:
        checks.append(
            _check(
                "max_open_risk",
                "fail",
                f"open risk would be {open_risk_after:.2f}% of NAV, above the {max_open:g}% limit",
            )
        )

    pos_pct = _finite(proposal.get("position_pct_nav")) or 0.0
    cap = max_position_pct(pol, bucket)
    if pos_pct > cap + 0.01:
        checks.append(
            _check(
                "max_position",
                "fail",
                f"position would be {pos_pct:.2f}% of NAV; the {bucket} cap is {cap:g}%",
            )
        )

    bucket_after = _finite(proposal.get("bucket_after_pct"))
    band = (pol.get("buckets") or {}).get(bucket) or {}
    if bucket_after is not None and band.get("max") is not None:
        if bucket_after > float(band["max"]) * 100.0 + 0.01:
            checks.append(
                _check(
                    "bucket_band",
                    "fail",
                    f"{bucket} would be {bucket_after:.1f}% of NAV, above its {float(band['max']) * 100:g}% band",
                )
            )

    rr = _finite(proposal.get("rr"))
    min_rr = float((pol.get("risk") or {}).get("min_reward_risk", 2.0))
    if rr is not None and rr < min_rr:
        checks.append(_check("reward_risk", "fail", f"R:R {rr:.2f} is below the {min_rr:g} minimum"))
    elif rr is None:
        checks.append(_check("reward_risk", "pass", "no target given — R:R is unverified", "warn"))

    atr_mult = _finite(proposal.get("stop_atr"))
    if atr_mult is not None:
        lo = float((pol.get("risk") or {}).get("min_stop_atr", 1.0))
        hi = float((pol.get("risk") or {}).get("max_stop_atr", 4.0))
        if atr_mult < lo:
            checks.append(
                _check("stop_distance", "fail", f"the stop is {atr_mult:g} ATR from entry. The minimum is {lo:g} ATR.")
            )
        elif atr_mult > hi:
            checks.append(
                _check("stop_distance", "fail", f"the stop is {atr_mult:g} ATR from entry. The maximum is {hi:g} ATR.")
            )
        else:
            checks.append(_check("stop_distance", "pass", f"stop is {atr_mult:.2f} ATR from entry", "warn"))

    earnings_in = _finite(proposal.get("earnings_in_days"))
    avoid = float((pol.get("risk") or {}).get("avoid_earnings_within_days", 5))
    if earnings_in is not None and 0 <= earnings_in <= avoid and not proposal.get("earnings_idea"):
        checks.append(
            _check(
                "earnings_window",
                "fail",
                f"earnings in {int(earnings_in)} day(s); the policy avoids new risk within {avoid:g} days",
            )
        )

    trades = proposal.get("trades_this_week")
    if trades is None:
        trades = book.get("trades_this_week")
    limit = int((pol.get("cadence") or {}).get("max_trades_per_week", 10))
    soft = bool((pol.get("cadence") or {}).get("budget_is_soft", True))
    try:
        trades_i = int(trades) if trades is not None else 0
    except (TypeError, ValueError):
        trades_i = 0
    if trades_i >= limit:
        checks.append(
            _check(
                "trade_budget",
                "warn" if soft else "fail",
                f"{trades_i} trades already this week (guideline {limit}) — say why this one still earns a slot",
                severity="warn" if soft else "block",
            )
        )

    warnings = [c for c in checks if c["severity"] == "warn"]
    blocked = any(c["severity"] == "block" and c["status"] == "fail" for c in checks)
    return {"pass": not blocked, "checks": checks, "warnings": warnings}


def describe(policy: dict | None = None) -> str:
    """A compact, deterministic policy block for a brief prompt (no model invention)."""
    pol = normalize(policy)
    b = pol["buckets"]
    r = pol["risk"]
    c = pol["cadence"]
    acct = pol["account"]
    report = [
        "## Portfolio policy (deterministic — obey it, do not restate it loosely)",
        "- Buckets: core {core_min:.0%}-{core_max:.0%} (target {core_t:.0%}, external/manual), "
        "satellite <= {sat_max:.0%}, speculative <= {spec_max:.0%}.".format(
            core_min=float(b["core"]["min"]),
            core_max=float(b["core"]["max"]),
            core_t=float(b["core"]["target"]),
            sat_max=float(b["satellite"]["max"]),
            spec_max=float(b["speculative"]["max"]),
        ),
        "- Max loss at the stop: {sat:g}% of NAV (satellite), {spec:g}% (speculative). "
        "Open risk across the book <= {open_risk:g}%. Max position: {sat_pos:g}% / {spec_pos:g}%.".format(
            sat=risk_budget_pct(pol, "satellite"),
            spec=risk_budget_pct(pol, "speculative"),
            open_risk=float(r["max_open_risk_pct"]),
            sat_pos=max_position_pct(pol, "satellite"),
            spec_pos=max_position_pct(pol, "speculative"),
        ),
        "- Minimum R:R {rr:g}; stop distance {lo:g}-{hi:g} ATR; avoid new risk within {earn:g} days of earnings.".format(
            rr=float(r["min_reward_risk"]),
            lo=float(r["min_stop_atr"]),
            hi=float(r["max_stop_atr"]),
            earn=float(r["avoid_earnings_within_days"]),
        ),
        "- Pace: <= {n} trades a week (a guideline, not a gate). Hold {hmin}-{hmax} trading days.".format(
            n=int(c["max_trades_per_week"]),
            hmin=int(c["holding_days"]["min"]),
            hmax=int(c["holding_days"]["max"]),
        ),
        "- Instruments: stocks, ETFs, inverse ETFs, single-leg long calls/puts. "
        "NO short selling, no spreads, no selling premium. Bearish view => inverse ETF or long put.",
        "- Account: {acct} (no leverage{settle}).".format(
            acct=acct.get("type", "cash"),
            settle=", buying power does not recycle within the session" if acct.get("type") == "cash" else "",
        ),
    ]
    return "\n".join(report)
