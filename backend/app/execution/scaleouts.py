"""Scale-out exits (review #2 Q3-2).

A bracket order has exactly one take-profit leg, so a plan with two targets had to either ignore
the second or place it as a separate order that reserves the same shares. The correct shape is one
**OCO per tranche**: each tranche carries its own target *and* a stop for its own quantity. The
stops sum to the position, so a full stop-out still exits everything; a first target fill cancels
only that tranche's stop, and the rest stays protected.

`arm()` is called after the entry fills (submit handles a synchronous fill; sync handles the async
case). It is idempotent: once armed, the ledger doc records it.
"""

from __future__ import annotations

import logging
import math

log = logging.getLogger("axiom.execution.scaleouts")


def tranches(targets: list[dict], qty: float) -> list[dict]:
    """Split ``qty`` across targets by their fraction (the last gets the remainder)."""
    if not targets or qty <= 0:
        return []
    out: list[dict] = []
    remaining = int(qty)
    for i, target in enumerate(targets):
        price = target.get("price") if isinstance(target, dict) else target
        try:
            price = float(price)
        except (TypeError, ValueError):
            continue
        frac = target.get("fraction") if isinstance(target, dict) else None
        try:
            frac = float(frac) if frac else 1.0 / max(1, len(targets))
        except (TypeError, ValueError):
            frac = 1.0 / max(1, len(targets))
        if remaining <= 0:
            break
        shares = int(math.floor(qty * frac)) if i < len(targets) - 1 else remaining
        shares = max(1, min(shares, remaining))
        remaining -= shares
        out.append({"price": price, "qty": shares, "fraction": round(frac, 4)})
    return [t for t in out if t["qty"] > 0]


def arm(row: dict, targets: list[dict], *, client, ledger, intent_id: str = "") -> dict:
    """Replace the single target leg with one OCO per tranche. Returns a summary."""
    from .oms import _protective_legs, _record_legs, order_key

    ledger_id = str(row.get("id") or "")
    symbol = str(row.get("symbol") or "").upper()
    stop = row.get("stop_plan")
    qty = abs(float(row.get("qty") or 0))
    if not ledger_id or not symbol or not stop or qty <= 0:
        return {"status": "skipped", "reason": "missing ledger id, symbol, stop or quantity"}
    if str(row.get("instrument") or "").lower() in ("option", "options") or row.get("contracts"):
        return {"status": "skipped", "reason": "options exit at the target or expiry; no tranche OCO"}
    parts = tranches(targets, qty)
    if len(parts) < 2:
        return {"status": "skipped", "reason": "a single target is already the bracket's take-profit"}

    try:
        existing = _protective_legs(client, symbol)
    except Exception as exc:  # noqa: BLE001 — unknown must not become "no legs"
        return {"status": "refused", "reason": f"could not read the broker's open orders: {exc}"}
    cancelled: list[str] = []
    cancel_errors: list[str] = []
    for leg in existing:
        try:
            client.cancel_order(str(leg.get("id")))
            cancelled.append(str(leg.get("id")))
        except Exception as exc:  # noqa: BLE001
            cancel_errors.append(f"{leg.get('id')}: {exc}")
    if cancel_errors:
        # A leg that could not be cancelled still reserves its shares. Placing tranches now
        # would be rejected (or worse, leave an uncovered remainder); let the guard restore
        # protection and report the failure instead.
        return {
            "status": "refused",
            "reason": "could not cancel every protective leg: " + "; ".join(cancel_errors),
            "cancelled_legs": cancelled,
            "stop_restored": False,
        }

    placed_tranches = []
    for index, part in enumerate(parts):
        cid = order_key(ledger_id, "scaleout", index, intent_id or "")
        try:
            placed = client.place_order(
                symbol=symbol,
                qty=part["qty"],
                side="sell",
                order_type="limit",
                limit_price=part["price"],
                time_in_force="gtc",
                stop_loss=float(stop),
                take_profit=part["price"],
                order_class="oco",
                client_order_id=cid,
            )
        except Exception as exc:  # noqa: BLE001 — one tranche failing must not lose the rest
            log.warning("scale-out tranche %s failed for %s: %s", index, symbol, exc)
            continue
        ledger.add_order(
            ledger_id,
            cid,
            role=f"target_{index + 1}",
            qty=part["qty"],
            price=part["price"],
            status="new",
            broker_order_id=str(placed.get("id") or ""),
            raw=placed,
        )
        _record_legs(ledger, ledger_id, placed, part["qty"])
        placed_tranches.append({**part, "order_id": placed.get("id")})

    # The old stop was cancelled to free the shares. Whatever the tranche OCOs do not cover
    # must get a stop back in the same pass, or a failed placement leaves the position naked.
    protected = sum(int(t["qty"]) for t in placed_tranches)
    missing = int(qty) - protected
    restored_stop = None
    if missing > 0:
        cid = order_key(ledger_id, "scaleout_stop", missing, intent_id or "")
        try:
            restored_stop = client.place_order(
                symbol=symbol,
                qty=missing,
                side="sell",
                order_type="stop",
                stop_price=float(stop),
                time_in_force="gtc",
                client_order_id=cid,
            )
            ledger.add_order(
                ledger_id,
                cid,
                role="stop",
                qty=missing,
                price=float(stop),
                status="new",
                broker_order_id=str(restored_stop.get("id") or ""),
                raw=restored_stop,
            )
        except Exception as exc:  # noqa: BLE001
            log.error("could not restore protection for %s after scale-out: %s", symbol, exc)

    if not placed_tranches:
        return {
            "status": "refused",
            "reason": "no tranche could be placed",
            "stop_restored": bool(restored_stop),
        }
    ledger.record_event(
        ledger_id,
        "scaleouts",
        {
            "tranches": placed_tranches,
            "cancelled_legs": cancelled,
            "restored_stop": (restored_stop or {}).get("id"),
        },
    )
    return {
        "status": "armed",
        "tranches": placed_tranches,
        "cancelled_legs": cancelled,
        "total_qty": protected,
        "stop_restored": bool(restored_stop),
    }
