"""Forward event calendar + plan/watchlist overlap alerts (feature #23).

A Bloomberg-CAL / no-news-trading-prop style forward calendar of market-moving
events — earnings dates, curated macro releases (Fed/CPI/NFP/claims), and
projected ex-dividend dates — with alerts when an OPEN plan OR a watchlist
symbol holds through an event, so a trader isn't blindsided by an earnings
print invalidating a momentum thesis.

REUSE (never duplicate):
  - earnings dates: the same forward yfinance rows as the research tool, with
    a fallback to ``app.earnings.recent_news`` +
    ``app.earnings._extract_earnings_date`` (news-headline date inference).
  - ex-dividend projection: the ``Close / CloseRaw`` ratio-jump detection used
    by ``app.analytics.dividend_analysis`` (feature #29).
  - open plans: ``app.agent.plan.plan_store`` (list + get).
  - watchlists: ``app.watchlists.load_watchlists``.

Every function is resilient: missing sources degrade to empty lists plus a
``note`` rather than raising, so callers (and the /api/events route) never get
a 500. All returned values are JSON-safe native types.
"""

from __future__ import annotations

import datetime as _dt
import logging
import math
from typing import Any

log = logging.getLogger("axiom.events")

# history persistence (feature #23 extension) — import at module level so
# tests can monkeypatch `events.event_history.HISTORY_PATH`
try:
    from . import event_history  # noqa: F401
except Exception:  # noqa: BLE001
    event_history = None  # type: ignore

# A plan is treated as OPEN unless it carries an explicit status in a closed
# state (the plan store has no status today; this future-proofs the gate).
_CLOSED_PLAN_STATUSES = {
    "closed", "completed", "done", "executed", "archived", "cancelled", "rejected",
}

_MIN_DAYS = 1
_MAX_DAYS = 90
_MAX_SYMBOLS = 40
_MAX_CACHE_SCAN = 120
_EXDIV_JUMP_THRESHOLD = 0.005  # 0.5% ratio jump ~ a dividend payout
# Only project a future ex-div if the most recent detected payout is reasonably
# recent (within ~2 years); otherwise the median-gap projection is unreliable
# (F15).
_EXDIV_MAX_LAST_AGE_DAYS = 730


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _norm(sym: Any) -> str:
    return str(sym or "").strip().upper()


def _clamp_days(days: Any) -> int:
    try:
        d = int(days)
    except (TypeError, ValueError):
        d = 30
    return max(_MIN_DAYS, min(d, _MAX_DAYS))


def _json_safe(obj: Any) -> Any:
    """Recursively coerce a value tree to JSON-safe native types."""
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, (_dt.datetime, _dt.date)):
        return obj.isoformat()
    if obj is None or isinstance(obj, (str, int, bool)):
        return obj
    try:
        return str(obj)
    except Exception:  # noqa: BLE001
        return None


def calendar_as_of() -> _dt.date:
    """Return the UTC date used by the event calendar's forward window."""
    return _dt.datetime.now(_dt.timezone.utc).date()


def _in_window(date_str: Any, days: int, *, as_of: _dt.date | None = None) -> bool:
    """True when an ISO date falls inside [today, today+days] inclusive.

    ``today`` uses UTC (``datetime.now(timezone.utc).date()``) to match the
    UTC conventions used everywhere else in the app (F7).
    """
    try:
        d = _dt.date.fromisoformat(str(date_str))
    except (TypeError, ValueError):
        return False
    today = as_of if as_of is not None else calendar_as_of()
    return today <= d <= today + _dt.timedelta(days=days)


def _ev(
    date: str,
    etype: str,
    name: str,
    note: str,
    source: str,
    symbol: str | None = None,
) -> dict:
    return {
        "date": date,
        "type": etype,  # earnings | macro | exdiv
        "symbol": symbol,
        "name": name,
        "note": note,
        "source": source,
    }


