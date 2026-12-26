"""A stateful in-memory Alpaca for tests and a broker-free dev mode (review #2 Q0-0b).

The existing tests monkeypatched single calls, which is exactly how "a stop-out never closes the
ledger row" survived a green suite: no fake ever produced a *child leg fill*. This one models the
things the order lifecycle depends on:

* positions with an average entry;
* orders with legs (bracket / OCO), each with its own broker id;
* qty reservation by open sell orders, so a trim's sell is rejected until the legs are cancelled;
* a fill activity per fill (with ``order_id``/``client_order_id``);
* OCO sibling cancellation;
* a duplicate ``client_order_id`` 422;
* ``advance(price)`` which triggers stops/targets and books the fills.

Set ``AXIOM_BROKER=fake`` to run the app against it (no credentials, no network).
"""

from __future__ import annotations

import itertools
import time
from typing import Any


class FakeAlpacaError(Exception):
    """Raised with an Alpaca-shaped message (the client's own error type is not imported here)."""


class FakeAlpaca:
    """Paper-trading broker with just enough behaviour to exercise the OMS."""

    configured = True
    paper = True

    def __init__(self, *, equity: float = 100_000.0, cash: float | None = None, market_open: bool = True):
        self.equity = float(equity)
        self.cash = float(cash if cash is not None else equity)
        self.market_open = bool(market_open)
        self._positions: dict[str, dict] = {}
        self._orders: list[dict] = []
        self._activities: list[dict] = []
        self._ids = itertools.count(1)
        self._prices: dict[str, float] = {}
        self._client_ids: set[str] = set()

    # -- helpers ------------------------------------------------------------
    def _id(self, prefix: str) -> str:
        return f"{prefix}-{next(self._ids)}"

    def _price(self, symbol: str) -> float:
        return self._prices.get(str(symbol).upper(), 100.0)

    def set_price(self, symbol: str, price: float) -> None:
        self._prices[str(symbol).upper()] = float(price)

    # -- reads --------------------------------------------------------------
    def account(self) -> dict:
        return {
            "equity": self.equity,
            "cash": self.cash,
            "buying_power": self.cash,
            "portfolio_value": self.equity,
            "last_equity": self.equity,
            "pattern_day_trader": False,
        }

    def clock(self) -> dict:
        return {"is_open": self.market_open, "next_open": "", "next_close": ""}

    def quote(self, symbol: str) -> dict:
        price = self._price(symbol)
        return {"symbol": str(symbol).upper(), "last": price, "bid": price, "ask": price}

    def positions(self) -> list[dict]:  # type: ignore[no-redef]
        return [dict(p) for p in self._positions.values()]

    def orders(self, status: str = "all", limit: int = 50, nested: bool = False, **kw: Any) -> list[dict]:
        rows = list(self._orders)
        if status == "open":
            rows = [o for o in rows if o.get("status") in ("new", "accepted", "held", "pending_new", "partially_filled")]
        elif status not in ("all", ""):
            rows = [o for o in rows if o.get("status") == status]
        out = []
        for order in rows[-limit:]:
            item = dict(order)
            if not nested:
                item.pop("legs", None)
            out.append(item)
        return out

    def activities(self, activity_types: str = "FILL", limit: int = 100, **kw: Any) -> list[dict]:
        return [dict(a) for a in self._activities[-limit:]]

    # -- writes -------------------------------------------------------------
    def place_order(
        self,
        *,
        symbol: str,
        qty: float,
        side: str,
        order_type: str = "market",
        time_in_force: str = "gtc",
        limit_price: float | None = None,
        stop_price: float | None = None,
        take_profit: float | None = None,
        stop_loss: float | None = None,
        order_class: str | None = None,
        client_order_id: str | None = None,
        **_ignored: Any,
    ) -> dict:
        symbol = str(symbol).upper()
        cid = str(client_order_id or self._id("cid"))
        if cid in self._client_ids:
            raise FakeAlpacaError("Alpaca 422: client_order_id must be unique")
        self._client_ids.add(cid)
        if not self.market_open and order_type == "market":
            # Mirrors the real broker accepting it for the next session; the OMS queues instead.
            pass
        qty = float(qty)
        side = str(side).lower()
        if side == "sell":
            held = float(self._positions.get(symbol, {}).get("qty") or 0)
            reserved = sum(
                float(o.get("qty") or 0)
                for o in self._orders
                if o.get("symbol") == symbol and o.get("side") == "sell" and o.get("status") in ("new", "accepted", "held")
            )
            if qty > max(0.0, held - reserved):
                raise FakeAlpacaError("Alpaca 403: insufficient qty available (legs reserve the position)")

        order_id = self._id("order")
        status = "accepted"
        if order_type == "market":
            status = "filled"
        elif order_type == "limit" and limit_price is not None:
            # Marketable limit: buy at/above the last, sell at/below it.
            last = self._price(symbol)
            if (side == "buy" and float(limit_price) >= last) or (side == "sell" and float(limit_price) <= last):
                status = "filled"
        order = {
            "id": order_id,
            "client_order_id": cid,
            "symbol": symbol,
            "qty": qty,
            "filled_qty": qty if status == "filled" else 0.0,
            "side": side,
            "type": order_type,
            "order_class": order_class,
            "limit_price": limit_price,
            "stop_price": stop_price,
            "status": status,
            "time_in_force": time_in_force,
            "submitted_at": time.time(),
            "legs": [],
        }
        legs = []
        if stop_loss is not None or take_profit is not None:
            if stop_loss is not None:
                legs.append(
                    {
                        "id": self._id("leg"),
                        "client_order_id": self._id("legcid"),
                        "side": "sell",
                        "type": "stop",
                        "qty": qty,
                        "stop_price": float(stop_loss),
                        "status": "held" if status == "filled" else "new",
                    }
                )
            if take_profit is not None:
                legs.append(
                    {
                        "id": self._id("leg"),
                        "client_order_id": self._id("legcid"),
                        "side": "sell",
                        "type": "limit",
                        "qty": qty,
                        "limit_price": float(take_profit),
                        "status": "held" if status == "filled" else "new",
                    }
                )
            order["legs"] = legs
        self._orders.append(order)
        if status == "filled":
            self._fill(order, qty, limit_price if order_type == "limit" else self._price(symbol))
        return {**order}

    def _fill(self, order: dict, qty: float, price: float | None) -> None:
        symbol = order["symbol"]
        side = order["side"]
        price = float(price or self._price(symbol))
        order["filled_qty"] = qty
        order["filled_avg_price"] = price
        pos = self._positions.get(symbol)
        if side == "buy":
            if pos is None:
                self._positions[symbol] = {
                    "symbol": symbol,
                    "qty": qty,
                    "avg_entry_price": price,
                    "current_price": price,
                    "market_value": qty * price,
                    "unrealized_pl": 0.0,
                    "side": "long",
                }
            else:
                total = float(pos["qty"]) + qty
                pos["avg_entry_price"] = (float(pos["qty"]) * float(pos["avg_entry_price"]) + qty * price) / total
                pos["qty"] = total
                pos["current_price"] = price
                pos["market_value"] = total * price
            self.cash -= qty * price
        else:
            if pos is not None:
                remaining = float(pos["qty"]) - qty
                if remaining <= 0:
                    self._positions.pop(symbol, None)
                else:
                    pos["qty"] = remaining
                    pos["market_value"] = remaining * price
                    pos["current_price"] = price
            self.cash += qty * price
        self.equity = self.cash + sum(float(p["qty"]) * float(p.get("current_price") or 0) for p in self._positions.values())
        self._activities.append(
            {
                "id": self._id("fill"),
                "activity_type": "FILL",
                "symbol": symbol,
                "side": side,
                "qty": qty,
                "price": price,
                "order_id": order["id"],
                "client_order_id": order["client_order_id"],
                "transaction_time": time.time(),
            }
        )
        # A filled parent fills its legs' reservations; the legs now protect the position.
        for leg in order.get("legs") or []:
            if leg.get("status") == "new":
                leg["status"] = "held"

    def cancel_order(self, order_id: str) -> dict:
        # A bracket's children are addressable by their own id even though they live inside
        # the parent's `legs` array. Real Alpaca cancels a child leg directly; the fake must
        # too, or every protective-leg cancellation looks like a 404.
        for parent in self._orders:
            for leg in parent.get("legs") or []:
                if leg.get("id") == order_id:
                    if leg.get("status") in ("new", "held"):
                        leg["status"] = "canceled"
                    return {"ok": True}
        for order in self._orders:
            if order["id"] != order_id:
                continue
            if order.get("order_class") == "oco":
                # Cancelling one OCO leg cancels its sibling (the probe documents this).
                for sibling in self._orders:
                    if sibling.get("order_class") == "oco" and sibling is not order and sibling.get("status") in ("new", "held"):
                        sibling["status"] = "canceled"
            # Cancelling a bracket/OCO parent must release its child legs too, or they stay
            # live at the fake and fire after the position has been re-protected (Q3-2).
            for leg in order.get("legs") or []:
                if leg.get("status") in ("new", "held"):
                    leg["status"] = "canceled"
            order["status"] = "canceled"
            return {"ok": True}
        raise FakeAlpacaError("Alpaca 404: order not found")

    def replace_order(self, order_id: str, **changes: Any) -> dict:
        for order in self._orders:
            if order["id"] != order_id:
                continue
            if "qty" in changes and changes["qty"] is not None:
                order["qty"] = float(changes["qty"])
            if changes.get("stop_price") is not None:
                order["stop_price"] = float(changes["stop_price"])
            if changes.get("limit_price") is not None:
                order["limit_price"] = float(changes["limit_price"])
            return {**order}
        raise FakeAlpacaError("Alpaca 404: order not found")

    def close_position(self, symbol: str) -> dict:
        symbol = str(symbol).upper()
        pos = self._positions.get(symbol)
        if pos is None:
            raise FakeAlpacaError("Alpaca 404: position not found")
        qty = float(pos["qty"])
        order = {
            "id": self._id("order"),
            "client_order_id": self._id("cid"),
            "symbol": symbol,
            "qty": qty,
            "side": "sell",
            "type": "market",
            "status": "filled",
            "time_in_force": "gtc",
        }
        self._orders.append(order)
        self._fill(order, qty, self._price(symbol))
        return {"ok": True, "symbol": symbol}

    # -- simulation ---------------------------------------------------------
    def advance(self, symbol: str, price: float) -> list[dict]:
        """Move the price and trigger any held stop/target legs. Returns the fills."""
        symbol = str(symbol).upper()
        self.set_price(symbol, price)
        pos = self._positions.get(symbol)
        if pos:
            pos["current_price"] = float(price)
            pos["market_value"] = float(pos["qty"]) * float(price)
        fired: list[dict] = []
        for order in list(self._orders):
            if order.get("symbol") != symbol:
                continue
            if order.get("status") == "canceled":
                continue
            for leg in order.get("legs") or []:
                if leg.get("status") not in ("new", "held"):
                    continue
                stop = leg.get("stop_price")
                target = leg.get("limit_price")
                hit = (stop is not None and float(price) <= float(stop)) or (
                    target is not None and float(price) >= float(target)
                )
                if not hit:
                    continue
                qty = float(leg.get("qty") or order.get("qty") or 0)
                leg["status"] = "filled"
                # A protective leg completing is the parent OCO/bracket completing; the sibling
                # is cancelled by the broker and the parent is no longer open.
                order["status"] = "filled"
                for sibling in order.get("legs") or []:
                    if sibling is not leg and sibling.get("status") in ("new", "held"):
                        sibling["status"] = "canceled"
                fill_order = {
                    "id": leg["id"],
                    "client_order_id": leg.get("client_order_id") or "",
                    "symbol": symbol,
                    "side": "sell",
                    "qty": qty,
                }
                self._fill(fill_order, qty, stop if stop is not None else target)
                fired.append(self._activities[-1])
        return fired
