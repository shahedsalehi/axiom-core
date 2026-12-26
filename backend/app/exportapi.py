"""Unified export endpoints (feature: exportapi).

Self-contained router module with GET /api/export/{kind}?format=csv|json
for: plans, runs, journal, watchlists, events.

`main.py` includes this router (as `export_router`); the endpoints are read-only and
never write to disk. The module-level roots exist so tests can point every store at
``tmp_path``: PLANS_ROOT, RUNS_ROOT, JOURNAL_PATH, WATCHLISTS_PATH,
EVENTS_HISTORY_PATH. When None, the module falls back to the real store defaults
(plan_store(), RunStore(), trade_journal(), load_watchlists(), load_history()).
"""

from __future__ import annotations

import csv
import io
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

# Injectable overrides for tests (None = use real store)
PLANS_ROOT: Path | None = None
RUNS_ROOT: Path | None = None
JOURNAL_PATH: Path | None = None
WATCHLISTS_PATH: Path | None = None
EVENTS_HISTORY_PATH: Path | None = None

router = APIRouter(prefix="/api/export", tags=["export"])

VALID_KINDS = {"plans", "runs", "journal", "watchlists", "events"}
VALID_FORMATS = {"csv", "json"}

# Canonical column order per kind (header row for CSV, keys for JSON)
PLANS_COLUMNS = [
    "id",
    "date",
    "title",
    "symbol",
    "kind",
    "n_ideas",
    "latest_evaluation",
    "trade_plan_summary",
    "report_preview",
    "session_id",
    "run_started_at",
    "run_finished_at",
]

RUNS_COLUMNS = [
    "id",
    "symbol",
    "strategy",
    "strategy_params",
    "name",
    "start",
    "end",
    "saved_at",
    "metrics",
    "has_equity",
]

JOURNAL_COLUMNS = [
    "id",
    "ts",
    "date",
    "symbol",
    "instrument",
    "side",
    "entry",
    "exit",
    "qty",
    "strike",
    "expiry",
    "risk",
    "pnl",
    "r_multiple",
    "setup",
    "notes",
]

WATCHLISTS_COLUMNS = ["name", "symbols", "color", "created_at"]

EVENTS_COLUMNS = ["date", "type", "symbol", "name", "note", "source"]

COLUMNS_MAP: dict[str, list[str]] = {
    "plans": PLANS_COLUMNS,
    "runs": RUNS_COLUMNS,
    "journal": JOURNAL_COLUMNS,
    "watchlists": WATCHLISTS_COLUMNS,
    "events": EVENTS_COLUMNS,
}


def _stringify(v: Any) -> str:
    """JSON-encode dicts/lists, else str()."""
    if isinstance(v, (dict, list)):
        try:
            return json.dumps(v, ensure_ascii=False)
        except Exception:
            return str(v)
    if v is None:
        return ""
    return str(v)


#: Leading characters a spreadsheet treats as the start of a FORMULA. A note, a plan
#: title or a report preview beginning with one of these is executed as a formula when
#: the CSV is opened in Excel/Sheets — "CSV injection". These fields are LLM- and
#: user-authored, so the value cannot be trusted to be inert text.
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def _looks_numeric(text: str) -> bool:
    try:
        value = float(text)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value)


def _csv_safe(value: Any) -> str:
    """Text that a spreadsheet will not evaluate as a formula.

    A leading apostrophe is the standard mitigation (Excel/Sheets show the text
    without it). Numeric values are passed through untouched: exported P&L is full of
    ``-12.5``, and quoting those would break every consumer of the file.
    """
    text = _stringify(value)
    if not text or text[0] not in _FORMULA_STARTS:
        return text
    if text[0] in "+-" and _looks_numeric(text):
        return text
    return "'" + text


# ---------------------------------------------------------------------------
# Row builders (each returns (rows, columns))
# ---------------------------------------------------------------------------


