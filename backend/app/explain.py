"""Feature #11: "Why?" explainability panel.

Surfaces the reasoning chain + cited sources behind every AI recommendation
(plans + research sessions) inline, reusing the EvidenceTrail / claim-provenance
model from ``agent/store.py`` (stable research IDs, step_sources, annotate_ideas)
and ``agent/plan.py`` (plan research ids + idea scope). Every entry point is
pure logic returning a JSON-safe structure and never raises — missing ideas come
back as a graceful ``found: false`` structure, never a 500.
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent.plan import plan_idea_scope, plan_research_ids, plan_store
from .agent.store import annotate_ideas, session_store, step_sources, steps_with_ids
from .core import db

_SECRET_KEYS = (
    "api_key",
    "key",
    "secret",
    "token",
    "password",
    "authorization",
    "apikey",
    "credential",
)

# ---------------------------------------------------------------------------
# Collection cache (D18): detail clicks shouldn't re-read every session/plan
# document. A cheap per-store fingerprint decides whether the cached records
# are still valid: sessions are SQLite rows now (count + newest updated_at +
# newest seq + database identity), while PlanStore is still one JSON file per
# plan (root path + newest mtime + file count).
# ---------------------------------------------------------------------------

_ideas_cache: list[dict] | None = None
_ideas_fp: tuple[Any, ...] | None = None

# One aggregate over the session table's indexed scalar columns — it never
# touches the ``doc``/``report`` blobs, so it stays cheap however large the
# documents grow. ``seq`` is the store's deterministic tiebreak, so a write
# landing in the same clock tick as the previous one still changes the result.
_SESSION_FINGERPRINT_SQL = (
    "SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), 0) AS m, "
    "COALESCE(MAX(seq), 0) AS s FROM agent_sessions"
)


# ---------------------------------------------------------------------------
# JSON safety (mandatory): convert NaN/Inf/None, numpy/pandas scalars and
# datetimes to native types before returning (mirrors the _f/_clean helpers).
# ---------------------------------------------------------------------------


def _clean(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_clean(v) for v in value]
    try:
        return _clean(value.item())
    except Exception:  # noqa: BLE001 — best-effort coercion
        pass
    try:
        return value.isoformat()
    except Exception:  # noqa: BLE001
        return str(value)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clean_url(url: Any) -> str | None:
    """Normalize a source URL for the cited-sources list: http(s) schemes only,
    control characters stripped. Anything else (javascript:, ftp:, file:, raw
    text) is rejected so no unvalidated URL reaches the UI (D11)."""
    u = str(url or "").strip()
    if not u:
        return None
    u = "".join(ch for ch in u if ch >= " " and ch != "\x7f")
    if not (u.lower().startswith("http://") or u.lower().startswith("https://")):
        return None
    return u


def _redact(obj: Any) -> Any:
    """Deep-redact api_key-like values before they reach the UI (#4)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in _SECRET_KEYS and isinstance(v, str):
                out[k] = ""
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


# ---------------------------------------------------------------------------
# Step / idea views
# ---------------------------------------------------------------------------


def _step_view(st: dict) -> dict:
    """One tool step in audit-trail form: stable id + truncated args/result
    summaries + source URLs + timing. JSON-safe (native types only)."""
    from .agent.store import step_sources

    args = _redact(st.get("args") or {})
    try:
        args_text = json.dumps(args, default=str, sort_keys=True)
    except (TypeError, ValueError):
        args_text = str(args)
    if len(args_text) > 300:
        args_text = args_text[:297] + "..."
    summary = str(st.get("summary") or "")
    if len(summary) > 800:
        summary = summary[:797] + "..."
    try:
        dur = round(float(st["duration_s"]), 2) if st.get("duration_s") is not None else None
    except (TypeError, ValueError):
        dur = None
    t = st.get("time", st.get("ts"))
    try:
        t = float(t) if t is not None else None
    except (TypeError, ValueError):
        t = None
    return {
        "step_id": str(st.get("step_id") or ""),
        "index": st.get("index"),
        "time": t,
        "tool": str(st.get("tool") or ""),
        "ok": bool(st.get("ok", True)),
        "duration_s": dur,
        "args_summary": args_text,
        "result_summary": summary,
        "sources": step_sources(st),
    }


def _idea_view(idea: dict) -> dict:
    """Compact, JSON-safe view of one recommendation idea (list row)."""
    return {
        "idea_id": str(idea.get("idea_id") or ""),
        "symbol": str(idea.get("symbol") or ""),
        "side": str(idea.get("side") or ""),
        "confidence": str(idea.get("confidence") or ""),
        "rationale": str(
            idea.get("rationale") or idea.get("thesis") or idea.get("notes") or idea.get("summary") or ""
        ),
        "entry": _num(idea.get("entry")),
        "stop": _num(idea.get("stop")),
        "target": _num(idea.get("target")),
        "instrument": str(idea.get("instrument") or ""),
    }


def _evidence_meta(idea: dict) -> dict:
    """Evidence flag + counts for one idea from its stored evidence links."""
    ev = idea.get("evidence")
    if not isinstance(ev, list):
        ev = []
    links = [_clean(link) for link in ev if isinstance(link, dict)]
    n_sources = sum(1 for link in links if link.get("source_url"))
    n_steps = sum(1 for link in links if link.get("step_id"))
    return {
        "has_evidence": bool(links),
        "n_sources": n_sources,
        "n_steps": n_steps,
        "evidence": links,
    }


# ---------------------------------------------------------------------------
# Collection: every recommendation across plans + research sessions.
# ---------------------------------------------------------------------------


def _session_steps(sid: str) -> list[dict]:
    try:
        sess = session_store().get(sid)
    except Exception:  # noqa: BLE001 — a corrupt store must never block explain
        return []
    if sess is None:
        return []
    return steps_with_ids(sess)


def _db_fingerprint(store) -> tuple[Any, ...]:
    """Change detector for a SQLite-backed store (``SessionStore``).

    ``db_path is None`` means the application database, resolved the same way
    the store resolves it. The tuple is ``(database identity, session count,
    newest updated_at, newest seq)``.
    """
    path = getattr(store, "db_path", None)
    target = db.default_db_path() if path is None else path
    with db.connect(target) as conn:
        row = conn.execute(_SESSION_FINGERPRINT_SQL).fetchone()
    if row is None:
        raise RuntimeError("session fingerprint query returned no row")
    return (f"sqlite:{target}", int(row["n"]), float(row["m"]), int(row["s"]))


def _file_fingerprint(store) -> tuple[Any, ...]:
    """(root path, newest file mtime, file count).

    The fallback for any store still keeping one JSON file per record (e.g.
    ``TradeJournal``); JSON stores no longer include the plan/session stores.
    """
    root = str(Path(getattr(store, "root", "")))
    paths = sorted(Path(root).glob("*.json"))
    latest = 0.0
    for p in paths:
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        if m > latest:
            latest = m
    return (root, latest, len(paths))


def _store_fingerprint(store) -> tuple[Any, ...]:
    """A cheap change detector for the collection cache (D18).

    Preference order:

    1. **The store's own ``fingerprint()``**, when it offers one. This is the
       correct answer for a SQLite store: it aggregates its *own* table, so a
       plan-only write busts the cache exactly like a session write does. The
       generic probe below can only read the session table, so a store without
       this method would go stale on its own writes.
    2. The generic database probe, for a SQLite store with no ``fingerprint()``.
    3. The glob/mtime scan, for a store still on JSON files.

    Never raises: explain must always answer, and an unreadable store degrades to
    a value that is never equal to a previous one (forcing a re-scan) rather than
    serving a stale cache.
    """
    own = getattr(store, "fingerprint", None)
    if callable(own):
        try:
            values = tuple(own())
        except Exception:  # noqa: BLE001 — a store quirk must never block explain
            return ("store:unavailable", time.time())
        return (f"store:{getattr(store, 'db_path', '')}", *values)
    if hasattr(store, "db_path"):
        try:
            return _db_fingerprint(store)
        except Exception:  # noqa: BLE001 — a store quirk must never block explain
            # Deliberately never equal to a previous fingerprint: a database we
            # cannot read must force a re-scan, not serve a stale cache.
            return ("sqlite:unavailable", time.time())
    try:
        return _file_fingerprint(store)
    except Exception:  # noqa: BLE001 — never let a store quirk block explain
        return ("", 0.0, 0)


def _collect_ideas() -> list[dict]:
    """All recommendation records, memoized against the store fingerprints so
    repeat detail clicks don't re-read every plan/session from disk (D18)."""
    global _ideas_cache, _ideas_fp
    try:
        fp = (_store_fingerprint(plan_store()), _store_fingerprint(session_store()))
    except Exception:  # noqa: BLE001
        fp = None
    if _ideas_cache is not None and _ideas_fp == fp:
        return _ideas_cache
    records = list(_scan_ideas())
    _ideas_cache = records
    _ideas_fp = fp
    return records


def _scan_ideas():
    """Yield every recommendation idea as a record with its provenance context.

    Records: {source_type (plan|session), source_id, source_title, date,
    created_at, scope, steps, idea}. Plans (the published deliverables) are
    listed first; sessions follow so ideas with a plan link win the dedupe.
    Every store read is guarded — a corrupt/racy document must never raise.
    """
    seen: set[str] = set()
    try:
        plan_list = plan_store().list(limit=50)
    except Exception:  # noqa: BLE001
        plan_list = []
    for p in plan_list:
        try:
            detail = plan_store().get(p["id"])
        except Exception:  # noqa: BLE001
            detail = None
        if detail is None:
            continue
        scope = plan_idea_scope(detail)
        steps: list[dict] = []
        for rid in plan_research_ids(detail):
            steps.extend(_session_steps(rid))
        for idea in annotate_ideas(detail.get("trade_plan") or [], scope, steps):
            if not isinstance(idea, dict):
                continue
            iid = str(idea.get("idea_id") or "")
            if iid in seen:
                continue
            seen.add(iid)
            yield {
                "source_type": "plan",
                "source_id": str(detail.get("id") or ""),
                "source_title": str(detail.get("title") or ""),
                "date": detail.get("date"),
                "created_at": detail.get("ts") or detail.get("run_finished_at"),
                "scope": scope,
                "steps": steps,
                "idea": idea,
            }
    try:
        sess_list = session_store().list()
    except Exception:  # noqa: BLE001
        sess_list = []
    for s in sess_list:
        sid = str(s.get("id") or "")
        try:
            detail = session_store().get(sid)
        except Exception:  # noqa: BLE001
            detail = None
        if detail is None:
            continue
        steps = steps_with_ids(detail) if isinstance(detail.get("steps"), list) else []
        for idea in annotate_ideas(detail.get("trade_plan") or [], sid, steps):
            if not isinstance(idea, dict):
                continue
            iid = str(idea.get("idea_id") or "")
            if iid in seen:
                continue
            seen.add(iid)
            created = detail.get("created_at") or time.time()
            try:
                date = datetime.fromtimestamp(float(created), tz=timezone.utc).strftime("%Y-%m-%d")
            except (TypeError, ValueError):
                date = ""
            yield {
                "source_type": "session",
                "source_id": sid,
                "source_title": str(s.get("title") or ""),
                "date": date,
                "created_at": created,
                "scope": sid,
                "steps": steps,
                "idea": idea,
            }


def _iter_ideas():
    """Iterate every recommendation idea, backed by the mtime cache (D18)."""
    yield from _collect_ideas()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def explain_list() -> dict:
    """All recommendations with a has-evidence flag (#11).

    Returns {items, n, n_with_evidence, n_missing_evidence}. Each item carries
    the idea id, symbol, side, confidence, rationale preview and where it lives
    (plan/session). Never raises; empty stores produce an empty list.
    """
    items = []
    for rec in _iter_ideas():
        idea = rec["idea"]
        meta = _evidence_meta(idea)
        view = _idea_view(idea)
        items.append(
            {
                **view,
                "has_evidence": meta["has_evidence"],
                "n_sources": meta["n_sources"],
                "n_steps": meta["n_steps"],
                "source_type": rec["source_type"],
                "source_id": rec["source_id"],
                "source_title": rec["source_title"],
                "date": rec["date"],
            }
        )
    return {
        "items": items,
        "n": len(items),
        "n_with_evidence": sum(1 for i in items if i["has_evidence"]),
        "n_missing_evidence": sum(1 for i in items if not i["has_evidence"]),
    }


def explain(idea_id: str) -> dict:
    """"Why?" breakdown for one recommendation: the claim text, the ordered
    reasoning chain (tool steps that produced it), the cited sources with
    links, and the data snapshot (what was known / when). Missing ids return a
    graceful `found: false` structure instead of an error."""
    target = str(idea_id or "").strip()
    for rec in _iter_ideas():
        if str(rec["idea"].get("idea_id") or "") == target:
            return _explain_record(rec)
    return {
        "found": False,
        "idea_id": target,
        "note": "No recommendation found for that idea id.",
        "reasoning_chain": [],
        "cited_sources": [],
        "snapshot": {},
        "has_evidence": False,
    }


def _explain_record(rec: dict) -> dict:
    idea = rec["idea"]
    steps = rec["steps"] or []
    meta = _evidence_meta(idea)

    # Reasoning chain: the ordered tool steps referenced by the idea's evidence
    # links; fall back to the full step list when nothing is referenced so an
    # idea still shows the research that produced it.
    ref_ids = {str(link.get("step_id") or "") for link in meta["evidence"] if link.get("step_id")}
    chain = [_step_view(s) for s in steps if s.get("step_id") in ref_ids]
    if not chain:
        chain = [_step_view(s) for s in steps]

    # Cited sources: every source URL across the idea's evidence links + steps,
    # deduped in first-seen order with a label for each. URLs are validated to
    # http(s) schemes only (D11).
    seen: set[str] = set()
    cited: list[dict] = []
    for link in meta["evidence"]:
        url = _clean_url(link.get("source_url"))
        if url and url not in seen:
            seen.add(url)
            cited.append(
                {
                    "label": str(link.get("tool") or "source"),
                    "source_url": url,
                    "step_id": str(link.get("step_id") or ""),
                }
            )
    for st in steps:
        for url in step_sources(st) or []:
            u = _clean_url(url)
            if u and u not in seen:
                seen.add(u)
                cited.append(
                    {
                        "label": str(st.get("tool") or "source"),
                        "source_url": u,
                        "step_id": str(st.get("step_id") or ""),
                    }
                )

    return {
        "found": True,
        **_idea_view(idea),
        "claim": str(
            idea.get("rationale") or idea.get("thesis") or idea.get("notes") or idea.get("summary") or ""
        ),
        "source_type": rec["source_type"],
        "source_id": rec["source_id"],
        "source_title": rec["source_title"],
        "date": rec["date"],
        "has_evidence": meta["has_evidence"],
        "evidence": meta["evidence"],
        "reasoning_chain": chain,
        "cited_sources": cited,
        "snapshot": _snapshot(rec),
    }


def _snapshot(rec: dict) -> dict:
    """What was known, and when — the producing session/plan context pinned."""
    out: dict[str, Any] = {
        "created_at": _num(rec.get("created_at")),
        "date": rec.get("date"),
        "source_type": rec["source_type"],
        "source_id": rec["source_id"],
        "source_title": rec["source_title"],
    }
    if rec["source_type"] == "session":
        try:
            sess = session_store().get(rec["source_id"])
        except Exception:  # noqa: BLE001
            sess = None
        if sess:
            out["status"] = str(sess.get("status") or "")
            out["provider"] = str(sess.get("provider") or "")
            out["updated_at"] = _num(sess.get("updated_at"))
            out["n_steps"] = len(sess.get("steps") or [])
            brief = sess.get("brief")
            if isinstance(brief, dict):
                out["objective"] = str(brief.get("objective") or "")
    else:
        try:
            p = plan_store().get(rec["source_id"])
        except Exception:  # noqa: BLE001
            p = None
        if p:
            out["kind"] = str(p.get("kind") or "")
            out["n_ideas"] = len(p.get("trade_plan") or [])
            out["run_finished_at"] = _num(p.get("run_finished_at"))
    return _clean(out)