"""Alpaca Markets integration (paper + live trading).

Alpaca provides a free PAPER-trading account with a full REST API — the same
endpoints as the live account but against `paper-api.alpaca.markets`. This
module wraps that API so the app can:

  - read the account (equity, cash, buying power, market value),
  - list positions and orders,
  - place / cancel / close orders (market, limit, stop, bracket),
  - convert a research plan's trade ideas into real order instructions
    (`plan_to_orders`) with sensible sizing + bracket semantics,
  - feed the Portfolio page's LIVE and PAPER sections and let the agent place
    PAPER orders for its own recommended trades.

Credentials come from the Settings page / config.json (gitignored) or the
ALPACA_API_KEY / ALPACA_SECRET_KEY env vars. Everything is JSON-safe and every
API call returns an explicit error instead of raising blindly.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any
from urllib.parse import quote

from . import http_client

log = logging.getLogger("axiom.alpaca")

PAPER_BASE = "https://paper-api.alpaca.markets"
LIVE_BASE = "https://api.alpaca.markets"
_TIMEOUT = 20


def _f(v) -> float | None:
    try:
        if v is None or v == "":
            return None
        f = float(v)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _clean(obj: Any) -> Any:
    """Recursively convert a parsed JSON body to a JSON-safe structure."""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    return obj


class AlpacaError(Exception):
    """Raised for non-2xx Alpaca API responses (with the API's message)."""


def _seg(value: Any) -> str:
    """One URL path segment. A symbol like ``?x`` must not retarget the request."""
    return quote(str(value), safe="")


class AlpacaClient:
    """Thin, JSON-safe wrapper around the Alpaca v2 REST API.

    ``paper=True`` targets paper-api.alpaca.markets (the safe, free sandbox);
    ``paper=False`` targets the live account. The ``place_order`` helpers never
    touch live unless explicitly asked to.
    """

    def __init__(self, api_key: str = "", secret: str = "", paper: bool = True) -> None:
        self.api_key = (api_key or os.environ.get("ALPACA_API_KEY", "")).strip()
        self.secret = (secret or os.environ.get("ALPACA_SECRET_KEY", "")).strip()
        self.paper = bool(paper)
        self.base = PAPER_BASE if self.paper else LIVE_BASE
        self.data_base = "https://data.alpaca.markets"

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.secret)

    def _headers(self) -> dict:
        return {
            "APCA-API-KEY-ID": self.api_key,
            "APCA-API-SECRET-KEY": self.secret,
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, params: dict | None = None, body: dict | None = None, base: str | None = None) -> Any:
        if not self.configured:
            raise AlpacaError("Alpaca credentials are not configured (Settings -> Alpaca, or ALPACA_API_KEY/ALPACA_SECRET_KEY).")
        url = f"{base or self.base}{path}"
        try:
            r = http_client.request(
                method, url, params=params, json=body, headers=self._headers(), timeout=_TIMEOUT
            )
        except http_client.RequestException as exc:  # noqa: BLE001
            raise AlpacaError(f"Alpaca network error: {exc}") from exc
        if r.status_code >= 400:
            detail = ""
            try:
                detail = r.json().get("message") or r.text
            except Exception:  # noqa: BLE001
                detail = r.text
            raise AlpacaError(f"Alpaca {r.status_code}: {str(detail)[:400]}")
        if r.status_code == 204 or not r.text:
            return {}
        try:
            return _clean(r.json())
        except Exception:  # noqa: BLE001
            return _clean(r.text)

    # ---- account / market data ----

    def account(self) -> dict:
        a = self._request("GET", "/v2/account")
        return {
            "account_number": a.get("account_number"),
            "status": a.get("status"),
            "currency": a.get("currency"),
            "equity": _f(a.get("equity")),
            "cash": _f(a.get("cash")),
            "portfolio_value": _f(a.get("portfolio_value")),
            "long_market_value": _f(a.get("long_market_value")),
            "short_market_value": _f(a.get("short_market_value")),
            "buying_power": _f(a.get("buying_power")),
            "daytrading_buying_power": _f(a.get("daytrading_buying_power")),
            "maintenance_margin": _f(a.get("maintenance_margin")),
            "last_equity": _f(a.get("last_equity")),
            "pattern_day_trader": a.get("pattern_day_trader"),
            "trading_blocked": a.get("trading_blocked"),
            # Readiness checks options approval; the client used to drop both fields, so the
            # check was permanently "not reported".
            "options_approved_level": a.get("options_approved_level"),
            "options_trading_level": a.get("options_trading_level"),
        }

    def clock(self) -> dict:
        c = self._request("GET", "/v2/clock")
        return {
            "timestamp": c.get("timestamp"),
            "is_open": bool(c.get("is_open")),
            "next_open": c.get("next_open"),
            "next_close": c.get("next_close"),
        }

    def asset(self, symbol: str) -> dict:
        a = self._request("GET", f"/v2/assets/{_seg(symbol)}")
        return {
            "symbol": a.get("symbol"),
            "name": a.get("name"),
            "class": a.get("class"),
            "tradable": bool(a.get("tradable")),
            "fractionable": bool(a.get("fractionable")),
            "shortable": bool(a.get("shortable")),
            "status": a.get("status"),
        }

    def positions(self) -> list[dict]:
        rows = self._request("GET", "/v2/positions")
        out = []
        for p in rows or []:
            qty = _f(p.get("qty"))
            out.append(
                {
                    "symbol": p.get("symbol"),
                    "qty": qty,
                    "avg_entry_price": _f(p.get("avg_entry_price")),
                    "current_price": _f(p.get("current_price")),
                    "market_value": _f(p.get("market_value")),
                    "unrealized_pl": _f(p.get("unrealized_pl")),
                    "unrealized_plpc": _f(p.get("unrealized_plpc")),
                    "day_pnl": _f(p.get("unrealized_intraday_pl")),
                    "cost_basis": _f(p.get("cost_basis")),
                    "side": p.get("side"),
                    "asset_class": p.get("asset_class"),
                }
            )
        return out

    def orders(self, status: str = "all", limit: int = 50, symbol: str = "", nested: bool = False) -> list[dict]:
        params = {"status": status, "limit": limit}
        if symbol:
            params["symbols"] = symbol
        if nested:
            params["nested"] = "true"
        rows = self._request("GET", "/v2/orders", params=params)
        out = []
        for o in rows or []:
            legs = []
            for leg in o.get("legs") or []:
                legs.append(
                    {
                        "id": leg.get("id"),
                        "client_order_id": leg.get("client_order_id"),
                        "side": leg.get("side"),
                        "type": leg.get("type"),
                        "qty": _f(leg.get("qty")),
                        "status": leg.get("status"),
                        "limit_price": _f(leg.get("limit_price")),
                        "stop_price": _f(leg.get("stop_price")),
                    }
                )
            out.append(
                {
                    "id": o.get("id"),
                    "client_order_id": o.get("client_order_id"),
                    "symbol": o.get("symbol"),
                    "qty": _f(o.get("qty")),
                    "filled_qty": _f(o.get("filled_qty")),
                    "side": o.get("side"),
                    "type": o.get("type"),
                    "order_class": o.get("order_class"),
                    "limit_price": _f(o.get("limit_price")),
                    "stop_price": _f(o.get("stop_price")),
                    "status": o.get("status"),
                    "time_in_force": o.get("time_in_force"),
                    "filled_avg_price": _f(o.get("filled_avg_price")),
                    "submitted_at": o.get("submitted_at"),
                    "filled_at": o.get("filled_at"),
                    "failed_at": o.get("failed_at"),
                    "canceled_at": o.get("canceled_at"),
                    "legs": legs,
                }
            )
        return out

    def options_contracts(
        self,
        underlying: str,
        *,
        contract_type: str = "",
        exp_from: str = "",
        exp_to: str = "",
        limit: int = 200,
    ) -> list[dict]:
        """Active option contracts for an underlying (Alpaca options data API).

        ``contract_type`` is ``call`` or ``put``; ``exp_from``/``exp_to`` are YYYY-MM-DD. The
        free ``indicative`` feed serves paper accounts, which is what the desk uses until a
        subscription exists — a caller must treat an empty list as "no data", not "no contracts".
        """
        params: dict[str, Any] = {
            "underlying_symbols": str(underlying or "").upper(),
            "status": "active",
            "limit": max(1, min(int(limit), 1000)),
        }
        if contract_type:
            params["type"] = str(contract_type).lower()
        if exp_from:
            params["expiration_date_gte"] = exp_from
        if exp_to:
            params["expiration_date_lte"] = exp_to
        body = self._request("GET", "/v1beta1/options/contracts", params=params, base=self.data_base)
        rows = body.get("option_contracts") if isinstance(body, dict) else body
        out = []
        for c in rows or []:
            out.append(
                {
                    "occ": c.get("symbol"),
                    "underlying": c.get("underlying_symbol") or str(underlying).upper(),
                    "strike": _f(c.get("strike_price")),
                    "expiry": str(c.get("expiration_date") or "")[:10],
                    "type": str(c.get("type") or "").lower(),
                    "tradable": bool(c.get("tradable", True)),
                }
            )
        return out

    def option_snapshot(self, occ: str) -> dict:
        """Latest quote + greeks for one contract (``indicative`` feed by default)."""
        r = self._request(
            "GET",
            f"/v1beta1/options/snapshots/{_seg(str(occ).upper())}",
            params={"feed": "indicative"},
            base=self.data_base,
        )
        snap = r.get("snapshot") if isinstance(r, dict) and "snapshot" in r else r
        quote = (snap.get("latestQuote") or {}) if isinstance(snap, dict) else {}
        trade = (snap.get("latestTrade") or {}) if isinstance(snap, dict) else {}
        greeks = (snap.get("greeks") or {}) if isinstance(snap, dict) else {}
        bid, ask = _f(quote.get("bp")), _f(quote.get("ap"))
        mid = round((bid + ask) / 2.0, 4) if bid and ask else None
        return {
            "occ": str(occ).upper(),
            "bid": bid,
            "ask": ask,
            "mid": mid,
            "last": _f(trade.get("p")),
            "delta": _f(greeks.get("delta")),
            "iv": _f(snap.get("impliedVolatility")) if isinstance(snap, dict) else None,
            "spread_pct": round((ask - bid) / mid * 100.0, 2) if bid and ask and mid else None,
        }

    def assets(self, asset_class: str = "us_equity", limit: int = 10000) -> list[dict]:
        """Tradable assets (Q2-1): the source of truth for "can Alpaca trade this symbol?"

        ``/v2/assets`` returns a plain list and is the only reliable answer — the universe catalog
        is a curated screen list, not a permission. Filtered to active equities by default.
        """
        rows = self._request(
            "GET",
            "/v2/assets",
            params={"status": "active", "asset_class": asset_class, "limit": max(1, min(int(limit), 10000))},
        )
        out = []
        for a in rows or []:
            out.append(
                {
                    "symbol": str(a.get("symbol") or "").upper(),
                    "name": a.get("name"),
                    "class": a.get("class"),
                    "exchange": a.get("exchange"),
                    "tradable": bool(a.get("tradable", True)),
                    "fractionable": bool(a.get("fractionable", False)),
                    "shortable": bool(a.get("shortable", False)),
                }
            )
        return out

    def activities(self, activity_types: str = "FILL", limit: int = 100, after: str = "") -> list[dict]:
        """Account activities — used for FILLs so a closed trade has a real exit price.

        Alpaca returns one row per fill with ``order_id``, ``client_order_id``, ``symbol``,
        ``side``, ``qty`` and ``price``. It is the only place a *partial* fill is visible
        after the order leaves the open list.
        """
        params: dict[str, Any] = {"activity_types": activity_types, "page_size": max(1, min(int(limit), 100))}
        if after:
            params["after"] = after
        rows = self._request("GET", "/v2/account/activities", params=params)
        out = []
        for a in rows or []:
            out.append(
                {
                    "id": a.get("id"),
                    "activity_type": a.get("activity_type"),
                    "symbol": a.get("symbol"),
                    "side": a.get("side"),
                    "qty": _f(a.get("qty")),
                    "price": _f(a.get("price")),
                    "order_id": a.get("order_id"),
                    "client_order_id": a.get("client_order_id"),
                    "transaction_time": a.get("transaction_time"),
                }
            )
        return out

    def portfolio_history(self, period: str = "1M", timeframe: str = "1D") -> dict:
        h = self._request("GET", "/v2/account/portfolio/history", params={"period": period, "timeframe": timeframe})
        stamps = h.get("timestamp") or []
        equity = h.get("equity") or []
        return {
            "period": period,
            "timeframe": timeframe,
            "points": [
                {"t": int(ts), "equity": _f(e)}
                for ts, e in zip(stamps, equity)
                if ts is not None
            ],
            "profit_loss": _f(h.get("profit_loss")),
            "base_value": _f(h.get("base_value")),
        }

    def order(self, order_id: str) -> dict:
        """Fetch one order by id (for the edit form prefill)."""
        o = self._request("GET", f"/v2/orders/{_seg(order_id)}")
        return {
            "id": o.get("id"),
            "symbol": o.get("symbol"),
            "qty": _f(o.get("qty")),
            "filled_qty": _f(o.get("filled_qty")),
            "side": o.get("side"),
            "type": o.get("type"),
            "order_class": o.get("order_class"),
            "limit_price": _f(o.get("limit_price")),
            "stop_price": _f(o.get("stop_price")),
            "status": o.get("status"),
            "time_in_force": o.get("time_in_force"),
        }

    def replace_order(
        self,
        order_id: str,
        qty: float | None = None,
        limit_price: float | None = None,
        stop_price: float | None = None,
        time_in_force: str | None = None,
    ) -> dict:
        """Replace an open order's parameters (PATCH /v2/orders/{id}).

        Lets you change e.g. a limit price on a resting order so it fills at
        the current market instead of cancelling and re-entering. Only the
        provided fields are updated.
        """
        body: dict[str, Any] = {}
        if qty is not None:
            q = float(qty)
            if q <= 0:
                raise ValueError("qty must be > 0.")
            body["qty"] = str(int(q)) if q.is_integer() else str(q)
        if limit_price is not None:
            body["limit_price"] = str(float(limit_price))
        if stop_price is not None:
            body["stop_price"] = str(float(stop_price))
        if time_in_force:
            body["time_in_force"] = str(time_in_force)
        if not body:
            raise ValueError("Nothing to update — set at least one of qty/limit_price/stop_price.")
        o = self._request("PATCH", f"/v2/orders/{_seg(order_id)}", body=body)
        return {
            "id": o.get("id"),
            "symbol": o.get("symbol"),
            "qty": _f(o.get("qty")),
            "side": o.get("side"),
            "type": o.get("type"),
            "order_class": o.get("order_class"),
            "limit_price": _f(o.get("limit_price")),
            "stop_price": _f(o.get("stop_price")),
            "status": o.get("status"),
            "time_in_force": o.get("time_in_force"),
        }

    def quote(self, symbol: str) -> dict:
        """Latest bid/ask/last for a symbol via the Alpaca Market Data API.

        Free IEX real-time is available to paper/live accounts. Raises
        AlpacaError when unreachable (callers fall back to another quote
        source).
        """
        symbol = str(symbol or "").upper().strip()
        if not symbol:
            raise ValueError("A symbol is required.")
        if not self.configured:
            raise AlpacaError("Alpaca credentials are not configured.")
        out: dict[str, Any] = {"symbol": symbol}
        qr = self._request("GET", f"/v2/stocks/{_seg(symbol.upper())}/quotes/latest", base=self.data_base)
        q = qr.get("quote") or {}
        out["bid"] = _f(q.get("bp"))
        out["ask"] = _f(q.get("ap"))
        out["bid_size"] = _f(q.get("bs"))
        out["ask_size"] = _f(q.get("as"))
        out["t"] = q.get("t")
        try:
            tr = self._request("GET", f"/v2/stocks/{_seg(symbol.upper())}/trades/latest", base=self.data_base)
            out["last"] = _f((tr.get("trade") or {}).get("p"))
        except AlpacaError:  # noqa: BLE001
            out["last"] = None
        return out

    # ---- order placement ----

    def place_order(
        self,
        symbol: str,
        qty: float,
        side: str,
        order_type: str = "market",
        time_in_force: str | None = None,
        limit_price: float | None = None,
        stop_price: float | None = None,
        take_profit: float | None = None,
        stop_loss: float | None = None,
        extended_hours: bool = False,
        order_class: str | None = None,
        client_order_id: str | None = None,
    ) -> dict:
        """Place an order. Returns the created order (id, status, ...).

        Order class is inferred unless given: stop+target ⇒ ``bracket`` (needs a limit
        entry), one leg ⇒ ``oto``, no legs ⇒ a simple order. ``side`` is 'buy' or 'sell'.

        ``time_in_force`` defaults to **gtc**: this client is used for swing positions, and a
        ``day`` order drops its stop/target legs at the close, leaving the position naked from
        the next session (see the swing-desk plan §2.1). Callers that genuinely want an
        intraday order must say ``time_in_force="day"``.
        """
        symbol = str(symbol or "").upper().strip()
        if not symbol:
            raise ValueError("A symbol is required.")
        qty = float(qty)
        if qty <= 0:
            raise ValueError("qty must be > 0.")
        side = str(side or "").lower()
        if side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'.")
        order_type = str(order_type or "market").lower()
        if order_type not in ("market", "limit", "stop", "stop_limit"):
            raise ValueError("order type must be market|limit|stop|stop_limit.")
        cls = str(order_class or "").lower() or None
        if cls not in (None, "simple", "bracket", "oto", "oco"):
            raise ValueError("order_class must be simple|bracket|oto|oco.")
        legs = take_profit is not None or stop_loss is not None
        if legs and not qty.is_integer():
            # Alpaca rejects fractional quantities on orders that carry legs.
            raise ValueError(
                f"order quantity must be a whole number of shares when a stop/target is "
                f"attached (got {qty:g})."
            )
        if extended_hours and order_type != "limit":
            raise ValueError("extended-hours orders must be limit orders.")
        qty_str = str(int(qty)) if qty.is_integer() else str(qty)

        tif = str(time_in_force or "gtc").lower()
        if tif not in ("day", "gtc", "opg", "cls", "ioc", "fok"):
            raise ValueError("time_in_force must be day|gtc|opg|cls|ioc|fok.")

        body: dict[str, Any] = {
            "symbol": symbol,
            "qty": qty_str,
            "side": side,
            "type": order_type,
            "time_in_force": tif,
        }
        if extended_hours:
            body["extended_hours"] = True
        if client_order_id:
            body["client_order_id"] = str(client_order_id)
        if legs:
            # A bracket needs BOTH legs and a limit entry; one leg is an OTO (which may
            # have a market parent). Inferring this is what stops an Alpaca 422.
            inferred = cls if cls in ("bracket", "oto", "oco") else (
                "bracket" if (take_profit is not None and stop_loss is not None) else "oto"
            )
            if inferred == "bracket" and limit_price is None:
                raise ValueError(
                    "Bracket orders need a limit_price (use the idea's entry); "
                    "a market entry with a stop only is an OTO."
                )
            body["order_class"] = inferred
            if limit_price is not None:
                body["limit_price"] = str(limit_price)
            if stop_loss is not None:
                body["stop_loss"] = {"stop_price": str(stop_loss)}
            if take_profit is not None:
                body["take_profit"] = {"limit_price": str(take_profit)}
        else:
            if order_type in ("limit", "stop_limit") and limit_price is not None:
                body["limit_price"] = str(limit_price)
            if order_type in ("stop", "stop_limit") and stop_price is not None:
                body["stop_price"] = str(stop_price)

        o = self._request("POST", "/v2/orders", body=body)
        legs = []
        for leg in o.get("legs") or []:
            legs.append(
                {
                    "id": leg.get("id"),
                    "client_order_id": leg.get("client_order_id"),
                    "side": leg.get("side"),
                    "type": leg.get("type"),
                    "qty": _f(leg.get("qty")),
                    "status": leg.get("status"),
                    "limit_price": _f(leg.get("limit_price")),
                    "stop_price": _f(leg.get("stop_price")),
                }
            )
        return {
            "id": o.get("id"),
            "client_order_id": o.get("client_order_id"),
            "symbol": o.get("symbol"),
            "qty": _f(o.get("qty")),
            "side": o.get("side"),
            "type": o.get("type"),
            "order_class": o.get("order_class"),
            "limit_price": _f(o.get("limit_price")),
            "stop_price": _f(o.get("stop_price")),
            "status": o.get("status"),
            "time_in_force": o.get("time_in_force"),
            "submitted_at": o.get("submitted_at"),
            "legs": legs,
        }

    def cancel_order(self, order_id: str) -> dict:
        self._request("DELETE", f"/v2/orders/{_seg(order_id)}")
        return {"ok": True, "order_id": order_id}

    def cancel_all(self) -> dict:
        self._request("DELETE", "/v2/orders")
        return {"ok": True}

    def close_position(self, symbol: str) -> dict:
        self._request("DELETE", f"/v2/positions/{_seg(symbol.upper())}")
        return {"ok": True, "symbol": symbol.upper()}

    def close_all(self) -> dict:
        self._request("DELETE", "/v2/positions")
        return {"ok": True}