def _dedupe(events: list[dict]) -> list[dict]:
    seen: set[tuple] = set()
    out: list[dict] = []
    for e in events:
        key = (e.get("date", ""), e.get("type", ""), e.get("symbol") or "", e.get("name", ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


# FOMC holds ~8 meetings a year, not every month: it skips Feb, Apr, Aug
# (and some years Oct/Nov vary). Only emit a "rate decision" on the standard
# meeting months' 3rd Wednesday (F2).
_FOMC_MONTHS = {1, 3, 5, 6, 7, 9, 10, 12}


def _macro_events(days: int) -> list[dict]:
    """Curated macro calendar for the next ``days`` days (approx dates).

    A small static template of known recurring Fed/CPI/release dates computed
    relative to the current month — clearly labeled approximate. Live sources
    need a paid feed (see app/agent/morning.py's ECON_CALENDAR note).
    """
    start = _dt.datetime.now(_dt.timezone.utc).date()
    end = start + _dt.timedelta(days=days)
    out: list[dict] = []
    d = start
    while d <= end:
        # 1st Friday of the month — jobs report
        if d.weekday() == 4 and d.day <= 7:
            out.append(
                _ev(d.isoformat(), "macro", "Non-farm payrolls & unemployment rate",
                    "Jobs report (1st Friday of the month).", "curated macro calendar (approx)")
            )
        # mid-month CPI / PPI on a weekday (~12th / 14th)
        if d.day in (12, 13) and d.weekday() < 5:
            out.append(
                _ev(d.isoformat(), "macro", "Consumer Price Index (CPI)",
                    "Approx mid-month CPI release — market-moving inflation print.",
                    "curated macro calendar (approx)")
            )
        if d.day in (14, 15) and d.weekday() < 5:
            out.append(
                _ev(d.isoformat(), "macro", "Producer Price Index (PPI)",
                    "Approx PPI release (day after CPI).", "curated macro calendar (approx)")
            )
        # FOMC decision ~ 3rd Wednesday, only in actual meeting months (F2)
        if d.weekday() == 2 and 15 <= d.day <= 21 and d.month in _FOMC_MONTHS:
            out.append(
                _ev(d.isoformat(), "macro", "FOMC rate decision",
                    "Approx FOMC meeting-week decision (standard meeting months only).",
                    "curated macro calendar (approx)")
            )
        # weekly releases
        if d.weekday() == 3:  # Thursday
            out.append(
                _ev(d.isoformat(), "macro", "Initial jobless claims",
                    "Weekly jobless claims release.", "curated macro calendar (approx)")
            )
        if d.weekday() == 2:  # Wednesday
            out.append(
                _ev(d.isoformat(), "macro", "EIA crude oil inventories",
                    "Weekly EIA petroleum inventories release.",
                    "curated macro calendar (approx)")
            )
        # quarterly GDP advance ~ 4th Thursday-ish of the month — only the
        # first month of each quarter (Jan/Apr/Jul/Oct) (F3)
        if d.weekday() == 3 and 22 <= d.day <= 28 and d.month in (1, 4, 7, 10):
            out.append(
                _ev(d.isoformat(), "macro", "GDP (advance estimate)",
                    "Approx quarterly GDP release (Jan/Apr/Jul/Oct).", "curated macro calendar (approx)")
            )
        d += _dt.timedelta(days=1)
    return out


def non_company_symbols() -> set[str]:
    """Known instruments that do not publish company earnings."""
    from .swing_universe import load as load_swing_universe
    from .universe import build_universe

    non_company = {symbol for symbol, row in build_universe().items() if row["asset_class"] != "equity"}
    return non_company | {row["symbol"] for row in load_swing_universe() if row["asset_class"] == "etf"}


def upcoming_earnings_rows(symbol: str, days: int, *, as_of: _dt.date | None = None) -> list[dict]:
    """Dated provider entries in the requested forward window."""
    import yfinance as yf

    as_of = calendar_as_of() if as_of is None else as_of
    t = yf.Ticker(symbol)
    dates = t.get_earnings_dates(limit=12)
    if dates is None or dates.empty:
        return []
    out: list[dict] = []
    for d, row in dates.iterrows():
        ds = str(d.date())
        if not _in_window(ds, days, as_of=as_of):
            continue
        eps_est = None
        try:
            v = row.get("EPS Estimate")
            if v == v and v is not None:  # not NaN
                eps_est = float(v)
        except Exception:  # noqa: BLE001
            eps_est = None
        if eps_est is not None and not math.isfinite(eps_est):
            eps_est = None
        out.append({"date": ds, "eps_estimate": eps_est})
    return sorted(out, key=lambda item: item["date"])


def _earnings_dates_yf(symbol: str, days: int) -> list[dict]:
    """Render the provider's forward company earnings events for the calendar."""
    out = []
    for row in upcoming_earnings_rows(symbol, days):
        estimate = row["eps_estimate"]
        note = f"EPS estimate: {estimate:.2f}" if estimate is not None else ""
        out.append(_ev(row["date"], "earnings", f"{symbol.upper()} earnings", note,
                       "yfinance earnings calendar", symbol.upper()))
    return out


def _earnings_dates_news(symbol: str, days: int) -> list[dict]:
    """Fallback: infer the next earnings date from news headlines.

    Reuses ``app.earnings.recent_news`` + ``app.earnings._extract_earnings_date``
    so the calendar shares the app's existing earnings-date logic.
    """
    from .earnings import _extract_earnings_date, recent_news

    news = recent_news(symbol, limit=15)
    ds = _extract_earnings_date(news)
    if not ds or not _in_window(ds, days):
        return []
    return [
        _ev(
            ds, "earnings", f"{symbol.upper()} earnings",
            "Inferred from recent earnings headlines (approx).",
            "earnings news scan", symbol.upper(),
        )
    ]


def _earnings_events(days: int, symbols: list[str]) -> list[dict]:
    """Earnings events for many symbols: yfinance first, news inference fallback."""
    events: list[dict] = []
    excluded = non_company_symbols()
    for sym in symbols:
        sym = _norm(sym)
        if not sym or sym in excluded:
            continue
        try:
            got = _earnings_dates_yf(sym, days)
            if got:
                events.extend(got)
                continue
        except Exception as exc:  # noqa: BLE001 — one symbol must not break the calendar
            log.debug("events: yfinance earnings failed for %s: %s", sym, exc)
        try:
            events.extend(_earnings_dates_news(sym, days))
        except Exception as exc:  # noqa: BLE001
            log.debug("events: news earnings failed for %s: %s", sym, exc)
    return events


def _exdiv_events(days: int) -> list[dict]:
    """Projected ex-dividend dates from the cached raw/adjusted price basis.

    Uses the same ``Close / CloseRaw`` ratio-jump proxy as
    ``app.analytics.dividend_analysis``: jumps mark historical ex-div dates, and
    the median gap between them projects the NEXT ex-dividend date. Symbols
    without cached raw prices (or too few payouts) are skipped gracefully.
    """
    from .data.local_cache import LocalCache

    cache = LocalCache()
    events: list[dict] = []
    now_date = _dt.datetime.now(_dt.timezone.utc).date()
    for sym in cache.cached_symbols()[: _MAX_CACHE_SCAN]:
        sym = _norm(sym)
        if not sym:
            continue
        try:
            df = cache.load(sym)
            if df is None or df.empty or "CloseRaw" not in df.columns or "Close" not in df.columns:
                continue
            ratio = df["Close"] / df["CloseRaw"]
            jumps = ratio.pct_change()
            # Only a finite ratio jump counts — a zero/NaN CloseRaw would make
            # the ratio (and its pct_change) inf/NaN, which must NOT fabricate a
            # bogus ex-div (F15).
            mask = jumps.map(
                lambda v: isinstance(v, float) and math.isfinite(v) and v > _EXDIV_JUMP_THRESHOLD
            )
            exdiv = [ts.date() for ts in jumps.index[mask]]
            if len(exdiv) < 2:
                continue
            gaps = sorted((exdiv[i + 1] - exdiv[i]).days for i in range(len(exdiv) - 1))
            # Median gap: average the two middle gaps for an even count (F15).
            if len(gaps) % 2 == 1:
                median_gap = gaps[len(gaps) // 2]
            else:
                mid = len(gaps) // 2
                median_gap = (gaps[mid - 1] + gaps[mid]) / 2.0
            last = exdiv[-1]
            # Skip the projection when the last payout is too old — the median
            # gap is no longer a reliable predictor (F15).
            if (now_date - last).days > _EXDIV_MAX_LAST_AGE_DAYS:
                continue
            next_date = last + _dt.timedelta(days=median_gap)
            if not _in_window(next_date.isoformat(), days):
                continue
            events.append(
                _ev(
                    next_date.isoformat(), "exdiv", f"{sym} ex-dividend",
                    f"Projected from {len(exdiv)} historical payouts (median gap {median_gap:g}d) — approx.",
                    "cached Close/CloseRaw dividend proxy", sym,
                )
            )
        except Exception as exc:  # noqa: BLE001 — one symbol must not break the calendar
            log.debug("events: exdiv failed for %s: %s", sym, exc)
    return events


# ---------------------------------------------------------------------------
# Plan + watchlist overlap sources
# ---------------------------------------------------------------------------


def _is_open(plan: dict) -> bool:
    status = str(plan.get("status") or "").strip().lower()
    if not status:
        return True  # the plan store has no status today -> treat as open
    return status not in _CLOSED_PLAN_STATUSES


def _load_open_plans() -> list[dict]:
    """OPEN plans (status not closed) with their held/tracked symbols."""
    from .agent.plan import plan_store

    store = plan_store()
    out: list[dict] = []
    for p in store.list(limit=200):
        full = store.get(p["id"])
        if full is None or not _is_open(full):
            continue
        syms: set[str] = set()
        for idea in full.get("trade_plan") or []:
            s = _norm(idea.get("symbol"))
            if s:
                syms.add(s)
        s = _norm(full.get("symbol"))
        if s:
            syms.add(s)
        if not syms:
            continue
        out.append(
            {
                "id": str(full.get("id") or ""),
                "title": str(full.get("title") or ""),
                "symbols": sorted(syms),
            }
        )
    return out


def _load_watchlists() -> list[dict]:
    """Persisted watchlists (reusing app.watchlists) with their symbols."""
    from .watchlists import load_watchlists

    out: list[dict] = []
    for wl in load_watchlists():
        syms = sorted({_norm(s) for s in (wl.get("symbols") or []) if _norm(s)})
        if not syms:
            continue
        out.append({"name": str(wl.get("name") or ""), "symbols": syms})
    return out


def _candidate_symbols(paper: bool | None = None, limit: int = _MAX_SYMBOLS) -> list[str]:
    """Symbols worth watching: cached + watchlists + open plans + paper positions."""
    syms: set[str] = set()
    try:
        from .data.local_cache import LocalCache

        for s in LocalCache().cached_symbols():
            s = _norm(s)
            if s:
                syms.add(s)
    except Exception as exc:  # noqa: BLE001
        log.warning("events: cached symbols unavailable: %s", exc)
    try:
        for wl in _load_watchlists():
            syms.update(wl["symbols"])
    except Exception:  # noqa: BLE001
        pass
    try:
        for p in _load_open_plans():
            syms.update(p["symbols"])
    except Exception:  # noqa: BLE001
        pass
    try:
        from .data.alpaca import make_client

        client = make_client(paper)
        if client.configured:
            for pos in client.positions():
                s = _norm(pos.get("symbol"))
                if s:
                    syms.add(s)
    except Exception as exc:  # noqa: BLE001 — unconfigured brokerage degrades gracefully
        log.debug("events: alpaca positions unavailable: %s", exc)
    return sorted(syms)[: int(limit)]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_calendar(
    days: int = 30,
    paper: bool | None = None,
    symbols: list[str] | None = None,
) -> dict:
    """Aggregate a forward event calendar for the next ``days`` days.

    Combines (a) earnings dates (yfinance + news fallback, reusing earnings.py),
    (b) a curated macro calendar of known Fed/CPI/release dates, and (c)
    projected ex-dividend dates from the cached raw/adjusted price basis.
    Returns ``{events: [...], generated_at, window_days, note}``. Each event is
    ``{date, type(earnings|macro|exdiv), symbol?, name, note, source}``. Every
    source degrades to empty + a note; never raises.
    """
    days = _clamp_days(days)
    events: list[dict] = []
    notes: list[str] = []

    try:
        syms = list(symbols) if symbols is not None else _candidate_symbols(paper=paper)
        events.extend(_earnings_events(days, syms))
    except Exception as exc:  # noqa: BLE001
        log.warning("events: earnings dates unavailable: %s", exc)
        notes.append(f"Earnings dates unavailable: {exc}")

    try:
        events.extend(_macro_events(days))
    except Exception as exc:  # noqa: BLE001
        log.warning("events: macro calendar unavailable: %s", exc)
        notes.append(f"Macro calendar unavailable: {exc}")

    try:
        events.extend(_exdiv_events(days))
    except Exception as exc:  # noqa: BLE001
        log.warning("events: ex-dividend dates unavailable: %s", exc)
        notes.append(f"Ex-dividend dates unavailable: {exc}")

    events = _dedupe(events)
    events.sort(key=lambda e: (e.get("date", ""), e.get("type", ""), e.get("symbol") or ""))
    if not events:
        notes.append("No event sources returned data — try again later or check connectivity.")

    return {
        "events": _json_safe(events),
        "generated_at": _now_iso(),
        "window_days": days,
        "note": " | ".join(notes) if notes else "",
    }


def _overlap_message(event: dict, plans: list[dict], watchlists: list[dict]) -> str:
    sym = _norm(event.get("symbol")) or "the asset"
    etype = str(event.get("type") or "event")
    d = str(event.get("date") or "")
    head = f"{sym} {etype} on {d}" if d else f"{sym} {etype}"
    parts: list[str] = []
    if plans:
        names = ", ".join(f"'{p['title'] or p['id']}'" for p in plans[:2])
        extra = f" (+{len(plans) - 2} more)" if len(plans) > 2 else ""
        verb = "hold" if len(plans) > 1 else "holds"
        parts.append(f"your OPEN plan{'s' if len(plans) > 1 else ''} {names}{extra} {verb} {sym}")
    if watchlists:
        names = ", ".join(f"'{w['name']}'" for w in watchlists[:2])
        extra = f" (+{len(watchlists) - 2} more)" if len(watchlists) > 2 else ""
        verb = "track" if len(watchlists) > 1 else "tracks"
        parts.append(f"watchlist{'s' if len(watchlists) > 1 else ''} {names}{extra} {verb} {sym}")
    if not parts:
        return f"{head} overlaps your open positions"
    return f"{head} while " + " and ".join(parts)


def compute_overlaps(
    days: int = 30,
    paper: bool | None = None,
    events: list[dict] | None = None,
    plans: list[dict] | None = None,
    watchlists: list[dict] | None = None,
) -> dict:
    """Find OPEN plans and watchlist symbols that hold through an event.

    ``events``/``plans``/``watchlists`` may be injected for testing; when None
    they are loaded live (``build_calendar``, ``plan_store``, ``load_watchlists``).
    Returns ``{alerts: [{event, plans: [{id,title}], watchlists: [{name,symbol}],
    message}], generated_at, window_days}``. Never raises.
    """
    days = _clamp_days(days)
    if events is None:
        try:
            events = build_calendar(days=days, paper=paper)["events"]
        except Exception as exc:  # noqa: BLE001
            log.warning("events: overlap calendar build failed: %s", exc)
            events = []
    if plans is None:
        try:
            plans = _load_open_plans()
        except Exception as exc:  # noqa: BLE001
            log.warning("events: open plans unavailable: %s", exc)
            plans = []
    if watchlists is None:
        try:
            watchlists = _load_watchlists()
        except Exception as exc:  # noqa: BLE001
            log.warning("events: watchlists unavailable: %s", exc)
            watchlists = []

    alerts: list[dict] = []
    for event in events or []:
        sym = _norm(event.get("symbol"))
        if not sym:
            continue
        matching_plans = [
            {"id": p.get("id"), "title": p.get("title") or p.get("id") or ""}
            for p in plans or []
            if sym in (p.get("symbols") or [])
        ]
        matching_wls = [
            {"name": w.get("name") or "", "symbol": sym}
            for w in watchlists or []
            if sym in (w.get("symbols") or [])
        ]
        if matching_plans or matching_wls:
            alerts.append(
                {
                    "event": event,
                    "plans": matching_plans,
                    "watchlists": matching_wls,
                    "message": _overlap_message(event, matching_plans, matching_wls),
                }
            )

    return {
        "alerts": _json_safe(alerts),
        "generated_at": _now_iso(),
        "window_days": days,
    }


def _clamp_past_days(past_days: Any) -> int:
    try:
        d = int(past_days)
    except (TypeError, ValueError):
        d = 90
    return max(0, min(d, 365))


def event_payload(days: int = 30, paper: bool | None = None, past_days: int = 90, path=None) -> dict:
    """Combined single-call payload: {events, alerts, generated_at}. Never 500s.

    Now with historical persistence: merges forward events into the on-disk
    history store and returns past + forward events within
    [today-past_days, today+days].
    """
    days = _clamp_days(days)
    past_days = _clamp_past_days(past_days)
    cal = build_calendar(days=days, paper=paper)
    ov = compute_overlaps(days=days, paper=paper, events=cal["events"])
    note = cal.get("note", "") or ""
    # Merge history — never let a history failure break the response
    merged = cal["events"]
    try:
        from . import event_history

        if path is not None:
            merged = event_history.record_and_merge(cal["events"], path=path)
        else:
            merged = event_history.record_and_merge(cal["events"])
    except Exception as exc:  # noqa: BLE001
        log.warning("events: history unavailable: %s", exc)
        merged = cal["events"]
        if note:
            note = note + " | Event history unavailable"
        else:
            note = "Event history unavailable"

    # Filter merged list for the response window [today-past_days, today+days]
    try:
        today = _dt.datetime.now(_dt.timezone.utc).date()
    except Exception:  # noqa: BLE001
        today = _dt.date.today()
    low = today - _dt.timedelta(days=past_days)
    high = today + _dt.timedelta(days=days)
    filtered: list[dict] = []
    for ev in merged or []:
        if not isinstance(ev, dict):
            continue
        ds = ev.get("date")
        try:
            d = _dt.date.fromisoformat(str(ds))
        except (TypeError, ValueError):
            continue
        if low <= d <= high:
            filtered.append(ev)
    filtered.sort(key=lambda e: (e.get("date", ""), e.get("type", ""), e.get("symbol") or ""))
    return {
        "events": _json_safe(filtered),
        "alerts": ov["alerts"],
        "generated_at": cal["generated_at"],
        "window_days": cal["window_days"],
        "past_days": past_days,
        "note": note,
    }
