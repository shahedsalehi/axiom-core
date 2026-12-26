"""Short-locate & borrow fee heuristic tracker.

Checks broker shortability metadata and estimates a volatility-bucket borrow fee.
Note: Axiom's default swing policy forbids short selling; bearish views use long
inverse ETFs or long puts.

Sources of truth / heuristics (all clearly labelled in the payload):
  * ``shortable`` from the broker assets API is the locate source of truth;
    a name is hard-to-borrow / recall-risk when ``shortable`` is False.
  * Real-time borrow fees are not in free broker tiers, so ``borrow_fee_bp``
    is a documented heuristic driven by 20-day realized volatility from the
    local price cache. When prices are unavailable the fee is None.
  * Reg SHO: quote last price >= $1.00, else the locate is "not locatable"
    under the Reg SHO threshold provision.
"""

from __future__ import annotations

import math
from typing import Any

# (max annualized realized-vol %, borrow fee in basis points). A name whose
# 20-day realized vol sits below a threshold maps to that threshold's fee.
_FEE_BUCKETS = [
    (15.0, 15),
    (30.0, 25),
    (50.0, 50),
    (75.0, 100),
]
_HARD_TO_BORROW_FEE_BP = 500  # floor for names the broker marks non-shortable
_HEURISTIC_DISCLAIMER = "estimated from 20-day realized volatility — not a real-time borrow fee"
_LOOKBACK_BARS = 60


def _load_closes(symbol: str) -> list[float]:
    """Recent daily close prices from the local cache (best effort, no I/O to broker)."""
    try:
        from .data.local_cache import LocalCache

        df = LocalCache().load(symbol)
    except Exception:  # noqa: BLE001
        return []
    if df is None or df.empty:
        return []
    close = df["Close"] if "Close" in df.columns else None
    if close is None:
        try:
            if len(df.columns) < 4:
                return []
            close = df.iloc[:, 3]
        except Exception:  # noqa: BLE001 — no price column, nothing to estimate from
            return []
    out: list[float] = []
    for v in close.dropna().tail(_LOOKBACK_BARS):
        try:
            out.append(float(v))
        except (TypeError, ValueError):  # noqa: PERF203
            continue
    return out


def _realized_vol(closes: list[float]) -> float | None:
    """Annualized 20-day realized volatility (%), or None with too little data."""
    if len(closes) < 21:
        return None
    returns: list[float] = []
    for i in range(1, len(closes)):
        prev, cur = closes[i - 1], closes[i]
        if prev and cur and prev > 0 and cur > 0:
            returns.append(math.log(cur / prev))
    if len(returns) < 20:
        return None
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / len(returns)
    return math.sqrt(var) * math.sqrt(252.0) * 100.0


def _fee_from_vol(vol_pct: float) -> int:
    for max_vol, fee in _FEE_BUCKETS:
        if vol_pct < max_vol:
            return fee
    return 200


def _borrow_fee(symbol: str) -> dict | None:
    """Best-effort borrow fee estimate from the realized-vol heuristic.

    Returns {fee_bp, source, disclaimer} or None when no cached prices are
    available to estimate volatility from.
    """
    closes = _load_closes(symbol)
    vol = _realized_vol(closes) if closes else None
    if vol is None:
        return None
    return {
        "fee_bp": _fee_from_vol(vol),
        "source": "heuristic: realized vol",
        "disclaimer": _HEURISTIC_DISCLAIMER,
    }


def _asset_info(client: Any, symbol: str) -> dict:
    """Safe wrapper around ``client.asset`` — never raises.

    Returns {symbol, shortable, tradable, status, note}; on failure returns
    {symbol, note: "asset lookup failed"}.
    """
    sym = str(symbol or "").upper().strip()
    if not sym:
        return {"symbol": "", "note": "empty symbol"}
    try:
        a = client.asset(sym)
        return {
            "symbol": a.get("symbol") or sym,
            "shortable": bool(a.get("shortable")),
            "tradable": bool(a.get("tradable")),
            "status": a.get("status"),
            "note": "ok",
        }
    except Exception:  # noqa: BLE001
        return {"symbol": sym, "note": "asset lookup failed"}


def _last_price(client: Any, symbol: str) -> float | None:
    """Quote last price via the broker, falling back to the cached last close."""
    try:
        q = client.quote(symbol)
        last = q.get("last")
        if last is not None:
            return float(last)
    except Exception:  # noqa: BLE001
        pass
    closes = _load_closes(symbol)
    return closes[-1] if closes else None


def _make_client(paper: bool | None = None):
    """Build the Alpaca client from configured credentials (paper override)."""
    from .data.alpaca import make_client

    return make_client(paper)


def short_locate(symbols: list[str], paper: bool | None = None) -> dict:
    """Run a short-locate for a list of symbols.

    Returns {symbols: [{symbol, shortable, borrow_fee_bp, recall_risk,
    reg_sho, note, fee_source?, fee_disclaimer?}], summary: {locatable,
    hard_to_borrow, not_locateable}}. Graceful empty on no symbols or an
    unconfigured/unreachable brokerage — never raises.
    """
    if not symbols:
        return {
            "symbols": [],
            "summary": {"locatable": 0, "hard_to_borrow": 0, "not_locateable": 0},
            "note": "No symbols supplied — provide at least one symbol to run a locate.",
        }

    rows: list[dict] = []
    locatable = hard_to_borrow = not_locateable = 0
    try:
        client = _make_client(paper)
    except Exception:  # noqa: BLE001
        client = None

    seen: set[str] = set()
    clean: list[str] = []
    for raw in symbols or []:
        sym = str(raw or "").upper().strip()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        clean.append(sym)
    if not clean:
        return {
            "symbols": [],
            "summary": {"locatable": 0, "hard_to_borrow": 0, "not_locateable": 0},
            "note": "No symbols supplied — provide at least one symbol to run a locate.",
        }

    for sym in clean:
        info = _asset_info(client, sym) if client else {"symbol": sym, "note": "brokerage not configured"}
        shortable = info.get("shortable")
        borrow = _borrow_fee(sym)
        fee_bp = None
        fee_source = None
        fee_disclaimer = None
        if borrow:
            fee_bp = borrow["fee_bp"]
            fee_source = borrow["source"]
            fee_disclaimer = borrow["disclaimer"]
        if shortable is False:
            fee_bp = max(fee_bp or 0, _HARD_TO_BORROW_FEE_BP)
            if borrow is None:
                fee_source = "hard-to-borrow floor"
        recall_risk = True if shortable is False else (False if shortable is True else None)
        price = _last_price(client, sym) if client else None
        reg_sho = (price >= 1.0) if price is not None else None
        note = info.get("note") or "ok"
        if reg_sho is False:
            note = (note + "; " if note else "") + "not executable under Reg SHO (quote below $1.00)"
        row: dict = {
            "symbol": sym,
            "shortable": shortable,
            "borrow_fee_bp": fee_bp,
            "recall_risk": recall_risk,
            "reg_sho": reg_sho,
            "note": note,
        }
        if fee_source:
            row["fee_source"] = fee_source
        if fee_disclaimer:
            row["fee_disclaimer"] = fee_disclaimer
        rows.append(row)
        if shortable is True:
            if reg_sho is False:
                not_locateable += 1
            else:
                locatable += 1
        elif shortable is False:
            hard_to_borrow += 1
        else:
            not_locateable += 1

    return {
        "symbols": rows,
        "summary": {"locatable": locatable, "hard_to_borrow": hard_to_borrow, "not_locateable": not_locateable},
    }