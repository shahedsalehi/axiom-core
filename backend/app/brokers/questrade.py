"""Read-only Questrade OAuth adapter for the core index ETF sleeve (v0.3).

Intentionally inherits ``BrokerAdapter.submit/cancel/replace`` (``NotImplementedError``)
so core holdings can be synced for household NAV & allocation bands, never traded.
"""

from __future__ import annotations

import os
import time
from typing import Any

from ..data import http_client
from .base import BrokerAdapter, _num, normalize_position


class QuestradeBrokerAdapter(BrokerAdapter):
    name = "questrade-core"
    TOKEN_URL = "https://login.questrade.com/oauth2/token"

    def __init__(
        self,
        *,
        refresh_token: str | None = None,
        practice: bool = False,
        timeout: float = 10.0,
    ) -> None:
        self._refresh_token = (
            refresh_token
            if refresh_token is not None
            else os.environ.get("AXIOM_QUESTRADE_REFRESH_TOKEN", "")
        ).strip()
        self.practice = bool(practice)
        self.timeout = float(timeout)
        self._access_token: str = ""
        self._api_server: str = ""
        self._expires_at: float = 0.0
        self._account_id: str = ""

    @property
    def configured(self) -> bool:
        return bool(self._refresh_token)

    def _ensure_session(self) -> tuple[str, str]:
        if not self.configured:
            raise RuntimeError("Questrade refresh token is not configured")
        if self._access_token and self._api_server and time.time() < self._expires_at - 30:
            return self._access_token, self._api_server
        token_url = (
            "https://practicelogin.questrade.com/oauth2/token"
            if self.practice
            else self.TOKEN_URL
        )
        resp = http_client.post(
            token_url,
            params={"grant_type": "refresh_token", "refresh_token": self._refresh_token},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json() or {}
        self._access_token = str(data.get("access_token") or "")
        self._api_server = str(data.get("api_server") or "").rstrip("/")
        if data.get("refresh_token"):
            self._refresh_token = str(data["refresh_token"])
        ttl = float(data.get("expires_in") or 1800)
        self._expires_at = time.time() + ttl
        return self._access_token, self._api_server

    def _get(self, path: str) -> Any:
        token, server = self._ensure_session()
        resp = http_client.get(
            f"{server}{path}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json() or {}

    def _resolve_account_id(self) -> str:
        if self._account_id:
            return self._account_id
        data = self._get("/v1/accounts")
        accounts = data.get("accounts") or []
        if accounts:
            self._account_id = str(accounts[0].get("number") or "")
        return self._account_id

    def account(self) -> dict:
        if not self.configured:
            return {"broker": self.name, "status": "empty", "note": "Questrade not configured"}
        try:
            acct_id = self._resolve_account_id()
            if not acct_id:
                return {"broker": self.name, "status": "empty", "note": "no Questrade accounts"}
            bal = self._get(f"/v1/accounts/{acct_id}/balances")
            combined = (bal.get("combinedBalances") or [{}])[0]
            return {
                "broker": self.name,
                "status": "ok",
                "account_number": acct_id,
                "currency": str(combined.get("currency") or "CAD"),
                "equity": _num(combined.get("totalEquity")) or 0.0,
                "cash": _num(combined.get("cash")) or 0.0,
                "buying_power": _num(combined.get("buyingPower")) or 0.0,
                "tradable": False,
            }
        except Exception as exc:  # noqa: BLE001
            return {"broker": self.name, "status": "error", "note": f"Questrade unavailable: {exc}"}

    def positions(self) -> list[dict]:
        if not self.configured:
            return []
        try:
            acct_id = self._resolve_account_id()
            if not acct_id:
                return []
            data = self._get(f"/v1/accounts/{acct_id}/positions")
            rows = data.get("positions") or []
            return [
                normalize_position(
                    {
                        "symbol": p.get("symbol"),
                        "qty": p.get("openQuantity"),
                        "avg_price": p.get("averageEntryPrice"),
                        "market_value": p.get("currentMarketValue"),
                        "unrealized_pl": p.get("openPnl"),
                        "currency": p.get("currency") or ("CAD" if str(p.get("symbol") or "").endswith(".TO") else "USD"),
                        "updated_at": None,
                    },
                    broker=self.name,
                )
                for p in rows
            ]
        except Exception:  # noqa: BLE001
            return []

    def orders(self, limit: int = 50) -> list[dict]:
        return []

    def cash(self) -> dict:
        acct = self.account()
        return {
            "broker": self.name,
            "cash": _num(acct.get("cash")) or 0.0,
            "currency": str(acct.get("currency") or "CAD"),
        }
