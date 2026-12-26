"""Alpaca broker adapter (feature #27).

Wraps the existing AlpacaClient (app.data.alpaca) and, for the paper broker,
the PaperBook ledger (app.data.paper) as a second source of truth for
positions, orders and cash. Rows are mapped to the canonical shapes from
.base. This is a thin READ-ONLY layer — order placement and execution stay on
the existing /api/alpaca endpoints.
"""

from __future__ import annotations

import time
from typing import Any

from .base import BrokerAdapter, _created_key, _num, normalize_order, normalize_position


def _mark(entry: dict) -> float | None:
    """Best available mark for a PaperBook entry: live quote else last close."""
    live = _num(entry.get("live_price"))
    if live is not None:
        return live
    return _num(entry.get("last_close"))


class AlpacaBrokerAdapter(BrokerAdapter):
    """Alpaca live (paper=False) or paper (paper=True) broker.

    The paper broker additionally merges the PaperBook ledger (strategy
    tracking) as a second source of truth. If no Alpaca credentials are
    configured the adapter still exists in the registry but reports a
    graceful "not configured" state — it never raises.
    """

    def __init__(self, paper: bool = False, client: Any = None) -> None:
        self.paper = bool(paper)
        self.name = "alpaca-paper" if self.paper else "alpaca-live"
        if client is not None:
            self._client = client
        else:
            from ..data.alpaca import make_client

            self._client = make_client(paper=self.paper)

    @property
    def configured(self) -> bool:
        return bool(getattr(self._client, "configured", False))

    def account(self) -> dict:
        try:
            acct = self._client.account()
            if not acct:
                return {"broker": self.name, "status": "empty", "note": "no account data"}
            return {**acct, "broker": self.name}
        except Exception as exc:  # noqa: BLE001
            return {"broker": self.name, "status": "error", "note": f"account unavailable: {exc}"}

    def _paper_entries(self) -> list[dict]:
        if not self.paper:
            return []
        try:
            from ..data.paper import paper_book

            return paper_book().list() or []
        except Exception:  # noqa: BLE001
            return []

    def positions(self) -> list[dict]:
        out: list[dict] = []
        try:
            raw = self._client.positions()
            for p in raw or []:
                out.append(
                    normalize_position(
                        {
                            "symbol": p.get("symbol"),
                            "qty": p.get("qty"),
                            "avg_price": p.get("avg_entry_price"),
                            "market_value": p.get("market_value"),
                            "unrealized_pl": p.get("unrealized_pl"),
                            "currency": "USD",
                            "updated_at": None,
                        },
                        broker=self.name,
                    )
                )
        except Exception:  # noqa: BLE001
            pass
        for e in self._paper_entries():
            qty = _num(e.get("qty")) or 0.0
            if abs(qty) <= 1e-9:
                continue  # flat / never-entered entries are NOT open positions
            mark = _mark(e)
            mv = qty * mark if (qty and mark) else None
            out.append(
                normalize_position(
                    {
                        "symbol": e.get("symbol"),
                        "qty": qty,
                        "avg_price": e.get("avg_cost"),
                        "market_value": mv,
                        "unrealized_pl": e.get("unrealized_pnl"),
                        "currency": "USD",
                        "updated_at": e.get("last_sync_at"),
                    },
                    broker=self.name,
                )
            )
        # Dedupe by symbol within this broker — Alpaca wins, PaperBook fills gaps.
        seen: dict[str, dict] = {}
        for p in out:
            seen.setdefault(p["symbol"], p)
        return list(seen.values())

    def orders(self, limit: int = 50) -> list[dict]:
        out: list[dict] = []
        try:
            raw = self._client.orders(status="all", limit=limit)
            for o in raw or []:
                out.append(
                    normalize_order(
                        {
                            "id": o.get("id"),
                            "symbol": o.get("symbol"),
                            "side": o.get("side"),
                            "type": o.get("type"),
                            "qty": o.get("qty") or o.get("filled_qty"),
                            "filled_qty": o.get("filled_qty"),
                            "avg_fill_price": o.get("filled_avg_price"),
                            "limit_price": o.get("limit_price"),
                            "status": o.get("status") or "new",
                            "created": o.get("submitted_at") or o.get("created_at") or o.get("filled_at"),
                            "commission": None,
                        },
                        broker=self.name,
                    )
                )
        except Exception:  # noqa: BLE001
            pass
        for e in self._paper_entries()[:limit]:
            qty = _num(e.get("qty")) or 0.0
            if abs(qty) <= 1e-9:
                continue  # flat entries must NOT become qty-0 "new" orders
            failed = bool(e.get("error"))
            out.append(
                normalize_order(
                    {
                        "id": "paper-" + str(e.get("id") or ""),
                        "symbol": e.get("symbol"),
                        "side": "buy" if qty >= 0 else "sell",
                        "type": "market",
                        "qty": abs(qty),
                        "filled_qty": abs(qty),
                        "avg_fill_price": e.get("avg_cost"),
                        "limit_price": None,
                        "status": "failed" if failed else "filled",
                        # paper entries carry a real epoch timestamp; fall back
                        # to the sync time so ordering is always deterministic
                        "created": e.get("created_at") or e.get("last_sync_at") or time.time(),
                        "commission": None,
                        "source": "paper-book",
                    },
                    broker=self.name,
                )
            )
        # Dedupe by order id — Alpaca fills win over synthesized paper rows.
        seen: dict[str, dict] = {}
        for o in out:
            seen.setdefault(o.get("id") or "", o)
        out = list(seen.values())
        out.sort(key=lambda o: _created_key(o.get("created")), reverse=True)
        return out[:limit]

    def cash(self) -> dict:
        """Alpaca account cash only. Paper-book capital is reported separately
        as ``paper_equity`` (sum of per-entry NAV) — never summed with the
        account cash, since every paper entry is seeded with its own
        initial_capital."""
        alpaca_cash = 0.0
        try:
            acct = self._client.account()
            if isinstance(acct, dict) and acct.get("cash") is not None:
                alpaca_cash = _num(acct["cash"]) or 0.0
        except Exception:  # noqa: BLE001
            pass
        entries = self._paper_entries()
        book_equity = 0.0
        for e in entries:
            eq = _num(e.get("paper_equity"))
            if eq is None:
                qty = _num(e.get("qty")) or 0.0
                mark = _mark(e) or 0.0
                eq = (_num(e.get("cash")) or 0.0) + qty * mark
            book_equity += eq or 0.0
        out = {"broker": self.name, "cash": round(alpaca_cash, 2), "currency": "USD"}
        if self.paper:
            out["paper_equity"] = round(book_equity, 2)
            out["paper_entries"] = len(entries)
        return out

    # -- write surface (plan P5-5) -------------------------------------------
    # This adapter was read-only, which is why the OMS talked to AlpacaClient directly and a
    # second broker would have needed a second order path. These delegate to the same client the
    # OMS uses, so the interface and the implementation cannot disagree.

    def submit(self, order: dict) -> dict:
        return self._client.place_order(
            symbol=order["symbol"],
            qty=order["qty"],
            side=order.get("side") or order.get("action") or "buy",
            order_type=order.get("order_type", "market"),
            time_in_force=order.get("time_in_force") or "gtc",
            limit_price=order.get("limit_price"),
            stop_price=order.get("stop_price"),
            take_profit=order.get("take_profit"),
            stop_loss=order.get("stop_loss"),
            order_class=order.get("order_class"),
            client_order_id=order.get("client_order_id"),
        )

    def cancel(self, order_id: str) -> dict:
        return self._client.cancel_order(order_id)

    def replace(self, order_id: str, **changes: Any) -> dict:
        return self._client.replace_order(order_id, **changes)

    def activities(self, activity_types: str = "FILL", limit: int = 100) -> list[dict]:
        try:
            return self._client.activities(activity_types=activity_types, limit=limit)
        except Exception:  # noqa: BLE001 — the adapter contract is "never raises"
            return []