def _plans_rows() -> tuple[list[dict], list[str]]:
    try:
        if PLANS_ROOT is not None:
            from app.agent.plan import PlanStore

            store = PlanStore(root=Path(PLANS_ROOT))
        else:
            from app.agent.plan import plan_store

            store = plan_store()
        items = store.list(limit=10000)
    except Exception:
        return [], PLANS_COLUMNS

    rows: list[dict] = []
    for item in items:
        # Build trade_plan_summary from full plan if available
        tp_summary = ""
        try:
            full = store.get(item.get("id", ""))  # type: ignore[attr-defined]
            tp = (full or {}).get("trade_plan") if full else None
            if tp and isinstance(tp, list):
                parts = []
                for t in tp:
                    if not isinstance(t, dict):
                        continue
                    sym = str(t.get("symbol") or "")
                    side = str(t.get("side") or "")
                    entry = t.get("entry", "")
                    target = t.get("target", "")
                    # e.g. "GLD long 398.5->412.0"
                    if sym or side:
                        parts.append(f"{sym} {side} {entry}->{target}".strip())
                tp_summary = "; ".join(parts)
        except Exception:
            tp_summary = ""

        latest = item.get("latest_evaluation")
        latest_s = json.dumps(latest, ensure_ascii=False) if isinstance(latest, dict) and latest else (json.dumps(latest, ensure_ascii=False) if latest else "")

        rows.append(
            {
                "id": item.get("id", ""),
                "date": item.get("date", ""),
                "title": item.get("title", ""),
                "symbol": item.get("symbol", ""),
                "kind": item.get("kind", ""),
                "n_ideas": item.get("n_ideas", ""),
                "latest_evaluation": latest_s,
                "trade_plan_summary": tp_summary,
                "report_preview": item.get("report_preview", ""),
                "session_id": item.get("session_id", ""),
                "run_started_at": item.get("run_started_at", ""),
                "run_finished_at": item.get("run_finished_at", ""),
            }
        )
    return rows, PLANS_COLUMNS


def _runs_rows() -> tuple[list[dict], list[str]]:
    try:
        from app.engine.runstore import RunStore

        if RUNS_ROOT is not None:
            store = RunStore(root=Path(RUNS_ROOT))
        else:
            store = RunStore()
        items = store.list()
    except Exception:
        return [], RUNS_COLUMNS

    rows: list[dict] = []
    for d in items:
        rows.append(
            {
                "id": d.get("id", ""),
                "symbol": d.get("symbol", ""),
                "strategy": d.get("strategy", ""),
                "strategy_params": json.dumps(d.get("strategy_params", {}), ensure_ascii=False) if isinstance(d.get("strategy_params"), (dict, list)) else str(d.get("strategy_params", "")),
                "name": d.get("name", ""),
                "start": d.get("start", ""),
                "end": d.get("end", ""),
                "saved_at": d.get("saved_at", ""),
                "metrics": json.dumps(d.get("metrics", {}), ensure_ascii=False) if isinstance(d.get("metrics"), (dict, list)) else str(d.get("metrics", "")),
                "has_equity": d.get("has_equity", ""),
            }
        )
    return rows, RUNS_COLUMNS


def _journal_rows() -> tuple[list[dict], list[str]]:
    try:
        if JOURNAL_PATH is not None:
            from app.agent.journal import TradeJournal

            j = TradeJournal(path=Path(JOURNAL_PATH))
        else:
            from app.agent.journal import trade_journal

            j = trade_journal()
        items = j.list()
        if not isinstance(items, list):
            items = []
    except Exception:
        return [], JOURNAL_COLUMNS

    rows: list[dict] = []
    for t in items:
        if not isinstance(t, dict):
            continue
        rows.append(
            {
                "id": t.get("id", ""),
                "ts": t.get("ts", ""),
                "date": t.get("date", ""),
                "symbol": t.get("symbol", ""),
                "instrument": t.get("instrument", ""),
                "side": t.get("side", ""),
                "entry": t.get("entry", ""),
                "exit": t.get("exit", ""),
                "qty": t.get("qty", ""),
                "strike": t.get("strike", ""),
                "expiry": t.get("expiry", ""),
                "risk": t.get("risk", ""),
                "pnl": t.get("pnl", ""),
                "r_multiple": t.get("r_multiple", ""),
                "setup": t.get("setup", ""),
                "notes": t.get("notes", ""),
            }
        )
    return rows, JOURNAL_COLUMNS


def _watchlists_rows() -> tuple[list[dict], list[str]]:
    try:
        from app.watchlists import load_watchlists

        path = Path(WATCHLISTS_PATH) if WATCHLISTS_PATH is not None else None
        items = load_watchlists(path) if path is not None else load_watchlists()
        if not isinstance(items, list):
            items = []
    except Exception:
        return [], WATCHLISTS_COLUMNS

    rows: list[dict] = []
    for w in items:
        if not isinstance(w, dict):
            continue
        syms = w.get("symbols", [])
        if isinstance(syms, list):
            syms_s = ",".join(str(s) for s in syms)
        else:
            syms_s = str(syms) if syms is not None else ""
        rows.append(
            {
                "name": w.get("name", ""),
                "symbols": syms_s,
                "color": w.get("color", ""),
                "created_at": w.get("created_at", ""),
            }
        )
    return rows, WATCHLISTS_COLUMNS


