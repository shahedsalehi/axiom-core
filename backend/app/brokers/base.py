"""Broker adapter abstraction for the multi-broker dashboard (feature #27).

A BrokerAdapter is a thin, read-only wrapper around a brokerage source (live
Alpaca, the paper book, or a demo CSV feed). Every method follows a strict
"never raises" contract: failures return a graceful empty result so one
broken source can never take down the aggregated dashboard. The registry
enforces that contract even for buggy adapters.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

# Canonical shapes shared by every adapter (see normalize_* below).
POSITION_KEYS = (
    "broker",
    "symbol",
    "qty",
    "avg_price",
    "market_value",
    "unrealized_pl",
    "currency",
    "updated_at",
)
ORDER_KEYS = (
    "broker",
    "id",
    "symbol",
    "side",
    "type",
    "qty",
    "filled_qty",
    "avg_fill_price",
    "limit_price",
    "status",
    "created",
    "commission",
    "source",
)


def _num(v: Any) -> float | None:
    """JSON-safe float coercion (mirrors blotter._num / alpaca._f)."""
    try:
        if v is None or v == "" or isinstance(v, bool):
            return None
        f = float(v)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _created_key(v: Any) -> float:
    """ISO-8601 string or epoch number -> comparable epoch float (0 if unknown).

    Naive ISO strings (no zone suffix) are interpreted as UTC, matching the
    Z-suffixed timestamps, so mixed sources sort consistently.
    """
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return 0.0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):  # noqa: PERF203
        try:
            return float(s)
        except (TypeError, ValueError):
            return 0.0


def normalize_position(raw: dict | None, broker: str = "") -> dict:
    """Coerce any adapter row into the CANONICAL position shape.

    Missing/None fields become safe defaults so the JSON contract is stable
    no matter which source produced the row.
    """
    raw = raw or {}
    return {
        "broker": broker or raw.get("broker") or "",
        "symbol": str(raw.get("symbol") or "?").upper(),
        "qty": _num(raw.get("qty")) or 0.0,
        "avg_price": _num(raw.get("avg_price")),
        "market_value": _num(raw.get("market_value")),
        "unrealized_pl": _num(raw.get("unrealized_pl")),
        "currency": str(raw.get("currency") or "USD"),
        "updated_at": raw.get("updated_at"),
    }


def normalize_order(raw: dict | None, broker: str = "") -> dict:
    """Coerce any adapter row into the CANONICAL order shape."""
    raw = raw or {}
    return {
        "broker": broker or raw.get("broker") or "",
        "id": str(raw.get("id") or ""),
        "symbol": str(raw.get("symbol") or "?").upper(),
        "side": str(raw.get("side") or ""),
        "type": str(raw.get("type") or ""),
        "qty": _num(raw.get("qty")) or 0.0,
        "filled_qty": _num(raw.get("filled_qty")) or 0.0,
        "avg_fill_price": _num(raw.get("avg_fill_price")),
        "limit_price": _num(raw.get("limit_price")),
        "status": str(raw.get("status") or "new"),
        "created": raw.get("created"),
        "commission": _num(raw.get("commission")),
        "source": str(raw.get("source") or ""),
    }


class BrokerAdapter(ABC):
    """Read-only broker source with a graceful-empty contract.

    Subclasses implement four methods. NONE of them may raise: a source that
    is unavailable or misconfigured must return an empty list/dict instead,
    so aggregation can always render the brokers that do work.
    """

    name: str = ""

    @abstractmethod
    def account(self) -> dict:
        """Account-level status: {status, account_number, currency, equity,
        cash, ...}. Never raises — return {} (or an error-note dict) on
        failure."""

    @abstractmethod
    def positions(self) -> list[dict]:
        """Open positions in CANONICAL shape (see normalize_position).
        Never raises — return [] on failure."""

    @abstractmethod
    def orders(self, limit: int = 50) -> list[dict]:
        """Recent orders in CANONICAL shape (see normalize_order).
        Never raises — return [] on failure."""

    @abstractmethod
    def cash(self) -> dict:
        """Available cash: {broker, cash, currency}. Never raises — return a
        zeroed dict on failure."""

    # -- optional write surface (plan P5-5) ---------------------------------
    # Read-only adapters inherit these defaults; an adapter that CAN place orders overrides
    # them. The OMS is written against this surface, so adding a broker is an adapter, not a
    # second order path. Raising here (rather than silently returning {}) is deliberate: an
    # order that was not sent must never look accepted.

    def submit(self, order: dict) -> dict:
        """Place one order. Adapters that trade must override this."""
        raise NotImplementedError(f"{self.name or type(self).__name__} is read-only: it cannot submit orders")

    def cancel(self, order_id: str) -> dict:
        raise NotImplementedError(f"{self.name or type(self).__name__} is read-only: it cannot cancel orders")

    def replace(self, order_id: str, **changes: Any) -> dict:
        raise NotImplementedError(f"{self.name or type(self).__name__} is read-only: it cannot replace orders")

    def activities(self, activity_types: str = "FILL", limit: int = 100) -> list[dict]:
        """Fills, where the broker exposes them. Empty by default."""
        return []