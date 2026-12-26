"""Watchlist endpoints, moved verbatim out of app/main.py (wave W1-B pilot).

Contract freeze: paths, request/response shapes and status codes here are
byte-identical to the pre-module monolith (frontend + tests depend on them).
The router prefix equals the legacy URL prefix; the collection root uses a
relative ``""`` path so the served route is exactly ``/api/watchlists``.

Business logic lives in ``app.watchlists`` / ``app.scores`` and is imported
rather than copied. Shared helpers that stayed in the monolith (``get_data``
in ``app/main.py``) are imported lazily inside handlers to avoid circular
imports; everything else imports at module level.
"""

import logging

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse

from ...data.local_cache import to_records

log = logging.getLogger("axiom")

router = APIRouter(prefix="/api/watchlists")


def _scope(request: Request) -> str:
    """The caller's memory-partition bucket ("" when auth is deliberately off)."""
    try:
        from ...main import _current_user

        user = _current_user(request)
        if not user:
            return ""
        return str(user.get("username") or user.get("id") or "")
    except Exception:  # noqa: BLE001 — a scoping failure must not break the page
        return ""


def _shared_bucket(wl: dict) -> bool:
    return str(wl.get("owner_user") or "").strip().lower() in (
        "",
        "legacy",
        "global",
    )


def _can_mutate(request: Request, wl: dict) -> bool:
    """A member may change their own watchlist; a shared one is an admin action.

    With auth deliberately off the caller is the operator, so the guard is
    skipped (the same rule the rest of the app uses). Reads are not gated.
    """
    from ...core.accounts import auth_enabled, can_manage, is_admin

    if not auth_enabled():
        return True
    try:
        from ...main import _current_user

        user = _current_user(request)
    except Exception:  # noqa: BLE001 — fail closed
        return False
    if not user:
        return False
    return can_manage(wl.get("owner_user"), _scope(request), is_admin(user))


@router.get("")
def api_watchlists(request: Request):
    """List the caller's watchlists plus shared/heritage ones.
    Returns {watchlists: [{name, symbols, color, created_at}]}. Never 500s."""
    from ...watchlists import load_watchlists

    try:
        return {"watchlists": load_watchlists(owner=_scope(request))}
    except Exception as exc:  # noqa: BLE001
        log.exception("Watchlists list failed")
        return {"watchlists": [], "error": f"Failed to load watchlists: {exc}"}


@router.post("")
def api_watchlists_create(request: Request, body: dict = Body(...)):
    """Create a watchlist.
    Body: {name: str, symbols?: [str], color?: str}. Returns the watchlist.
    Creating an existing name returns it unchanged. Never 500s."""
    from ...watchlists import create_watchlist

    try:
        name = (body.get("name") or "").strip()
        if not name:
            return JSONResponse(status_code=400, content={"detail": "name is required"})
        symbols = body.get("symbols") or []
        color = body.get("color")
        return create_watchlist(name, symbols, color, owner=_scope(request))
    except Exception as exc:  # noqa: BLE001
        log.exception("Watchlists create failed")
        return JSONResponse(status_code=500, content={"detail": f"Failed to create watchlist: {exc}"})


@router.post("/{name}/rename")
def api_watchlists_rename(name: str, request: Request, body: dict = Body(...)):
    """Rename a watchlist. Body: {new_name: str}. Returns the renamed watchlist. Never 500s."""
    from ...watchlists import get_watchlist, rename_watchlist

    try:
        new_name = (body.get("new_name") or "").strip()
        if not new_name:
            return JSONResponse(status_code=400, content={"detail": "new_name is required"})
        existing = get_watchlist(name, owner=_scope(request) or None)
        if existing is None:
            return JSONResponse(status_code=404, content={"detail": f"Watchlist '{name}' not found"})
        if _shared_bucket(existing) and not _can_mutate(request, existing):
            return JSONResponse(
                status_code=403,
                content={"detail": "A shared watchlist can only be renamed by an administrator."},
            )
        return rename_watchlist(name, new_name, owner=_scope(request))
    except Exception as exc:  # noqa: BLE001
        log.exception("Watchlists rename failed")
        return JSONResponse(status_code=500, content={"detail": f"Failed to rename watchlist: {exc}"})


