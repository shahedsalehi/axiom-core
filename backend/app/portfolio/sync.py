"""Broker sync & reconciliation v2 (review #2 Q0-4/Q1-3).

The ledger is only useful if it agrees with the broker, and the first version did not:

* fills were attributed **only** by our ``axm-`` client id, but bracket/OTO child legs get
  broker-generated ids — so every stop-out and target hit was invisible, the row stayed open and
  open risk only ever grew;
* a partial sell closed the row;
* a filled *pending* entry was re-imported and could reset its bucket.

Now every order row (including legs, recorded at placement) maps a fill to its position by
client id **or** broker id; partial fills accumulate; the row closes only when the net quantity
reaches zero. Disagreements are reported, never silently repaired.
"""

from __future__ import annotations

import logging

from .ledger import LedgerStore
from .policy import bucket_of, load as load_policy

log = logging.getLogger("axiom.portfolio.sync")

_ENTRY_ROLES = {"buy": "entry", "sell": "exit"}
_DEAD_ORDER_STATUSES = frozenset(
    {"canceled", "cancelled", "done_for_day", "expired", "filled", "rejected", "replaced"}
)


def _orders_with_nested(client, *, status: str, limit: int) -> list[dict]:
    try:
        return client.orders(status=status, limit=limit, nested=True) or []
    except TypeError:
        return client.orders(status=status, limit=limit) or []


def _flatten_orders(parents: list[dict]) -> list[dict]:
    flat: list[dict] = []
    seen_ids: set[str] = set()
    for parent in parents:
        parent_symbol = str(parent.get("symbol") or "").upper()
        candidates = [parent]
        if parent.get("legs"):
            candidates.extend(parent.get("legs") or [])
        for leg in candidates:
            oid = str(leg.get("id") or "")
            if oid:
                if oid in seen_ids:
                    continue
                seen_ids.add(oid)
            flat.append({**leg, "symbol": str(leg.get("symbol") or parent_symbol).upper()})
    return flat


def _safe(fn, default=None):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 — one failed call must not stop the sync
        log.warning("broker sync step failed: %s", exc)
        return default


def _row_for_fill(fill: dict, store: LedgerStore) -> str:
    """Find the position a fill belongs to: our client id first, then the broker order id."""
    cid = str(fill.get("client_order_id") or "")
    row_id = store.ledger_id_for_order(cid) if cid else ""
    if row_id:
        return row_id
    oid = str(fill.get("order_id") or fill.get("broker_order_id") or "")
    if oid:
        return store.ledger_id_for_broker_order(oid)
    return ""


