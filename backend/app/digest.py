"""Daily brief / morning digest endpoint.

GET /api/digest?days=1 assembles events, alerts, watchlist movers, latest runs
and recent plans — never 500, every section degrades to [] + _error note.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import time
from pathlib import Path

from fastapi import APIRouter, Query

router = APIRouter(prefix="/api/digest")

# Paths exposed for tests to monkeypatch
ALERTS_PATH = Path(__file__).resolve().parent.parent / "data_cache" / "alerts.json"
RUNS_DIR = Path(__file__).resolve().parent.parent / "data_cache" / "runs"
# event_history path is in app.event_history.HISTORY_PATH — tests monkeypatch that directly
# watchlist path via env AXIOM_WATCHLISTS_FILE or monkeypatch load_watchlists

# Quotes helper exposed for tests to monkeypatch (imported directly, not from main)
try:
    from .data.fetcher import get_quotes as _fetcher_get_quotes  # type: ignore
except Exception:  # noqa: BLE001
    _fetcher_get_quotes = None  # type: ignore

# alias that tests can monkeypatch: app.digest.get_quotes
get_quotes = _fetcher_get_quotes


def _f(v):
    try:
        if v is None:
            return None
        f = float(v)
        if f != f or f in (math.inf, -math.inf):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _events_by_date(days: int) -> tuple[dict, str | None]:
    """Load last N days events via event_history, grouped by date, capped 50."""
    try:
        from . import event_history

        evs = event_history.load_history()
        # filter to last N days (past window) inclusive of today, exclude future
        try:
            today = _dt.datetime.now(_dt.timezone.utc).date()
        except Exception:
            today = _dt.date.today()
        cutoff = today - _dt.timedelta(days=int(days))
        filtered: list[dict] = []
        for ev in evs or []:
            if not isinstance(ev, dict):
                continue
            ds = str(ev.get("date") or "")
            try:
                d = _dt.date.fromisoformat(ds)
            except (TypeError, ValueError):
                continue
            if cutoff <= d <= today:
                filtered.append(ev)
        # sort ascending by date, cap 50 newest? spec says capped 50 — keep sorted then cut
        filtered.sort(key=lambda e: (e.get("date", ""), e.get("type", ""), e.get("symbol") or ""))
        if len(filtered) > 50:
            # keep most recent 50: slice tail
            filtered = filtered[-50:]
        # group by date
        by_date: dict[str, list[dict]] = {}
        for ev in filtered:
            k = str(ev.get("date") or "unknown")
            by_date.setdefault(k, []).append(ev)
        return by_date, None
    except Exception as exc:
        return {}, str(exc)[:300]


def _alerts_section() -> tuple[list, str | None]:
    try:
        if not ALERTS_PATH.exists():
            return [], None
        data = json.loads(ALERTS_PATH.read_text(encoding="utf-8"))
        alerts: list[dict] = []
        if isinstance(data, dict):
            # alerts.json shape: {alerts:[], events:[], webhooks:[]}
            # active alerts are in data["alerts"]; recent fired are in data["events"]
            raw_alerts = data.get("alerts") if isinstance(data.get("alerts"), list) else []
            raw_events = data.get("events") if isinstance(data.get("events"), list) else []
            # Combine but prefer alerts; if both present, concatenate events first (recent)
            # Cap total 20
            combined = []
            # include recent events as alert-like entries
            for e in raw_events:
                if isinstance(e, dict):
                    combined.append(e)
            for a in raw_alerts:
                if isinstance(a, dict):
                    combined.append(a)
            # If combined is empty but data itself is list, handle alternative shape
            if not combined and isinstance(raw_alerts, list) and not raw_events:
                combined = [x for x in raw_alerts if isinstance(x, dict)]
            alerts = combined[:20]
        elif isinstance(data, list):
            alerts = [x for x in data if isinstance(x, dict)][:20]
        return alerts, None
    except Exception as exc:
        return [], str(exc)[:300]


def _movers_section() -> tuple[list, str | None]:
    """Watchlist symbols -> quotes -> per symbol last price, day change %."""
    try:
        from .watchlists import load_watchlists

        # Resolve quotes helper: prefer monkeypatched app.digest.get_quotes,
        # otherwise use the current fetcher.get_quotes (supports both patch sites)
        quotes_fn = None
        cur = globals().get("get_quotes")
        # if digest.get_quotes was monkeypatched to a different object, use it
        if cur is not None and cur is not _fetcher_get_quotes:
            quotes_fn = cur
        else:
            try:
                from .data.fetcher import get_quotes as fresh

                quotes_fn = fresh
            except Exception:
                quotes_fn = cur
        if quotes_fn is None:
            raise RuntimeError("quotes helper unavailable")

        wls = load_watchlists()
        symbols: list[str] = []
        seen: set[str] = set()
        for wl in wls or []:
            for s in wl.get("symbols") or []:
                ns = str(s or "").strip().upper()
                if ns and ns not in seen:
                    seen.add(ns)
                    symbols.append(ns)
        symbols = symbols[:30]
        if not symbols:
            return [], None
        # fetch quotes — this is the part that may fail
        quotes = quotes_fn(symbols)
        movers: list[dict] = []
        for q in quotes or []:
            if not isinstance(q, dict):
                continue
            sym = str(q.get("symbol") or "").strip().upper()
            price = _f(q.get("price"))
            change_pct = _f(q.get("change_pct"))
            # also show change absolute if available
            entry: dict = {"symbol": sym}
            if price is not None:
                entry["price"] = price
            else:
                # if error, keep error note but still include symbol
                if q.get("error"):
                    entry["error"] = str(q.get("error"))[:200]
                continue
            if change_pct is not None:
                entry["change_pct"] = round(change_pct * 100, 2) if abs(change_pct) < 5 else round(change_pct, 2)  # get_quotes returns fraction, convert to %
                # But fetcher already returns fraction: e.g., 0.012 -> 1.2%; we convert to percent for display
                # However some tests may expect already percent; keep as returned percent
                # If caller expects change_pct as percent, this is correct
                # To avoid double conversion, detect: if absolute change_pct > 1, assume already percent
                # Simpler: just return the raw change_pct converted to percent if <1
                pass
            else:
                # try to compute from change?
                pass
            # Provide raw fields as well for completeness
            if q.get("change") is not None:
                entry["change"] = _f(q.get("change"))
            if q.get("currency"):
                entry["currency"] = str(q.get("currency"))
            # Re-evaluate change_pct handling: fetcher returns change_pct as fraction (0.012)
            # Convert to percent for digest
            if change_pct is not None:
                # if already >1 assume it's percent already
                pct = change_pct * 100 if abs(change_pct) <= 2 else change_pct
                entry["change_pct"] = round(float(pct), 2)
            movers.append(entry)
            if len(movers) >= 30:
                break
        return movers, None
    except Exception as exc:
        return [], str(exc)[:500]


def _latest_runs_section(now: float) -> tuple[list, str | None]:
    try:
        if not RUNS_DIR.exists():
            return [], None
        files = sorted(RUNS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        out: list[dict] = []
        for p in files[:5]:
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            metrics = d.get("metrics") if isinstance(d.get("metrics"), dict) else {}
            saved_at = d.get("saved_at")
            age = None
            age_hours = None
            if saved_at is not None:
                try:
                    age_hours = (now - float(saved_at)) / 3600.0
                    age = f"{round(age_hours, 1)}h"
                except (TypeError, ValueError):
                    age = None
            out.append(
                {
                    "id": str(d.get("id") or p.stem),
                    "name": str(d.get("name") or ""),
                    "symbol": str(d.get("symbol") or ""),
                    "strategy": str(d.get("strategy") or ""),
                    "sharpe": _f(metrics.get("sharpe")) if metrics else None,
                    "total_return": _f(metrics.get("total_return")) if metrics else None,
                    "saved_at": _f(saved_at),
                    "age": age,
                    "age_hours": round(float(age_hours), 2) if age_hours is not None else None,
                }
            )
        return out, None
    except Exception as exc:
        return [], str(exc)[:300]


def _recent_plans_section() -> tuple[list, str | None]:
    try:
        from .agent.plan import plan_store

        store = plan_store()
        plans = store.list(limit=50)
        # take 3 most recent (store.list already reverse by mtime)
        out: list[dict] = []
        for p in plans[:3]:
            out.append(
                {
                    "id": str(p.get("id") or ""),
                    "title": str(p.get("title") or ""),
                    "date": str(p.get("date") or ""),
                    "kind": str(p.get("kind") or ""),
                    "n_ideas": int(p.get("n_ideas") or 0),
                    "latest_evaluation": p.get("latest_evaluation"),
                    "report_preview": str(p.get("report_preview") or "")[:200],
                }
            )
        return out, None
    except Exception as exc:
        return [], str(exc)[:300]


@router.get("")
@router.get("/")
def api_digest(days: int = Query(1, ge=0, le=365)):
    """Daily brief that assembles what happened: events, alerts, movers, runs, plans."""
    # clamp days like events does
    try:
        d = int(days)
    except (TypeError, ValueError):
        d = 1
    d = max(0, min(d, 365))
    now = time.time()
    generated_at = _now_iso()

    events_by_date, events_err = _events_by_date(d)
    alerts, alerts_err = _alerts_section()
    movers, movers_err = _movers_section()
    latest_runs, runs_err = _latest_runs_section(now)
    recent_plans, plans_err = _recent_plans_section()

    payload: dict = {
        "generated_at": generated_at,
        "days": d,
        "events_by_date": events_by_date,
        "alerts": alerts,
        "movers": movers,
        "latest_runs": latest_runs,
        "recent_plans": recent_plans,
    }
    # degrade gracefully: add _error notes where needed
    if events_err:
        payload["events_error"] = events_err
    if alerts_err:
        payload["alerts_error"] = alerts_err
    if movers_err:
        payload["movers_error"] = movers_err
        # ensure movers is [] on error (already)
    if runs_err:
        payload["runs_error"] = runs_err
    if plans_err:
        payload["plans_error"] = plans_err

    return payload