def make_client(paper: bool = True):
    """Build a client for one mode from config.json (Settings), with env fallback.

    Paper and live use **different** credential pairs (plan P4-1); ``paper`` is explicit so a
    caller can never drift onto the live account by leaving the mode to a default.

    ``AXIOM_BROKER=fake`` returns the in-memory broker (review #2 Q0-0b), which lets a contributor
    run the whole desk without credentials or a network. It is a dev mode, never a fallback: an
    unknown value is ignored and the real client is built.
    """
    import os

    if str(os.environ.get("AXIOM_BROKER") or "").strip().lower() == "fake":
        from tests.fakes.fake_alpaca import FakeAlpaca

        return FakeAlpaca()

    from ..agent.config import AgentConfig

    cfg = AgentConfig()
    return AlpacaClient(
        api_key=cfg.alpaca_key_for(paper),
        secret=cfg.alpaca_secret_for(paper),
        paper=bool(paper),
    )


# ---------------------------------------------------------------------------
# Plan -> order conversion (the "execute the agent's ideas" logic)
# ---------------------------------------------------------------------------

_QTY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:shares?|share|qty)?", re.IGNORECASE)
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%", re.IGNORECASE)
_USD_RE = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)", re.IGNORECASE)
# OCC-style option contract: 6-digit expiry + C/P + 8-digit strike, e.g. AAPL260116C00200000
_OCC_RE = re.compile(r"\d{6}[CP]\d{8}")


