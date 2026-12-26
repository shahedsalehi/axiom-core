"""Options endpoints, moved verbatim out of app/main.py (wave W7-C).

Contract freeze: paths, request/response shapes and status codes here are
byte-identical to the pre-module monolith (frontend + tests depend on them).
Covers the /api/options family (7 routes):

    GET  /api/options/{symbol}/expiries
    GET  /api/options/{symbol}/chain
    GET  /api/options/{symbol}/analytics
    POST /api/options/{symbol}/snapshot
    GET  /api/options/{symbol}/iv-rank
    GET  /api/options/{symbol}/term-structure
    POST /api/options/scenario

Domain logic lives in ``app.options.*`` and is imported rather than copied.
No shared helpers from ``app/main.py`` are referenced, so no lazy imports
are needed for this module.
"""

from fastapi import APIRouter, HTTPException, Query

router = APIRouter(prefix="/api")

# Contract freeze: every (method, path) this module serves, exactly as they
# existed in app/main.py before the W7-C migration. tests/test_options_module.py
# asserts the live router matches this list 1:1.
ROUTE_INVENTORY: list[tuple[str, str]] = [
    ("GET", "/api/options/{symbol}/expiries"),
    ("GET", "/api/options/{symbol}/chain"),
    ("GET", "/api/options/{symbol}/analytics"),
    ("POST", "/api/options/{symbol}/snapshot"),
    ("GET", "/api/options/{symbol}/iv-rank"),
    ("GET", "/api/options/{symbol}/term-structure"),
    ("POST", "/api/options/scenario"),
]


@router.get("/options/{symbol}/expiries")
def api_option_expiries(symbol: str):
    """Available option expiry dates for a symbol."""
    from ...options.chains import get_expiries

    return {"symbol": symbol.upper(), "expiries": get_expiries(symbol)}


@router.get("/options/{symbol}/chain")
def api_option_chain(symbol: str, expiry: str = Query(...), force: bool = Query(False)):
    """Call + put chain for one expiry."""
    from ...options.chains import get_chain

    try:
        return get_chain(symbol, expiry, force=force)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"No option chain: {exc}") from exc


@router.get("/options/{symbol}/analytics")
def api_option_analytics(
    symbol: str,
    expiry: str = Query(...),
    spot: float = Query(None),
    force: bool = Query(False),
):
    """IV analytics snapshot: put/call ratios, max pain, IV smile, ATM IV."""
    from ...options.chains import iv_analytics

    try:
        return iv_analytics(symbol, expiry, spot=spot, force=force)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Option analytics failed: {exc}") from exc


@router.post("/options/{symbol}/snapshot")
def api_option_snapshot(symbol: str):
    """Persist a daily IV snapshot for a symbol (#58) — the raw material for
    IV rank and term structure."""
    from ...options.chains import snapshot_symbol

    try:
        return snapshot_symbol(symbol)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Snapshot failed: {exc}") from exc


@router.get("/options/{symbol}/iv-rank")
def api_option_iv_rank(symbol: str, lookback: int = Query(365, ge=30, le=2000)):
    """IV rank vs the symbol's own snapshot history (#58)."""
    from ...options.chains import iv_rank

    try:
        return iv_rank(symbol, lookback_days=lookback)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"IV rank failed: {exc}") from exc


@router.get("/options/{symbol}/term-structure")
def api_option_term_structure(symbol: str):
    """ATM IV term structure from the latest snapshot (#58)."""
    from ...options.chains import term_structure

    try:
        return term_structure(symbol)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Term structure failed: {exc}") from exc


@router.post("/options/scenario")
def api_options_scenario(payload: dict):
    """Options scenario P&L + payoff diagram (#41). Body: {spot, days_to_expiry, legs:[...], rate?}."""
    from ...options.scenario import scenario_pl

    try:
        return scenario_pl(
            spot=float(payload["spot"]),
            legs=payload.get("legs") or [],
            days_to_expiry=int(payload["days_to_expiry"]),
            rate=float(payload.get("rate", 0.05)),
            iv_override=float(payload["iv_override"]) if payload.get("iv_override") is not None else None,
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"Scenario P&L failed: {exc}") from exc
