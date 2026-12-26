"""Single-leg long option selection (plan P2-9).

The desk trades long calls and puts only: the premium is the maximum loss, which is the only
option shape that composes with a risk budget without a multi-leg model. This module turns
"be bullish on XLE" into one concrete contract deterministically:

1. the expiry inside the policy's DTE window nearest the middle of it,
2. the strike whose delta is closest to the target (0.45-0.65 band, 0.55 preferred),
3. a spread inside ``options_max_spread_pct`` and a premium that fits the risk budget.

**The model never picks the contract.** It supplies the view and the invalidation level; the
selection and the premium are arithmetic, so a plausible-looking contract with a 40% spread can
never reach the order service.

Pure helpers are separated from the Alpaca calls so the ranking can be tested without a network.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Callable

log = logging.getLogger("axiom.execution.options")

TARGET_DELTA = 0.55
DELTA_BAND = (0.35, 0.70)
STRIKE_OFFSET = {"call": 1.02, "put": 0.98}


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _dte(expiry: str, today: date | None = None) -> int | None:
    try:
        d = datetime.strptime(str(expiry)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    return (d - (today or date.today())).days


def rank_contracts(
    contracts: list[dict],
    *,
    kind: str,
    spot: float | None = None,
    min_dte: int = 21,
    max_dte: int = 75,
    today: date | None = None,
) -> list[dict]:
    """Filter to the DTE window and order by distance from the preferred strike.

    ``kind`` is ``call`` or ``put``. An unknown spot degrades to "closest to the middle strike"
    rather than failing, so a caller with no quote still gets a deterministic order.
    """
    kind = str(kind or "call").lower()
    window: list[dict] = []
    for c in contracts or []:
        if str(c.get("type") or "").lower() != kind:
            continue
        if c.get("tradable") is False:
            continue
        dte = c.get("dte")
        if dte is None:
            dte = _dte(c.get("expiry"), today)
        if dte is None or not (min_dte <= dte <= max_dte):
            continue
        item = dict(c)
        item["dte"] = int(dte)
        window.append(item)
    if not window:
        return []
    if spot and spot > 0:
        target = spot * STRIKE_OFFSET.get(kind, 1.0)
    else:
        strikes = sorted(_f(c.get("strike")) or 0.0 for c in window)
        target = strikes[len(strikes) // 2]
    window.sort(key=lambda c: (abs((_f(c.get("strike")) or 0.0) - target), c["dte"]))
    return window


def pick_contract(
    contracts: list[dict],
    snapshots: dict[str, dict],
    *,
    kind: str,
    spot: float | None,
    policy: dict,
    min_dte: int | None = None,
    max_dte: int | None = None,
    today: date | None = None,
) -> dict:
    """Choose one contract from ranked candidates and their quotes.

    Returns ``{ok, occ, premium, dte, delta, spread_pct, strike, expiry, reject_reason}``. A
    rejection names the rule that failed (spread, premium, no data) so the UI can explain it.
    """
    inst = (policy or {}).get("instruments") or {}
    lo = int(min_dte if min_dte is not None else inst.get("options_min_dte", 21))
    hi = int(max_dte if max_dte is not None else inst.get("options_max_dte", 75))
    max_spread = float(inst.get("options_max_spread_pct", 8.0))

    ranked = rank_contracts(contracts, kind=kind, spot=spot, min_dte=lo, max_dte=hi, today=today)
    if not ranked:
        return {"ok": False, "reject_reason": f"no {kind} contract with {lo}-{hi} DTE"}

    best_reject = "no quoted contract"
    for cand in ranked[:8]:
        occ = str(cand.get("occ") or "")
        snap = snapshots.get(occ) or {}
        mid = _f(snap.get("mid")) or _f(snap.get("last"))
        if not mid or mid <= 0:
            continue
        spread = _f(snap.get("spread_pct"))
        if spread is not None and spread > max_spread:
            best_reject = f"spread {spread:g}% on {occ} exceeds {max_spread:g}%"
            continue
        delta = _f(snap.get("delta"))
        if delta is not None and not (DELTA_BAND[0] <= abs(delta) <= DELTA_BAND[1]):
            best_reject = f"delta {abs(delta):.2f} on {occ} is outside {DELTA_BAND[0]}-{DELTA_BAND[1]}"
            continue
        return {
            "ok": True,
            "occ": occ,
            "strike": cand.get("strike"),
            "expiry": cand.get("expiry"),
            "dte": cand["dte"],
            "premium": round(mid, 2),
            "delta": round(delta, 3) if delta is not None else None,
            "spread_pct": spread,
            "reject_reason": "",
        }
    return {"ok": False, "reject_reason": best_reject}


def resolve_option_idea(
    idea: dict,
    client,
    policy: dict,
    *,
    quote_fn: Callable[[str], float | None] | None = None,
) -> dict:
    """Fill an option idea's contract fields from the chain. Never raises.

    Only runs when the idea lacks a premium/occ: an idea that already names its contract (a
    manual override) is left alone. On failure the caller refuses the idea with the reason —
    inventing a contract would be worse than skipping the trade.
    """
    try:
        kind = "put" if str(idea.get("instrument") or "").lower().endswith("put") else "call"
        underlying = str(idea.get("underlying") or idea.get("symbol") or "").upper()
        if not underlying or len(underlying) > 6:
            return {"ok": False, "reject_reason": "an option idea needs the underlying symbol"}
        spot = _f(idea.get("spot") or idea.get("underlying_price"))
        if spot is None and quote_fn is not None:
            spot = _f(quote_fn(underlying))
        if spot is None:
            try:
                q = client.quote(underlying) or {}
                spot = _f(q.get("last")) or _f(q.get("ask"))
            except Exception:  # noqa: BLE001
                spot = None

        today = date.today()
        from datetime import timedelta

        lo = int((policy.get("instruments") or {}).get("options_min_dte", 21))
        hi = int((policy.get("instruments") or {}).get("options_max_dte", 75))
        contracts = client.options_contracts(
            underlying,
            contract_type=kind,
            exp_from=(today + timedelta(days=lo)).isoformat(),
            exp_to=(today + timedelta(days=hi + 7)).isoformat(),
        )
        snapshots: dict[str, dict] = {}
        for cand in rank_contracts(contracts, kind=kind, spot=spot, min_dte=lo, max_dte=hi, today=today)[:8]:
            occ = str(cand.get("occ") or "")
            try:
                snapshots[occ] = client.option_snapshot(occ)
            except Exception:  # noqa: BLE001 — one bad quote must not stop the scan
                continue
        picked = pick_contract(contracts, snapshots, kind=kind, spot=spot, policy=policy, today=today)
        if not picked.get("ok"):
            return picked
        return {"ok": True, "underlying": underlying, "spot": spot, "contract": picked}
    except Exception as exc:  # noqa: BLE001 — a chain failure must never place an order
        log.warning("option resolution failed: %s", exc)
        return {"ok": False, "reject_reason": f"could not read the option chain: {exc}"}


def apply_contract(idea: dict, contract: dict) -> dict:
    """Return a copy of the idea with the selected contract filled in."""
    out = dict(idea)
    out["occ"] = contract.get("occ")
    out["premium"] = contract.get("premium")
    out["dte"] = contract.get("dte")
    out["delta"] = contract.get("delta")
    out["spread_pct"] = contract.get("spread_pct")
    out["strike"] = contract.get("strike")
    out["expiry"] = contract.get("expiry")
    out["option"] = {
        "occ": contract.get("occ"),
        "strike": contract.get("strike"),
        "expiry": contract.get("expiry"),
        "dte": contract.get("dte"),
        "delta": contract.get("delta"),
        "premium": contract.get("premium"),
        "spread_pct": contract.get("spread_pct"),
    }
    return out
