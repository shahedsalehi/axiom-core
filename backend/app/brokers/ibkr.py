"""Interactive Brokers (IBKR) Client Portal Gateway adapter (v0.3)."""

from __future__ import annotations

import os
from typing import Any

from ..data import http_client
from .base import BrokerAdapter, _num, normalize_order, normalize_position


class IBKRBrokerAdapter(BrokerAdapter):
    """IBKR Client Portal Gateway REST adapter (US & Canadian equities/ETFs/options)."""

    name = "ibkr"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        account_id: str | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = (
            base_url if base_url is not None else os.environ.get("AXIOM_IBKR_BASE_URL", "")
        ).rstrip("/")
        self.account_id = (
            account_id if account_id is not None else os.environ.get("AXIOM_IBKR_ACCOUNT_ID", "")
        ).strip()
        self.timeout = float(timeout)

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.account_id)

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def account(self) -> dict:
        if not self.configured:
            return {"broker": self.name, "status": "empty", "note": "IBKR not configured"}
        try:
            resp = http_client.get(
                self._url(f"/v1/api/portfolio/{self.account_id}/summary"),
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json() or {}
            nlv = _num((data.get("netliquidation") or {}).get("amount") if isinstance(data.get("netliquidation"), dict) else data.get("netliquidation"))
            cash_val = _num((data.get("totalcashvalue") or {}).get("amount") if isinstance(data.get("totalcashvalue"), dict) else data.get("totalcashvalue"))
            bp = _num((data.get("buyingpower") or {}).get("amount") if isinstance(data.get("buyingpower"), dict) else data.get("buyingpower"))
            return {
                "broker": self.name,
                "status": "ok",
                "account_number": self.account_id,
                "currency": str(data.get("baseCurrency") or "USD"),
                "equity": nlv or 0.0,
                "cash": cash_val or 0.0,
                "buying_power": bp or 0.0,
            }
        except Exception as exc:  # noqa: BLE001
            return {"broker": self.name, "status": "error", "note": f"IBKR unavailable: {exc}"}

    def positions(self) -> list[dict]:
        if not self.configured:
            return []
        try:
            resp = http_client.get(
                self._url(f"/v1/api/portfolio/{self.account_id}/positions/0"),
                timeout=self.timeout,
            )
            resp.raise_for_status()
            rows = resp.json()
            if not isinstance(rows, list):
                return []
            return [
                normalize_position(
                    {
                        "symbol": r.get("contractDesc") or r.get("ticker"),
                        "qty": r.get("position"),
                        "avg_price": r.get("avgCost") or r.get("avgPrice"),
                        "market_value": r.get("mktValue"),
                        "unrealized_pl": r.get("unrealizedPnl"),
                        "currency": r.get("currency") or "USD",
                        "updated_at": None,
                    },
                    broker=self.name,
                )
                for r in rows
            ]
        except Exception:  # noqa: BLE001
            return []

    def orders(self, limit: int = 50) -> list[dict]:
        if not self.configured:
            return []
        try:
            resp = http_client.get(self._url("/v1/api/iserver/account/orders"), timeout=self.timeout)
            resp.raise_for_status()
            payload = resp.json() or {}
            rows = payload.get("orders") if isinstance(payload, dict) else payload
            if not isinstance(rows, list):
                return []
            return [
                normalize_order(
                    {
                        "id": r.get("orderId") or r.get("order_ref"),
                        "symbol": r.get("ticker"),
                        "side": str(r.get("side") or "").lower(),
                        "type": str(r.get("orderType") or "").lower(),
                        "qty": r.get("totalSize") or r.get("remainingQuantity"),
                        "filled_qty": r.get("filledQuantity"),
                        "avg_fill_price": r.get("avgPrice"),
                        "limit_price": r.get("price"),
                        "status": str(r.get("status") or "new").lower(),
                        "created": r.get("lastExecutionTime_r"),
                        "source": self.name,
                    },
                    broker=self.name,
                )
                for r in rows[:limit]
            ]
        except Exception:  # noqa: BLE001
            return []

    def cash(self) -> dict:
        acct = self.account()
        return {
            "broker": self.name,
            "cash": _num(acct.get("cash")) or 0.0,
            "currency": str(acct.get("currency") or "USD"),
        }

    def submit(self, order: dict) -> dict:
        if not self.configured:
            raise RuntimeError("IBKR is not configured")
        payload = {
            "orders": [
                {
                    "conid": order.get("conid"),
                    "ticker": str(order.get("symbol") or "").upper(),
                    "orderType": str(order.get("order_type") or "MKT").upper(),
                    "side": str(order.get("side") or "BUY").upper(),
                    "quantity": float(order.get("qty") or 0),
                    "tif": str(order.get("time_in_force") or "GTC").upper(),
                    **({"price": float(order["limit_price"])} if order.get("limit_price") is not None else {}),
                    **({"cOID": str(order["client_order_id"])} if order.get("client_order_id") else {}),
                }
            ]
        }
        resp = http_client.post(
            self._url(f"/v1/api/iserver/account/{self.account_id}/orders"),
            json=payload,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        first = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
        return {
            "id": str(first.get("order_id") or first.get("id") or ""),
            "status": str(first.get("order_status") or "submitted").lower(),
            "raw": data,
        }

    def cancel(self, order_id: str) -> dict:
        if not self.configured:
            raise RuntimeError("IBKR is not configured")
        resp = http_client.delete(
            self._url(f"/v1/api/iserver/account/{self.account_id}/order/{order_id}"),
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return {"id": order_id, "status": "cancelled", "raw": resp.json() if resp.content else {}}

    def replace(self, order_id: str, **changes: Any) -> dict:
        if not self.configured:
            raise RuntimeError("IBKR is not configured")
        resp = http_client.post(
            self._url(f"/v1/api/iserver/account/{self.account_id}/order/{order_id}"),
            json=changes,
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return {"id": order_id, "status": "replaced", "raw": resp.json() if resp.content else {}}