def sync_alpaca(
    client,
    ledger: LedgerStore | None = None,
    *,
    account_mode: str = "paper",
    owner_user: str = "",
) -> dict:
    """Reconcile the ledger with an Alpaca account. Returns a summary, never raises."""
    store = ledger or LedgerStore()
    policy = load_policy(owner_user)
    summary: dict = {
        "account_mode": account_mode,
        "equity": None,
        "positions": 0,
        "imported": 0,
        "updated": 0,
        "ledger_missing_at_broker": [],
        "unprotected": [],
        "orders_linked": 0,
        "fills_applied": 0,
        "realized_pl": 0.0,
        "closed_by_fill": [],
        "cancelled_entries": [],
        "issues": [],
        "errors": [],
    }

    account = _safe(lambda: client.account())
    if account:
        summary["equity"] = account.get("equity")

    positions = _safe(lambda: client.positions(), []) or []
    summary["positions"] = len(positions)
    broker_syms = {str(p.get("symbol") or "").upper() for p in positions}
    rows = [
        r
        for r in store.list(status=None, limit=2000)
        if r.get("broker") == "alpaca"
        and r.get("account_mode") == account_mode
        and str(r.get("status")) in ("open", "pending", "closing")
    ]
    by_symbol: dict[str, list[dict]] = {}
    for r in rows:
        by_symbol.setdefault(str(r["symbol"]), []).append(r)
    # One symbol can legitimately have two ledger rows (a core sleeve and a swing tranche).
    # The old map kept only the last, so the first row silently kept a stale quantity.
    ambiguous = {sym for sym, group in by_symbol.items() if len(group) > 1}
    existing = {sym: group[0] for sym, group in by_symbol.items()}
    if ambiguous:
        summary["ambiguous_symbols"] = sorted(ambiguous)

    for pos in positions:
        sym = str(pos.get("symbol") or "").upper()
        if not sym:
            continue
        qty = abs(float(pos.get("qty") or 0))
        avg = pos.get("avg_entry_price")
        if sym in ambiguous:
            ledger_qty = sum(abs(float(r.get("qty") or 0)) for r in by_symbol[sym])
            if abs(ledger_qty - qty) > 1e-6:
                summary["issues"].append(
                    {"kind": "ambiguous_symbol", "symbol": sym, "broker_qty": qty, "ledger_qty": ledger_qty}
                )
            continue
        row = existing.get(sym)
        if row is None:
            store.open(
                symbol=sym,
                qty=qty,
                avg_entry=avg,
                bucket=bucket_of(sym, policy),
                broker="alpaca",
                account_mode=account_mode,
                tradable=True,
                status="open",
                owner_user=owner_user,
                extra={"source": "broker_sync", "current_price": pos.get("current_price")},
            )
            summary["imported"] += 1
            continue
        # Reconcile the quantity/price only. Bucket, setup and thesis are OUR bookkeeping and
        # must never be rewritten by a sync (F5); only a zero-qty pending row opens up.
        if row.get("status") == "pending" and qty > 0:
            store.add_fill(row["id"], qty, avg)
        elif row.get("status") == "open":
            store.update(row["id"], qty=qty, avg_entry=avg)
        summary["updated"] += 1

    raw_open = _safe(lambda: _orders_with_nested(client, status="open", limit=500), []) or []
    all_orders = _safe(lambda: _orders_with_nested(client, status="all", limit=200), []) or []
    # A bracket's stop/target are children of the parent order, and a filled bracket's stop
    # leg is `held` (not `open`). Flatten both `open` and `all` with `nested=True`, deduplicate
    # by broker id, and ignore only terminal statuses so protected positions never look naked.
    flattened = _flatten_orders(list(raw_open) + list(all_orders))
    stop_symbols: set[str] = set()
    for order in flattened:
        sym = str(order.get("symbol") or "").upper()
        status_lower = str(order.get("status") or "").lower()
        is_live = status_lower not in _DEAD_ORDER_STATUSES
        if is_live and (order.get("stop_price") or (order.get("type") or "").lower().startswith("stop")):
            if sym:
                stop_symbols.add(sym)
        if not is_live:
            continue
        cid = str(order.get("client_order_id") or "")
        oid = str(order.get("id") or "")
        row_id = store.ledger_id_for_order(cid) if cid.startswith("axm-") else store.ledger_id_for_broker_order(oid)
        if not row_id:
            continue
        role = "stop" if order.get("stop_price") else _ENTRY_ROLES.get((order.get("side") or "").lower(), "entry")
        store.add_order(
            row_id,
            cid or f"broker-{oid}",
            role=role,
            qty=float(order.get("qty") or 0),
            price=order.get("limit_price") or order.get("stop_price"),
            status=str(order.get("status") or "open"),
            broker_order_id=oid,
            raw=order,
        )
        summary["orders_linked"] += 1

    # Entry orders that the broker cancelled/expired/rejected: the position never opened.
    dead = {
        str(o.get("id")): str(o.get("status"))
        for o in all_orders
        if str(o.get("status") or "").lower() in ("canceled", "cancelled", "expired", "rejected")
    }
    for row in rows:
        if str(row.get("status")) not in ("pending", "open"):
            continue
        for order in store.orders(row["id"]):
            if str(order.get("role")) != "entry":
                continue
            oid = str(order.get("broker_order_id") or "")
            if oid and dead.get(oid) and float(row.get("qty") or 0) <= 0:
                store.update(row["id"], status="cancelled")
                store.record_event(row["id"], "cancelled", {"broker_status": dead[oid]})
                summary["cancelled_entries"].append(row.get("symbol"))
                break

    fills = _safe(lambda: client.activities("FILL", limit=100), []) or []
    broker_qty = {
        str(p.get("symbol") or "").upper(): abs(float(p.get("qty") or 0)) for p in positions
    }
    sell_fills: dict[str, list[tuple[float, float]]] = {}
    for fill in fills:
        row_id = _row_for_fill(fill, store)
        if not row_id:
            continue
        qty = abs(float(fill.get("qty") or 0))
        price = fill.get("price")
        cid = str(fill.get("client_order_id") or "")
        previous = store.order(cid) if cid else None
        if cid:
            store.mark_filled(cid, filled_qty=qty, price=price)
        summary["fills_applied"] += 1
        if str(fill.get("side") or "").lower() == "sell":
            if price is not None:
                sell_fills.setdefault(row_id, []).append((qty, float(price)))
            else:
                sell_fills.setdefault(row_id, [])
            symbol = str(fill.get("symbol") or "").upper()
            # An asynchronous trim fill: its P&L was not realised when the order was sent.
            # Skip when the position is gone — `store.close` below realises the whole row then —
            # and skip a fill we already applied, so a repeated activity feed cannot double-book.
            if (
                previous
                and previous.get("role") == "trim"
                and previous.get("status") != "filled"
                and price
                and qty
                and broker_qty.get(symbol, 0) > 0
            ):
                realized = store.realize_fifo(row_id, qty, float(price))
                store.record_event(row_id, "realized", {"qty": qty, "price": price, "realized_pl": realized})
                summary["realized_pl"] = round(summary.get("realized_pl", 0.0) + realized, 2)

    # Quantities come from the broker's positions (authoritative and idempotent); fills are used
    # only to close a row whose position is gone, using quantity-weighted VWAP across partial exits.
    for row_id, fills_list in sell_fills.items():
        row = store.get(row_id) or {}
        if str(row.get("status")) not in ("open", "pending", "closing"):
            continue
        symbol = str(row.get("symbol") or "").upper()
        if broker_qty.get(symbol, 0) > 0:
            continue  # a partial exit; the position reconciliation already set the new qty
        total_qty = sum(q for q, _ in fills_list if q > 0)
        if total_qty > 0:
            avg_exit: float | None = sum(q * p for q, p in fills_list if q > 0) / total_qty
        elif fills_list:
            avg_exit = fills_list[-1][1]
        else:
            avg_exit = None
        store.close(row_id, avg_exit=avg_exit, exit_reason="broker_fill")
        summary["closed_by_fill"].append(symbol)

    for row in store.list(status="open", limit=1000):
        if row.get("broker") != "alpaca" or row.get("account_mode") != account_mode:
            continue
        if not row.get("tradable", True):
            continue
        if row.get("stop_plan") and row["symbol"] not in stop_symbols:
            summary["unprotected"].append(row["symbol"])
            summary["issues"].append({"kind": "no_live_stop", "symbol": row["symbol"], "ledger_id": row["id"]})
            store.record_event(row["id"], "alert", {"issue": "no_live_stop"})

    # Missing at the broker is evaluated LAST: a row closed by a fill this pass is not missing,
    # it is finished (review #2 F6 turned every stop-out into a permanent false alarm).
    for sym, row in existing.items():
        current = store.get(row["id"]) or {}
        if sym in broker_syms or str(current.get("status")) != "open":
            continue
        summary["ledger_missing_at_broker"].append(sym)
        summary["issues"].append({"kind": "missing_at_broker", "symbol": sym, "ledger_id": row["id"]})
        store.record_event(row["id"], "reconcile", {"issue": "missing_at_broker"})

    try:
        store.record_issues(summary["issues"])
    except Exception:  # noqa: BLE001 — issue bookkeeping must not fail a sync
        log.debug("could not record reconcile issues")

    # Q3-2: an entry filled asynchronously still needs its scale-out tranches.
    for row in store.list(status="open", limit=1000):
        targets = row.get("targets") or []
        if len(targets) < 2:
            continue
        if any(e.get("kind") == "scaleouts" for e in store.events(row["id"], limit=50)):
            continue
        try:
            from ..execution.scaleouts import arm

            arm(row, targets, client=client, ledger=store)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not arm scale-outs for %s: %s", row.get("symbol"), exc)

    return summary


def reconcile_report(summary: dict) -> str:
    """One-line human summary of a sync, for a digest or the Today page."""
    parts = [
        f"{summary.get('positions', 0)} broker position(s)",
        f"{summary.get('imported', 0)} imported",
        f"{summary.get('updated', 0)} updated",
        f"{summary.get('fills_applied', 0)} fill(s)",
    ]
    if summary.get("closed_by_fill"):
        parts.append("closed by fill: " + ", ".join(summary["closed_by_fill"]))
    if summary.get("cancelled_entries"):
        parts.append("cancelled entries: " + ", ".join(str(s) for s in summary["cancelled_entries"]))
    if summary.get("ledger_missing_at_broker"):
        parts.append("missing at broker: " + ", ".join(summary["ledger_missing_at_broker"]))
    if summary.get("unprotected"):
        parts.append("NO LIVE STOP: " + ", ".join(summary["unprotected"]))
    return "; ".join(parts)
