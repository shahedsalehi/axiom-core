"""Global search endpoint — GET /api/search?q=&limit=

Searches the app's content stores by keyword or symbol and returns clickable
results. Self-contained module; the orchestrator will include the router in
main.py. The store-backed sources are injectable callables and the file-backed
ones are injectable path globals, so tests never touch real data
(see tests/test_search.py).

Empty q returns empty results (not 422) — documented behaviour. Cap limit at 50.
Case-insensitive substring match; when q looks like a symbol (all uppercase
1-6 chars) exact symbol matches rank first, then title matches, then body.

Data sources (each read at request time, malformed/missing skipped gracefully):
  Plans       -> the plan store (SQLite)             (title, symbol, report/market_report, trade idea symbols)
  Experiments -> the experiment store (SQLite)       (symbol, strategy, hypothesis/params, status)
  Journal     -> the trade journal (SQLite)          (symbol, notes, rationale/setup)
  Memos       -> data_cache/agent/memos/*.json       (title/thesis + body)
  Runs        -> data_cache/runs/*.json              (strategy name, symbols, status)

Plans, experiments and journaled trades moved to SQLite, so they are read through
their stores. Their legacy JSON files still exist but are frozen at migration
time: searching them would miss everything created since and could return records
that have been deleted. Memos and runs are still files.

Test isolation: each store-backed source is a plain callable, so a test can
monkeypatch plan_records / experiment_records / journal_records to inject
records, and memos_root / runs_root to redirect the file sources.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Query, Request

router = APIRouter()

# Injectable path globals for tests (monkeypatch these to tmp_path in tests)
BACKEND_DIR = Path(__file__).resolve().parent.parent
DATA_CACHE = BACKEND_DIR / "data_cache"

MEMOS_ROOT = DATA_CACHE / "agent" / "memos"
RUNS_ROOT = DATA_CACHE / "runs"


def plan_records() -> list[dict]:
    """Plans from the store of record (SQLite), newest first."""
    from .agent.plan import plan_store

    return list(plan_store().list(limit=500))


def experiment_records() -> list[dict]:
    """Experiments from the store of record (SQLite), newest first.

    The cap is deliberately well above the current row count: matching is a
    substring scan over fields SQL cannot easily filter, so reading only the
    newest N would silently make older experiments unsearchable.
    """
    from .agent.experiments import experiment_store

    return list(experiment_store().list(limit=10000))


def journal_records() -> list[dict]:
    """Journaled trades from the store of record (SQLite), newest first."""
    from .agent.journal import trade_journal

    return list(trade_journal().list())

# href base routes (verified against web/src/routes layout)
HREFS = {
    "plan": "/plans",
    "experiment": "/experiments",
    "memo": "/memos",
    "journal": "/journal",
    "run": "/runs",
}

_SYMBOL_RE = re.compile(r"^[A-Z]{1,6}$")


def _is_symbol_query(q: str) -> bool:
    return bool(_SYMBOL_RE.fullmatch(q))


def _ts_to_date(ts) -> str:
    try:
        if ts is None:
            return ""
        f = float(ts)
        return datetime.fromtimestamp(f, tz=timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _norm_date(raw, fallback_ts=None) -> str:
    if isinstance(raw, str) and raw:
        s = raw.strip()
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            return s[:10]
        try:
            return s[:10]
        except Exception:
            pass
    if fallback_ts is not None:
        d = _ts_to_date(fallback_ts)
        if d:
            return d
    return ""


def _snippet(haystack: str, q: str) -> str:
    if not haystack:
        return ""
    if not q:
        s = " ".join(haystack.split())
        return s[:140]
    idx = haystack.lower().find(q.lower())
    if idx == -1:
        s = " ".join(haystack.split())
        return s[:140]
    start = max(0, idx - 60)
    end = min(len(haystack), idx + len(q) + 80)
    snippet = haystack[start:end]
    snippet = " ".join(snippet.split())
    if len(snippet) > 140:
        snippet = snippet[:140]
    if start > 0:
        snippet = "\u2026" + snippet[1:] if len(snippet) > 1 else snippet
    if end < len(haystack):
        snippet = snippet[:-1] + "\u2026" if snippet else snippet
    if len(snippet) > 140:
        snippet = snippet[:140]
    return snippet


def _search_plans(q: str, q_lower: str, is_symbol: bool) -> list[dict]:
    out = []
    try:
        for d in plan_records():
            if not isinstance(d, dict):
                continue
            pid = str(d.get("id") or "")
            title = str(d.get("title") or "")
            symbol = str(d.get("symbol") or "")
            date = _norm_date(d.get("date"), d.get("ts"))
            if not date:
                date = _ts_to_date(d.get("ts")) or ""
            report = str(d.get("report") or "")
            market_report = str(d.get("market_report") or "")
            trade_plan = d.get("trade_plan") or []
            idea_symbols = []
            idea_texts = []
            if isinstance(trade_plan, list):
                for idea in trade_plan:
                    if not isinstance(idea, dict):
                        continue
                    idea_symbols.append(str(idea.get("symbol") or ""))
                    idea_texts.append(str(idea.get("rationale") or ""))
                    idea_texts.append(str(idea.get("confidence") or ""))
            hay_title = title
            hay_symbol = symbol + " " + " ".join(idea_symbols)
            hay_body = " ".join([report, market_report] + idea_symbols + idea_texts)
            hay_all = " ".join([hay_title, hay_symbol, hay_body])
            if q_lower not in hay_all.lower():
                continue
            sym_upper = symbol.upper()
            idea_sym_uppers = [s.upper() for s in idea_symbols]
            q_upper = q.upper()
            if is_symbol and (sym_upper == q_upper or q_upper in idea_sym_uppers):
                rank = 0
            elif hay_title.lower() == q_lower:
                rank = 0
            elif q_lower in hay_title.lower():
                rank = 1
            elif q_lower in hay_symbol.lower():
                rank = 1
            else:
                rank = 2
            if q_lower in hay_title.lower():
                hay_for_snippet = hay_title
            elif q_lower in hay_symbol.lower():
                hay_for_snippet = hay_symbol + " " + hay_title
            else:
                hay_for_snippet = hay_title + " " + hay_body
            snippet = _snippet(hay_for_snippet, q)
            href = f"{HREFS['plan']}/{pid}" if pid else HREFS["plan"]
            out.append({
                "kind": "plan",
                "id": pid,
                "title": title or f"Plan {pid}",
                "symbol": symbol,
                "date": date or _ts_to_date(d.get("ts")) or "",
                "snippet": snippet,
                "href": href,
                "_rank": rank,
            })
    except Exception:
        return out
    return out


def _search_experiments(q: str, q_lower: str, is_symbol: bool) -> list[dict]:
    out = []
    try:
        for d in experiment_records():
            if not isinstance(d, dict):
                continue
            eid = str(d.get("id") or "")
            symbol = str(d.get("symbol") or "")
            strategy = str(d.get("strategy") or "")
            title = f"{symbol} {strategy}".strip() or str(d.get("tool") or "") or eid
            args = d.get("args") or {}
            metrics = d.get("metrics") or {}
            tool = str(d.get("tool") or "")
            source = str(d.get("source") or "")
            status = str(d.get("status") or "")
            hay_symbol = symbol
            hay_title = title + " " + strategy + " " + tool
            try:
                body_parts = [
                    json.dumps(args, ensure_ascii=False, default=str),
                    json.dumps(metrics, ensure_ascii=False, default=str),
                    tool, source, status,
                ]
            except Exception:
                body_parts = [str(args), str(metrics), tool, source]
            hay_body = " ".join(body_parts)
            hay_all = " ".join([hay_title, hay_symbol, hay_body])
            if q_lower not in hay_all.lower():
                continue
            if is_symbol and symbol.upper() == q.upper():
                rank = 0
            elif hay_title.lower() == q_lower:
                rank = 0
            elif q_lower in hay_title.lower():
                rank = 1
            elif q_lower in hay_symbol.lower():
                rank = 1
            else:
                rank = 2
            if q_lower in hay_title.lower():
                hay_for_snippet = hay_title
            elif q_lower in hay_symbol.lower():
                hay_for_snippet = hay_symbol + " " + hay_title
            else:
                hay_for_snippet = hay_title + " " + hay_body
            snippet = _snippet(hay_for_snippet, q)
            date = _ts_to_date(d.get("ts"))
            href = f"{HREFS['experiment']}?focus={eid}" if eid else HREFS["experiment"]
            out.append({
                "kind": "experiment",
                "id": eid,
                "title": title,
                "symbol": symbol,
                "date": date,
                "snippet": snippet,
                "href": href,
                "_rank": rank,
            })
    except Exception:
        return out
    return out


def _search_memos(q: str, q_lower: str, is_symbol: bool) -> list[dict]:
    out = []
    try:
        root = Path(MEMOS_ROOT)
        if not root.exists():
            return out
        for path in root.glob("*.json"):
            if ".corrupt-" in path.stem:
                continue
            if not path.is_file():
                continue
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            mid = str(d.get("id") or path.stem)
            symbol = str(d.get("symbol") or "")
            thesis = str(d.get("thesis") or "")
            catalysts = str(d.get("catalysts") or "")
            risks = str(d.get("risks") or "")
            sizing = str(d.get("sizing") or "")
            notes = str(d.get("notes") or "")
            ev_raw = d.get("evidence_trail") or []
            ev_parts = []
            if isinstance(ev_raw, list):
                for e in ev_raw:
                    if isinstance(e, dict):
                        ev_parts.append(str(e.get("claim") or e.get("source") or ""))
                        ev_parts.append(str(e.get("text") or ""))
                    else:
                        ev_parts.append(str(e))
            elif isinstance(ev_raw, dict):
                ev_parts.append(str(ev_raw.get("claim") or ""))
            hay_title = thesis or f"Memo {mid}"
            hay_symbol = symbol
            hay_body = " ".join([thesis, catalysts, risks, sizing, notes] + ev_parts)
            hay_all = " ".join([hay_title, hay_symbol, hay_body])
            if q_lower not in hay_all.lower():
                continue
            if is_symbol and symbol.upper() == q.upper():
                rank = 0
            elif hay_title.lower() == q_lower:
                rank = 0
            elif q_lower in hay_title.lower():
                rank = 1
            elif q_lower in hay_symbol.lower():
                rank = 1
            else:
                rank = 2
            if q_lower in hay_title.lower():
                hay_for_snippet = hay_title
            elif q_lower in hay_symbol.lower():
                hay_for_snippet = hay_symbol + " " + hay_title
            else:
                hay_for_snippet = hay_title + " " + hay_body
            snippet = _snippet(hay_for_snippet, q)
            date = _norm_date(d.get("updated_at")) or _norm_date(d.get("created_at"))
            href = f"{HREFS['memo']}?focus={mid}" if mid else HREFS["memo"]
            out.append({
                "kind": "memo",
                "id": mid,
                "title": thesis[:80] if thesis else f"Memo {mid}",
                "symbol": symbol,
                "date": date,
                "snippet": snippet,
                "href": href,
                "_rank": rank,
            })
    except Exception:
        return out
    return out


def _search_journal(q: str, q_lower: str, is_symbol: bool) -> list[dict]:
    out = []
    try:
        for d in journal_records():
            if not isinstance(d, dict):
                continue
            jid = str(d.get("id") or "")
            symbol = str(d.get("symbol") or "")
            notes = str(d.get("notes") or "")
            rationale = str(d.get("rationale") or d.get("setup") or "")
            setup = str(d.get("setup") or "")
            instrument = str(d.get("instrument") or "")
            title = f"{symbol} {instrument} {setup}".strip() or f"Trade {jid}"
            hay_symbol = symbol
            hay_title = title
            hay_body = " ".join([notes, rationale, setup, instrument, str(d.get("side") or "")])
            hay_all = " ".join([hay_title, hay_symbol, hay_body])
            if q_lower not in hay_all.lower():
                continue
            if is_symbol and symbol.upper() == q.upper():
                rank = 0
            elif hay_title.lower() == q_lower:
                rank = 0
            elif q_lower in hay_title.lower():
                rank = 1
            elif q_lower in hay_symbol.lower():
                rank = 1
            else:
                rank = 2
            if q_lower in hay_title.lower():
                hay_for_snippet = hay_title
            elif q_lower in hay_symbol.lower():
                hay_for_snippet = hay_symbol + " " + hay_title
            else:
                hay_for_snippet = hay_title + " " + hay_body
            snippet = _snippet(hay_for_snippet, q)
            date = _norm_date(d.get("date"), d.get("ts"))
            if not date:
                date = _ts_to_date(d.get("ts"))
            href = f"{HREFS['journal']}?focus={jid}" if jid else HREFS["journal"]
            out.append({
                "kind": "journal",
                "id": jid,
                "title": title,
                "symbol": symbol,
                "date": date,
                "snippet": snippet,
                "href": href,
                "_rank": rank,
            })
    except Exception:
        return out
    return out


def _search_runs(q: str, q_lower: str, is_symbol: bool) -> list[dict]:
    out = []
    try:
        root = Path(RUNS_ROOT)
        if not root.exists():
            return out
        for path in root.glob("*.json"):
            if not path.is_file():
                continue
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(d, dict):
                continue
            rid = str(d.get("id") or path.stem)
            symbol = str(d.get("symbol") or "")
            strategy = str(d.get("strategy") or "")
            name = str(d.get("name") or "")
            status = str(d.get("status") or "")
            title = name or f"{symbol} {strategy}".strip() or f"Run {rid}"
            hay_symbol = symbol
            hay_title = " ".join([name, strategy, symbol])
            body_parts = [name, strategy, symbol, status]
            try:
                body_parts.append(json.dumps(d.get("metrics") or {}, ensure_ascii=False, default=str))
                body_parts.append(json.dumps(d.get("strategy_params") or {}, ensure_ascii=False, default=str))
            except Exception:
                body_parts.append(str(d.get("metrics")))
            hay_body = " ".join(body_parts)
            hay_all = " ".join([hay_title, hay_symbol, hay_body])
            if q_lower not in hay_all.lower():
                continue
            if is_symbol and symbol.upper() == q.upper():
                rank = 0
            elif hay_title.lower() == q_lower:
                rank = 0
            elif q_lower in hay_title.lower():
                rank = 1
            elif q_lower in hay_symbol.lower():
                rank = 1
            else:
                rank = 2
            if q_lower in hay_title.lower():
                hay_for_snippet = hay_title
            elif q_lower in hay_symbol.lower():
                hay_for_snippet = hay_symbol + " " + hay_title
            else:
                hay_for_snippet = hay_title + " " + hay_body
            snippet = _snippet(hay_for_snippet, q)
            date = _norm_date(d.get("start")) or _norm_date(d.get("end")) or _ts_to_date(d.get("saved_at"))
            href = f"{HREFS['run']}?focus={rid}" if rid else HREFS["run"]
            out.append({
                "kind": "run",
                "id": rid,
                "title": title,
                "symbol": symbol,
                "date": date,
                "snippet": snippet,
                "href": href,
                "_rank": rank,
            })
    except Exception:
        return out
    return out


def _filter_visible(items: list[dict], request: Request | None) -> list[dict]:
    if request is None:
        return items
    from .core.accounts import auth_enabled, current_owner, owner_visible
    from .main import _admin_gate

    if not auth_enabled() or _admin_gate(request) is None:
        return items
    owner = current_owner(request) or ""
    return [
        d for d in items
        if isinstance(d, dict)
        and ("owner_user" not in d or owner_visible(d.get("owner_user"), owner))
    ]


@router.get("/api/search")
def api_search(
    q: str = Query(
        default="",
        description="Keyword or symbol to search (case-insensitive; all-uppercase 1-6 chars = symbol)",
    ),
    limit: int = Query(default=20, ge=1, le=50, description="Max results (capped at 50)"),
    request: Request = None,  # type: ignore[assignment]
):
    """Global search across plans, experiments, memos, journal and runs.

    - Reads each store at request time (no writes).
    - Case-insensitive substring match on the relevant fields per kind.
    - When q looks like a symbol (1-6 uppercase letters) exact symbol matches rank first,
      then title matches, then body matches.
    - Malformed or missing sources are skipped gracefully (never 500).
    - Empty q returns empty results (count 0). Limit is capped at 50.
    """
    raw_q = (q or "").strip()
    if not raw_q:
        return {"q": raw_q, "count": 0, "results": []}
    limit = max(1, min(int(limit), 50))
    q_lower = raw_q.lower()
    is_symbol = _is_symbol_query(raw_q)
    # Scope store-backed searches to the active owner when a non-admin member searches.
    orig_plans, orig_exps, orig_journal = plan_records, experiment_records, journal_records
    results: list[dict] = []
    if request is not None:
        globals()["plan_records"] = lambda: _filter_visible(orig_plans(), request)
        globals()["experiment_records"] = lambda: _filter_visible(orig_exps(), request)
        globals()["journal_records"] = lambda: _filter_visible(orig_journal(), request)
    try:
        for fn in (_search_plans, _search_experiments, _search_memos, _search_journal, _search_runs):
            try:
                results.extend(fn(raw_q, q_lower, is_symbol))
            except Exception:
                continue
    finally:
        if request is not None:
            globals()["plan_records"] = orig_plans
            globals()["experiment_records"] = orig_exps
            globals()["journal_records"] = orig_journal
    results.sort(key=lambda r: r.get("_rank", 2))
    out = []
    for r in results[:limit]:
        r2 = {k: v for k, v in r.items() if k != "_rank"}
        if len(r2.get("snippet") or "") > 140:
            r2["snippet"] = r2["snippet"][:140]
        r2["date"] = str(r2.get("date") or "")
        r2["symbol"] = str(r2.get("symbol") or "")
        r2["title"] = str(r2.get("title") or "")
        r2["href"] = str(r2.get("href") or "")
        out.append(r2)
    return {"q": raw_q, "count": len(out), "results": out}
