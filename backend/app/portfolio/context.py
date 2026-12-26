"""Shared broker/portfolio context for Today and the Desk Run (review #2 Q0-6/Q0-7).

Both surfaces made the same three mistakes: they hard-wired the paper account, passed
``stop_symbols=set()`` after a failed broker call (so every stopped position was accused of having
no stop), and passed empty earnings/DTE maps (so two monitor rules could never fire). This module
resolves those once, with the rule AGENTS.md already states: **None means unknown**.

It also reads the configured execution mode from the policy, so a graduated account does not keep
showing the paper book.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from typing import Any

log = logging.getLogger("axiom.portfolio.context")

_OCC_RE = re.compile(r"^([A-Z]{1,6})(\d{6})([CP])(\d{8})$")


def resolve_mode(policy: dict) -> str:
    """The account the desk is looking at: the policy's execution mode, paper by default."""
    mode = str(((policy or {}).get("execution") or {}).get("mode") or "paper").lower()
    return mode if mode in ("paper", "live") else "paper"


def client_for_mode(mode: str):
    """A broker client for an explicit mode (never a default that could drift to live)."""
    from ..main import _alpaca_client

    return _alpaca_client(str(mode).lower() != "live")


def broker_context(mode: str) -> dict:
    """Equity, buying power and the set of symbols with a live stop.

    ``stop_symbols`` is ``None`` when the broker cannot be read. That distinction is load-bearing:
    an empty set means "checked, nothing has a stop"; None means "we do not know", and the monitor
    must not raise an alarm on an unknown.

    A bracket's stop leg is ``held`` while its parent is filled, so ``status="open"`` alone is
    not enough: the leg is neither open nor top-level. The stop scan reads ``open`` and ``all``
    with ``nested=true`` and includes a non-dead child leg. That is what a filled 37-share USO
    bracket looks like, and missing it produced a false "position without a stop" alert.
    """
    out: dict[str, Any] = {
        "mode": mode,
        "configured": False,
        "equity": None,
        "buying_power": None,
        "stop_symbols": None,
        "error": "",
    }
    try:
        client = client_for_mode(mode)
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)
        return out
    out["configured"] = bool(getattr(client, "configured", False))
    if not out["configured"]:
        out["error"] = "Alpaca is not configured"
        return out
    try:
        acct = client.account() or {}
        out["equity"] = acct.get("equity")
        out["buying_power"] = acct.get("buying_power")
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"account: {exc}"
    try:
        out["stop_symbols"] = _stop_symbols(client)
    except Exception as exc:  # noqa: BLE001 — unknown, not empty
        out["stop_symbols"] = None
        out["error"] = (out["error"] + f"; orders: {exc}").strip("; ")
    out["client"] = client
    return out


#: Terminal order statuses. A bracket's stop leg is ``held`` until the parent fills and ``new``
#: while it is working; both are live. Keep this in sync with ``execution.oms``.
_DEAD_ORDER_STATUSES = frozenset(
    {"canceled", "cancelled", "done_for_day", "expired", "filled", "rejected", "replaced"}
)


def _stop_symbols(client) -> set[str]:
    """Symbols with a live stop, including a bracket/OCO child leg."""
    rows: list[dict] = []
    errors: list[Exception] = []
    attempts = (
        {"status": "open", "limit": 500, "nested": True},
        {"status": "all", "limit": 500, "nested": True},
    )
    for kwargs in attempts:
        try:
            try:
                rows.extend(client.orders(**kwargs) or [])
            except TypeError:  # an adapter that predates `nested`
                fallback = dict(kwargs)
                fallback.pop("nested", None)
                rows.extend(client.orders(**fallback) or [])
        except Exception as exc:  # noqa: BLE001 — one query may still answer
            errors.append(exc)
    if errors and not rows:
        raise errors[-1]
    stops: set[str] = set()
    for parent in rows:
        symbol = str(parent.get("symbol") or "").upper()
        if (
            parent.get("stop_price")
            and str(parent.get("status") or "").lower() not in _DEAD_ORDER_STATUSES
        ):
            stops.add(symbol)
        for leg in parent.get("legs") or []:
            if str(leg.get("status") or "").lower() in _DEAD_ORDER_STATUSES:
                continue
            if leg.get("stop_price"):
                stops.add(symbol or str(leg.get("symbol") or "").upper())
    return stops


def dte_from_occ(symbol: str, today: date | None = None) -> int | None:
    """Days to expiry for an OCC option symbol, or None when it is not one."""
    m = _OCC_RE.match(str(symbol or "").upper())
    if not m:
        return None
    try:
        expiry = datetime.strptime(m.group(2), "%y%m%d").date()
    except ValueError:
        return None
    return (expiry - (today or date.today())).days


def option_dte_map(symbols: list[str]) -> dict[str, int]:
    """DTE for any option positions (parsed from the OCC symbol; no network)."""
    out: dict[str, int] = {}
    for sym in symbols or []:
        dte = dte_from_occ(sym)
        if dte is not None:
            out[str(sym).upper()] = dte
    return out


def option_quote_map(client, symbols: list[str]) -> dict[str, float]:
    """Mid prices for held option contracts (Q3-5).

    ``get_quotes`` cannot price an OCC symbol, so the monitor's option mark was always missing and
    the decay rule never had a price to compare. This asks the options data API per held contract —
    bounded to a handful of positions, and guarded: one failed snapshot leaves that mark absent
    rather than inventing one.
    """
    out: dict[str, float] = {}
    for sym in symbols or []:
        occ = str(sym or "").upper()
        if dte_from_occ(occ) is None:
            continue
        try:
            snap = client.option_snapshot(occ) or {}
            mid = snap.get("mid") or snap.get("last")
            if mid:
                out[occ] = float(mid)
        except Exception:  # noqa: BLE001
            continue
    return out


def earnings_map(symbols: list[str], limit: int = 20) -> dict[str, int]:
    """Days to the next earnings date for held symbols, from the events calendar.

    Guarded and bounded: this is context for a monitor rule, not a reason to block a page. A
    symbol whose date cannot be established is simply absent (unknown, not "no earnings").
    """
    out: dict[str, int] = {}
    syms = [str(s).upper() for s in (symbols or []) if s][:limit]
    if not syms:
        return out
    try:
        from ..events import _earnings_events

        events = _earnings_events(30, syms) or []
    except Exception:  # noqa: BLE001
        return out
    today = date.today()
    for event in events:
        sym = str(event.get("symbol") or "").upper()
        when = event.get("date") or event.get("when") or event.get("start")
        if not sym or not when:
            continue
        try:
            d = datetime.strptime(str(when)[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        days = (d - today).days
        if 0 <= days <= 30:
            out[sym] = days if sym not in out else min(out[sym], days)
    return out