def _parse_size(size: Any, equity: float, price: float | None) -> float | None:
    """Interpret an idea's size field into a quantity.

    Scenarios handled: explicit shares ("25 shares", "25 qty"), "$10,000", and
    "5% of equity". A **bare number is deliberately refused**: ``5000`` used to be read as
    5,000 shares while the author meant dollars, which on a $50k account is a trade worth 50x
    the equity. Shares must say "shares"/"qty".
    """
    if size is None or size == "":
        return None
    if isinstance(size, (int, float)):
        return float(size) if float(size) > 0 else None
    s = str(size).strip()
    m_pct = _PCT_RE.search(s)
    if m_pct:
        pct = float(m_pct.group(1)) / 100.0
        if price and price > 0:
            return (equity * pct) / price
        return None
    m_usd = _USD_RE.search(s)
    if m_usd:
        amt = float(m_usd.group(1).replace(",", ""))
        if price and price > 0:
            return amt / price
        return None
    if "shares" in s.lower() or "share" in s.lower() or "qty" in s.lower():
        m = _QTY_RE.search(s)
        return float(m.group(1)) if m else None
    return None


def _parse_fraction(size: Any) -> float | None:
    """A trim fraction of the *held* quantity: "50%", 0.5, "all". Never equity."""
    if size is None or size == "":
        return None
    if isinstance(size, (int, float)):
        v = float(size)
        return v if 0 < v <= 1 else None
    s = str(size).strip().lower()
    if s in ("all", "full", "close", "100%"):
        return 1.0
    m_pct = _PCT_RE.search(s)
    if m_pct:
        f = float(m_pct.group(1)) / 100.0
        return f if 0 < f <= 1 else None
    try:
        f = float(s)
    except ValueError:
        return None
    return f if 0 < f <= 1 else None