@router.delete("/{name}")
def api_watchlists_delete(name: str, request: Request):
    """Delete a watchlist by name. Returns {deleted: bool}. Never 500s."""
    from ...watchlists import delete_watchlist, get_watchlist

    try:
        existing = get_watchlist(name, owner=_scope(request) or None)
        if existing is None:
            return JSONResponse(status_code=404, content={"detail": f"Watchlist '{name}' not found"})
        if _shared_bucket(existing) and not _can_mutate(request, existing):
            return JSONResponse(
                status_code=403,
                content={"detail": "A shared watchlist can only be deleted by an administrator."},
            )
        deleted = delete_watchlist(name, owner=_scope(request))
        if not deleted:
            return JSONResponse(status_code=404, content={"detail": f"Watchlist '{name}' not found"})
        return {"deleted": True}
    except Exception as exc:  # noqa: BLE001
        log.exception("Watchlists delete failed")
        return JSONResponse(status_code=500, content={"detail": f"Failed to delete watchlist: {exc}"})


@router.post("/{name}/symbols")
def api_watchlists_add_symbol(name: str, request: Request, body: dict = Body(...)):
    """Add a symbol to a watchlist.
    Body: {symbol: str}. Returns the updated watchlist. Never 500s."""
    from ...watchlists import add_symbol, get_watchlist

    try:
        sym = (body.get("symbol") or "").strip()
        if not sym:
            return JSONResponse(status_code=400, content={"detail": "symbol is required"})
        existing = get_watchlist(name, owner=_scope(request) or None)
        if existing is None:
            return JSONResponse(status_code=404, content={"detail": f"Watchlist '{name}' not found"})
        if _shared_bucket(existing) and not _can_mutate(request, existing):
            return JSONResponse(
                status_code=403,
                content={"detail": "A shared watchlist can only be changed by an administrator."},
            )
        updated = add_symbol(name, sym, owner=_scope(request))
        if updated is None:
            return JSONResponse(status_code=404, content={"detail": f"Watchlist '{name}' not found"})
        return updated
    except Exception as exc:  # noqa: BLE001
        log.exception("Watchlists add symbol failed")
        return JSONResponse(status_code=500, content={"detail": f"Failed to add symbol: {exc}"})


@router.delete("/{name}/symbols/{symbol}")
def api_watchlists_remove_symbol(name: str, symbol: str, request: Request):
    """Remove a symbol from a watchlist. Returns the updated watchlist. Never 500s."""
    from ...watchlists import get_watchlist, remove_symbol

    try:
        existing = get_watchlist(name, owner=_scope(request) or None)
        if existing is None:
            return JSONResponse(status_code=404, content={"detail": f"Watchlist '{name}' not found"})
        if _shared_bucket(existing) and not _can_mutate(request, existing):
            return JSONResponse(
                status_code=403,
                content={"detail": "A shared watchlist can only be changed by an administrator."},
            )
        updated = remove_symbol(name, symbol, owner=_scope(request))
        if updated is None:
            return JSONResponse(status_code=404, content={"detail": f"Watchlist '{name}' not found"})
        return updated
    except Exception as exc:  # noqa: BLE001
        log.exception("Watchlists remove symbol failed")
        return JSONResponse(status_code=500, content={"detail": f"Failed to remove symbol: {exc}"})


@router.get("/{name}/alerts")
def api_watchlists_alerts(name: str, request: Request):
    """Evaluate AI triggers + scores for every symbol in a watchlist.
    Returns {name, symbols: [{symbol, price, score, alerts: [trigger...]}]},
    where each alert is {trigger, level, message}. Never 500s."""
    from datetime import datetime, timezone

    from ...main import get_data
    from ...scores import compute_symbol_score
    from ...watchlists import get_watchlist

    generated_at = datetime.now(timezone.utc).isoformat()
    try:
        wl = get_watchlist(name, owner=_scope(request))
        if wl is None:
            return JSONResponse(status_code=404, content={"detail": f"Watchlist '{name}' not found"})
        symbols = wl.get("symbols") or []

        rows_out: list[dict] = []
        for sym in symbols:
            row: dict = {"symbol": sym, "price": None, "score": None, "alerts": []}
            try:
                df = get_data(sym, auto_fetch=False)
                if df is None or df.empty:
                    continue
                records = to_records(df)
                last_close = float(df["Close"].iloc[-1])
                row["price"] = last_close if last_close == last_close else None
                score_res = compute_symbol_score(sym, records)
                row["score"] = score_res.get("score")
                from ...watchlists import evaluate_triggers

                hits = evaluate_triggers([sym], {sym: records})
                row["alerts"] = hits
            except HTTPException:
                continue
            except Exception as exc:  # noqa: BLE001
                log.warning("Watchlist alerts: could not load %s (%s)", sym, exc)
                continue
            rows_out.append(row)

        return {"name": name, "symbols": rows_out, "generated_at": generated_at}
    except Exception as exc:  # noqa: BLE001
        log.exception("Watchlists alerts failed")
        return {"name": name, "symbols": [], "generated_at": generated_at, "error": f"Failed: {exc}"}