def _events_rows() -> tuple[list[dict], list[str]]:
    try:
        from app.event_history import load_history

        path = Path(EVENTS_HISTORY_PATH) if EVENTS_HISTORY_PATH is not None else None
        evs = load_history(path) if path is not None else load_history()
        if not isinstance(evs, list):
            evs = []
    except Exception:
        return [], EVENTS_COLUMNS

    rows: list[dict] = []
    for e in evs:
        if not isinstance(e, dict):
            continue
        rows.append(
            {
                "date": e.get("date", ""),
                "type": e.get("type", ""),
                "symbol": e.get("symbol", ""),
                "name": e.get("name", ""),
                "note": e.get("note", ""),
                "source": e.get("source", ""),
            }
        )
    return rows, EVENTS_COLUMNS


_DISPATCH = {
    "plans": _plans_rows,
    "runs": _runs_rows,
    "journal": _journal_rows,
    "watchlists": _watchlists_rows,
    "events": _events_rows,
}


def _scope_export_items(items: list[dict], request: Request | None) -> list[dict]:
    if request is None:
        return items
    from app.core.accounts import auth_enabled, current_owner, owner_visible
    from app.main import _admin_gate

    if not auth_enabled() or _admin_gate(request) is None:
        return items
    owner = current_owner(request) or ""
    return [
        d for d in items
        if isinstance(d, dict)
        and ("owner_user" not in d or owner_visible(d.get("owner_user"), owner))
    ]


@router.get("/{kind}")
def export_kind(
    kind: str,
    format: str = Query("csv", description="csv|json"),
    request: Request = None,  # type: ignore[assignment]
):
    """Export a data store as CSV or JSON.

    kind: plans | runs | journal | watchlists | events
    format: csv (default, StreamingResponse text/csv) or json (list of row dicts)
    """
    k = (kind or "").strip().lower()
    if k not in VALID_KINDS:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown export kind '{kind}'. Valid kinds: {', '.join(sorted(VALID_KINDS))}",
        )
    fmt = (format or "csv").strip().lower()
    if fmt not in VALID_FORMATS:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown format '{format}'. Valid formats: csv, json",
        )
    if request is not None and k in ("events", "runs"):
        from app.main import require_admin

        require_admin(request, f"Administrator access is required to export {k}.")

    builder = _DISPATCH.get(k)
    if builder is None:
        raise HTTPException(status_code=404, detail=f"Unknown export kind '{kind}'")
    rows, columns = builder()
    if k in ("plans", "journal") and request is not None:
        # Filter the underlying owner-scoped stores when a non-admin member exports.
        if k == "plans":
            from app.agent.plan import PlanStore, plan_store

            store = PlanStore(root=Path(PLANS_ROOT)) if PLANS_ROOT is not None else plan_store()
            allowed_ids = {
                str(item.get("id") or "")
                for item in _scope_export_items(store.list(limit=10000), request)
            }
            rows = [r for r in rows if str(r.get("id") or "") in allowed_ids]
        elif k == "journal":
            from app.agent.journal import TradeJournal, trade_journal

            jstore = TradeJournal(path=Path(JOURNAL_PATH)) if JOURNAL_PATH is not None else trade_journal()
            allowed_ids = {
                str(item.get("id") or "")
                for item in _scope_export_items(jstore.list(), request)
            }
            rows = [r for r in rows if str(r.get("id") or "") in allowed_ids]

    if fmt == "json":
        # Ensure JSON-safe: convert None etc. to native types already done
        return JSONResponse(content=rows)

    # CSV
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=columns, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    writer.writeheader()
    for r in rows:
        clean = {}
        for c in columns:
            clean[c] = _csv_safe(r.get(c, ""))
        writer.writerow(clean)
    csv_bytes = output.getvalue().encode("utf-8")
    date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    filename = f"axiom-{k}-{date_str}.csv"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return StreamingResponse(io.BytesIO(csv_bytes), media_type="text/csv", headers=headers)