_SIZING_MULT = {"full": 1.0, "half": 0.5, "quarter": 0.25}


def _client_order_id(seed: str, index: int, action: str) -> str:
    """Deterministic idempotency key: the same plan/idea/action never double-orders."""
    import hashlib

    raw = "{}|{}|{}".format(seed or "adhoc", index, action or "")
    return "axm-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def plan_to_orders(
    ideas: list[dict],
    equity: float = 100_000.0,
    default_alloc_pct: float = 5.0,
    last_prices: dict[str, float] | None = None,
    held_qty: dict[str, float] | None = None,
    id_seed: str = "",
    allow_short: bool = False,
    apply_sizing_multiplier: bool = True,
) -> list[dict]:
    """Convert a plan's trade ideas into concrete order instructions.

    Each returned row describes the intended order (or a skip with reason), so the
    caller can review before sending, or pass straight to ``execute_orders``.

    Behaviour that matters for a swing desk:
      - ``time_in_force`` is **gtc** (a day bracket loses its legs at the close).
      - ``action`` is authoritative: ``trim``/``sell`` reduce an existing long by a
        *fraction of the held position* (``held_qty``), never by % of equity.
      - a bare number in ``size`` is refused (it was read as shares).
      - quantity comes from a **risk budget** when the idea carries ``risk_pct`` and a stop,
        bounded by the allocation implied by ``size`` — whichever is smaller.
      - ``sizing`` from the risk desk (full/half/quarter/skip) is honoured.
      - shorts are skipped unless ``allow_short`` (cash accounts cannot short; §8.3 says
        express a bearish view as an inverse ETF or a long put).
      - options and non-US symbols are skipped here; the options path is the OMS (P2-9).
    """
    last_prices = last_prices or {}
    held_qty = {str(k).upper(): float(v) for k, v in (held_qty or {}).items() if v}
    out: list[dict] = []
    for idx, idea in enumerate(ideas or []):
        sym = str(idea.get("symbol") or "").upper()
        action_field = str(idea.get("action") or "").lower()

        if action_field in ("close", "close_position", "close_all"):
            out.append(
                {
                    "index": idx,
                    "symbol": sym or "?",
                    "action": "close",
                    "side": "close",
                    "time_in_force": "gtc",
                    "client_order_id": _client_order_id(id_seed, idx, "close"),
                    "reason": "close existing position",
                }
            )
            continue

        if action_field in ("hold", "tighten_stop", "none", "no_trade"):
            out.append(
                {
                    "index": idx,
                    "symbol": sym or "?",
                    "action": "skip",
                    "reason": f"no order for action '{action_field}'",
                }
            )
            continue

        if action_field in ("trim", "sell", "reduce"):
            held = held_qty.get(sym)
            if not held:
                out.append(
                    {
                        "index": idx,
                        "symbol": sym or "?",
                        "action": "skip",
                        "reason": "a trim needs the current position size (not supplied)",
                    }
                )
                continue
            frac = _parse_fraction(idea.get("size")) or _parse_fraction(idea.get("fraction"))
            if frac is None:
                out.append(
                    {
                        "index": idx,
                        "symbol": sym,
                        "action": "skip",
                        "reason": "trim size must be a fraction of the position (e.g. '50%')",
                    }
                )
                continue
            q = held * frac
            out.append(
                {
                    "index": idx,
                    "symbol": sym,
                    "action": "sell",
                    "side": "sell",
                    "intent": "trim",
                    "qty": round(q, 4),
                    "fraction": frac,
                    "order_type": "market",
                    "time_in_force": "gtc",
                    "client_order_id": _client_order_id(id_seed, idx, "trim"),
                    "reason": "reduce an existing position",
                }
            )
            continue

        side = str(idea.get("side") or "").lower()
        if side in ("buy", "long"):
            action = "buy"
        elif side in ("sell", "short"):
            action = "sell"
        else:
            out.append({"index": idx, "symbol": sym or "?", "action": "skip", "reason": f"unknown side '{side}'"})
            continue
        if not sym:
            out.append({"index": idx, "symbol": "?", "action": "skip", "reason": "no symbol"})
            continue
        instrument = str(idea.get("instrument") or "").lower()
        if instrument in ("option", "call", "put") or _OCC_RE.search(sym):
            out.append({"index": idx, "symbol": sym, "action": "skip", "reason": "options go through the option path (P2-9), not this one"})
            continue
        if any(sep in sym for sep in (".TO", ".V", ".CN", "^")):
            out.append({"index": idx, "symbol": sym, "action": "skip", "reason": "non-US / index symbol not tradable via Alpaca"})
            continue
        if action == "sell" and side in ("short",) and not allow_short:
            out.append(
                {
                    "index": idx,
                    "symbol": sym,
                    "action": "skip",
                    "reason": "short selling is disabled — express a bearish view as an inverse ETF or a long put",
                }
            )
            continue

        multiplier = 1.0
        if apply_sizing_multiplier:
            sizing = str(idea.get("sizing") or idea.get("risk_sizing") or "").lower()
            if sizing == "skip":
                out.append({"index": idx, "symbol": sym, "action": "skip", "reason": "the risk desk said skip"})
                continue
            multiplier = _SIZING_MULT.get(sizing, 1.0)

        entry = _f(idea.get("entry"))
        stop = _f(idea.get("stop"))
        target = _f(idea.get("target"))
        if target is None and isinstance(idea.get("targets"), list) and idea["targets"]:
            first = idea["targets"][0]
            target = _f(first.get("price") if isinstance(first, dict) else first)
        price_for_size = entry or last_prices.get(sym)

        alloc_qty = _parse_size(idea.get("size"), equity, price_for_size)
        risk_qty = None
        risk_pct = _f(idea.get("risk_pct"))
        if risk_pct and risk_pct > 0 and entry and stop and entry != stop:
            risk_qty = (equity * risk_pct / 100.0) / abs(entry - stop)

        if alloc_qty is None and risk_qty is None and str(idea.get("size") or "").strip():
            # A size was given but could not be interpreted. Defaulting to 5% of equity
            # here would silently trade something the author did not ask for.
            out.append(
                {
                    "index": idx,
                    "symbol": sym,
                    "action": "skip",
                    "reason": "could not interpret size '{}' — use '25 shares', '$10,000' or '5%'".format(idea.get("size")),
                }
            )
            continue

        if alloc_qty and risk_qty:
            qty = min(alloc_qty, risk_qty)
        elif risk_qty:
            qty = risk_qty
        elif alloc_qty:
            qty = alloc_qty
        else:
            if not price_for_size:
                out.append({"index": idx, "symbol": sym, "action": "skip", "reason": "cannot size the idea without an entry price, a size or a live quote"})
                continue
            qty = (equity * default_alloc_pct / 100.0) / price_for_size
        qty *= multiplier
        if qty <= 0:
            out.append({"index": idx, "symbol": sym, "action": "skip", "reason": "computed size is zero"})
            continue

        wants_legs = stop is not None or target is not None
        if wants_legs:
            qty = float(int(qty))  # Alpaca rejects fractional qty on orders with legs
            if qty < 1:
                out.append({"index": idx, "symbol": sym, "action": "skip", "reason": "one share does not fit the risk budget — skip or reduce the stop"})
                continue

        order: dict[str, Any] = {
            "index": idx,
            "symbol": sym,
            "action": action,
            "side": action,  # buy | sell (for UI display)
            "qty": round(qty, 4),
            "time_in_force": "gtc",
            "client_order_id": _client_order_id(id_seed, idx, action),
            "idea": {
                "entry": entry, "stop": stop, "target": target, "size": idea.get("size"),
                "risk_pct": risk_pct, "sizing": idea.get("sizing"),
            },
        }
        if entry is not None:
            order["order_type"] = "limit"
            order["limit_price"] = entry
            if stop is not None or target is not None:
                both = stop is not None and target is not None
                order["order_class"] = "bracket" if both else "oto"
                if stop is not None:
                    order["stop_loss"] = stop
                if target is not None:
                    order["take_profit"] = target
        else:
            # Never a bare market order with a stop_price: Alpaca ignores it for market
            # orders, which silently removed the guardrail (§2.2). A stop-only idea is an
            # OTO; a target-only idea is an OTO too.
            order["order_type"] = "market"
            if stop is not None or target is not None:
                order["order_class"] = "oto"
                if stop is not None:
                    order["stop_loss"] = stop
                if target is not None:
                    order["take_profit"] = target
                    order.setdefault("note", "entry is a market order; the target leg is an OTO")
        out.append(order)
    return out


def execute_orders(
    orders: list[dict],
    client: AlpacaClient,
    dry_run: bool = False,
    *,
    enforce_risk: bool = False,
    risk_pct: float = 1.0,
    allow_short: bool = False,
) -> list[dict]:
    """Place a list of order instructions (from plan_to_orders) against Alpaca.

    With ``dry_run=True`` no network order is placed — the instructions are
    returned with ``dry_run: True`` for preview/confirmation. With
    ``enforce_risk=True`` every non-dry-run order first passes
    :func:`app.risk.precheck_for`; a block is reported as ``error`` and nothing is sent.
    A rejected duplicate ``client_order_id`` is reported as ``already_submitted`` rather
    than as a failure (the order exists; re-clicking must not double it).
    """
    results = []
    for o in orders:
        if o.get("action") == "skip":
            results.append({**o, "dry_run": dry_run, "placed": False})
            continue
        if o.get("action") == "close":
            if dry_run:
                results.append({**o, "dry_run": True, "placed": False, "note": "dry run — close not sent"})
                continue
            try:
                client.close_position(o["symbol"])
                results.append({**o, "dry_run": False, "placed": True, "note": "position close sent"})
            except (AlpacaError, ValueError) as exc:  # noqa: BLE001
                results.append({**o, "dry_run": False, "placed": False, "error": str(exc)})
            continue
        if o.get("action") == "sell" and o.get("intent") != "trim" and not allow_short:
            results.append(
                {
                    **o,
                    "dry_run": dry_run,
                    "placed": False,
                    "error": "short selling is disabled — use an inverse ETF or a long put",
                }
            )
            continue
        if dry_run:
            results.append({**o, "dry_run": True, "placed": False, "note": "dry run — not sent"})
            continue
        if enforce_risk:
            try:
                from ..risk import precheck_for

                gate = precheck_for(client, o, risk_pct=risk_pct)
            except Exception as exc:  # noqa: BLE001 — a gate failure must fail CLOSED
                gate = {"pass": False, "checks": [], "error": f"risk gate error: {exc}"}
            if not gate.get("pass"):
                reasons = "; ".join(
                    c.get("message", "")
                    for c in (gate.get("checks") or [])
                    if c.get("severity") == "block" and c.get("status") == "fail"
                ) or gate.get("error") or "blocked by the pre-trade risk gate"
                results.append({**o, "dry_run": False, "placed": False, "blocked": True, "error": reasons})
                continue
        try:
            placed = client.place_order(
                symbol=o["symbol"],
                qty=o["qty"],
                side=o["action"],
                order_type=o.get("order_type", "market"),
                time_in_force=o.get("time_in_force") or "gtc",
                limit_price=o.get("limit_price"),
                stop_price=o.get("stop_price"),
                take_profit=o.get("take_profit"),
                stop_loss=o.get("stop_loss"),
                order_class=o.get("order_class"),
                client_order_id=o.get("client_order_id"),
            )
            results.append({**o, "dry_run": False, "placed": True, "order_id": placed.get("id"), "status": placed.get("status")})
        except AlpacaError as exc:
            text = str(exc)
            if o.get("client_order_id") and "422" in text and "client_order_id" in text:
                results.append(
                    {
                        **o,
                        "dry_run": False,
                        "placed": False,
                        "already_submitted": True,
                        "note": "this exact order was already sent (duplicate client_order_id)",
                    }
                )
            else:
                results.append({**o, "dry_run": False, "placed": False, "error": text})
        except ValueError as exc:  # noqa: BLE001
            results.append({**o, "dry_run": False, "placed": False, "error": str(exc)})
    return results
