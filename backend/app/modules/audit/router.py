"""The audit API (features #91, #92, #94): the read surface over the ledger.

Read-only plus two deliberate administrative actions (purge, config). Nothing
here can modify a ledger row — the ledger is the record of what happened, and an
API that could rewrite it would defeat its purpose.

Route inventory (all under the module prefix ``/api``):

```
GET    /audit/stats                     aggregates: calls, tokens, cost, latency, error rate
GET    /audit/calls                     filtered, paginated call list (never bodies)
GET    /audit/calls/{id}                one call in full, redacted
GET    /audit/calls/{id}/raw            the stored bodies as text/plain (copy/paste, diff)
GET    /audit/http                      outbound API calls
GET    /audit/http/{id}
GET    /audit/decisions                 the decision ledger
GET    /audit/decisions/{id}
GET    /audit/timeline                  the unified harness for one session
GET    /audit/sessions/{sid}/calls      this session's calls + totals
GET    /audit/sessions/{sid}/conversation   chat-shaped turns for the console
GET    /audit/sessions/{sid}/cost       tokens + cost, split by model and pass
GET    /audit/models                    which models appear, with token/cost totals
GET    /audit/config                    current audit settings + row counts
PUT    /audit/config                    the mutable subset
POST   /audit/purge                     delete rows older than a timestamp
```

Every response is JSON-safe (the house rule): the store returns native types,
and the two endpoints that return raw text say so in their media type.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

# The conversation/response readers live in `app/agent/conversation.py`, because the chat loop
# needs the same normalisation and two parsers would eventually disagree about what the model
# saw. Imported at module top: they are used by handlers defined ABOVE where they used to be
# defined inline.
from ...agent.conversation import messages_of as _messages_of
from ...agent.conversation import response_text_of as _response_text_of
from ...agent.conversation import system_message_of as _system_message_of

log = logging.getLogger("axiom.modules.audit")


def _require_audit_admin(request: Request) -> None:
    from ...main import require_admin

    require_admin(request, "Administrator access is required to view audit records.")


router = APIRouter(prefix="/api", tags=["audit"], dependencies=[Depends(_require_audit_admin)])

#: Settings the UI may change. Env vars still win at read time
#: (`core.config.Settings.load`), so this is a persisted default, not an override.
_MUTABLE_SETTINGS = ("retain_days", "store_bodies", "max_body", "raw_mirror")

#: Settings keys in `settings` table namespace.
_SETTINGS_KEY = "audit.config"


def _author(request: Request | None = None) -> str:
    """Who built this export, for the audit trail (best-effort).

    With auth off there is no user, and a bundle still has to be attributable to
    *something* rather than blocking the export."""
    if request is None:
        return ""
    try:
        from ...core.accounts import current_owner

        return str(current_owner(request) or "")
    except Exception:  # noqa: BLE001 - attribution must never block an export
        return ""


def _store():
    """The ledger singleton (imported lazily so this module imports without a DB)."""
    from ...audit import audit_store

    return audit_store()


def _as_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _as_bool(value: Any) -> bool | None:
    """Parse a tri-state boolean query parameter.

    FastAPI does **not** coerce a ``bool | None`` query param: ``?ok=false``
    arrives as the string ``"false"``, which is truthy. Left unhandled that
    silently inverts the filter and returns every row instead of the failures —
    the worst kind of wrong, because the page looks like it worked.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise HTTPException(
        status_code=422,
        detail=f"expected a boolean (true/false), got {value!r}",
    )


def _window(
    since: str | float | None,
    until: str | float | None,
    days: int | None = None,
) -> tuple[float | None, float | None]:
    """Resolve the time window: explicit bounds win over a ``days`` shortcut.

    Accepts epoch seconds or an ISO date/datetime so a link can be written by hand
    (``?since=2026-10-01``).
    """
    lo = _as_float(since) if not isinstance(since, str) else _parse_time(since)
    hi = _as_float(until) if not isinstance(until, str) else _parse_time(until)
    if lo is None and days:
        lo = time.time() - float(days) * 86400
    return lo, hi


def _parse_time(raw: str) -> float | None:
    """Parse an ISO timestamp or epoch-seconds string; None when unparsable.

    Order matters. Trying ``float()`` first looks harmless but silently misreads
    a hand-written ``?since=2026`` as the epoch second 2026, and ``2026-10-01``
    would be rejected mid-way. Anything carrying a date separator or a colon is
    therefore treated as a timestamp *before* the numeric path is tried.
    """
    text = (raw or "").strip()
    if not text:
        return None
    if "-" in text or "T" in text or ":" in text or " " in text:
        try:
            from datetime import datetime

            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        # `.timestamp()` on a naive datetime goes through the platform's localtime
        # conversion, which raises OSError (Errno 22) on Windows for dates near the
        # epoch — the exact case a "since the beginning" link hits. Derive the
        # offset explicitly instead of letting the platform decide.
        try:
            return parsed.timestamp()
        except (OSError, OverflowError, ValueError):
            try:
                from datetime import timezone

                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return (parsed - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()
            except (OverflowError, ValueError):
                return None
    return _as_float(text)


def _persisted_config() -> dict[str, Any]:
    """The UI-set audit settings (a persisted default, never overriding env)."""
    try:
        from ...core import db

        value = db.get_setting(_SETTINGS_KEY, default={})
        return value if isinstance(value, dict) else {}
    except Exception:  # noqa: BLE001 — a settings read must not break the page
        return {}


def _effective_config() -> dict[str, Any]:
    """What is actually in force: env settings with the persisted UI values on top.

    Precedence is deliberately *env first*: an operator who sets
    ``AXIOM_AUDIT_MAX_BODY`` expects it to hold regardless of what a page wrote.
    The stored value only fills in what the environment leaves at its default.
    """
    from ...core.config import load_settings

    settings = load_settings()
    stored = _persisted_config()
    defaults = {
        "retain_days": 0,
        "store_bodies": True,
        "max_body": 262144,
        "raw_mirror": True,
    }
    out: dict[str, Any] = {
        "enabled": settings.audit_enabled,
        "retain_days": settings.audit_retain_days,
        "store_bodies": settings.audit_store_bodies,
        "max_body": settings.audit_max_body,
        "raw_mirror": settings.audit_raw_mirror,
        "raw_fold": settings.audit_raw_fold,
        "replay_mode": settings.replay_mode,
        "db": settings.audit_db or "",
        "mutable": list(_MUTABLE_SETTINGS),
        "stored": stored,
    }
    for key in _MUTABLE_SETTINGS:
        if key in stored and out.get(key) == defaults.get(key):
            out[key] = stored[key]
    return out


# --------------------------------------------------------------------- stats --


@router.get("/audit/stats")
def api_audit_stats(since: str = "", until: str = "", days: int | None = Query(None, ge=0, le=3650)):
    """Aggregate the ledger: calls, tokens, cost, latency percentiles and error
    rate, broken down by provider / model / pass, plus the outbound-HTTP and
    decision roll-ups. Scoped by `since`/`until` (ISO or epoch) or `days`."""
    lo, hi = _window(since, until, days)
    stats = _store().stats(since=lo, until=hi)
    stats["counts"] = _store().counts()
    return stats


@router.get("/audit/models")
def api_audit_models(since: str = "", until: str = "", days: int | None = Query(None, ge=0, le=3650)):
    """Which models actually ran, with their call/token/cost totals.

    A thin projection of `/audit/stats` because "what did this cost me, per
    model" is the question asked most often and deserves a stable shape."""
    lo, hi = _window(since, until, days)
    stats = _store().stats(since=lo, until=hi)
    return {
        "models": stats["by_model"],
        "providers": stats["by_provider"],
        "tokens_total": stats["tokens_total"],
        "cost_usd": stats["cost_usd"],
        "calls": stats["calls"],
        "estimated_calls": stats["tokens_estimated_calls"],
    }


# --------------------------------------------------------------------- calls --


@router.get("/audit/calls")
def api_audit_calls(
    session_id: str = "",
    role: str = "",
    provider: str = "",
    model: str = "",
    prompt_id: str = "",
    ok: bool | None = None,
    q: str = "",
    since: str = "",
    until: str = "",
    days: int | None = Query(None, ge=0, le=3650),
    min_tokens: int | None = Query(None, ge=0),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    """List LLM calls, newest first, with filters (session, pass, provider, model,
    prompt, success, free-text, time window, minimum tokens).

    Deliberately returns **metadata only** — never a request or response body — so
    a filtered list over a year of research stays cheap. Fetch one call by id for
    the bodies."""
    lo, hi = _window(since, until, days)
    store = _store()
    filters = {
        "session_id": session_id,
        "role": role,
        "provider": provider,
        "model": model,
        "prompt_id": prompt_id,
        "ok": ok,
        "q": q,
        "since": lo,
        "until": hi,
        "min_tokens": min_tokens,
        "limit": limit,
        "offset": offset,
    }
    filters['ok'] = _as_bool(ok)
    rows = store.list_calls(**filters)
    total = store.count_calls(**{k: v for k, v in filters.items() if k not in ("limit", "offset")})
    return {"calls": rows, "count": len(rows), "total": total, "limit": limit, "offset": offset}


@router.get("/audit/calls/{call_id}")
def api_audit_call(call_id: str, body: bool = Query(True, description="include request/response")):
    """One LLM call in full: the exact redacted request that was sent and the
    response that came back, plus usage, cost, latency and prompt identity."""
    row = _store().get_call(call_id, include_bodies=body)
    if row is None:
        raise HTTPException(status_code=404, detail="Call not found.")
    return row


@router.get("/audit/calls/{call_id}/raw", response_class=PlainTextResponse)
def api_audit_call_raw(call_id: str):
    """The stored request and response bodies as plain text.

    A separate endpoint because the useful action here is copy/paste or a diff
    against another call — which JSON escaping makes harder, not easier."""
    row = _store().get_call(call_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Call not found.")
    parts = [
        f"# call {row['id']}",
        f"# {row['ts']} role={row['role']} provider={row['provider']} model={row['model']}",
        f"# status={row['status']} ok={row['ok']} attempt={row['attempt']} "
        f"tokens={row['tokens_total']} cost=${row['cost_usd']}",
        "",
        "## REQUEST",
        row.get("request_json") or "",
        "",
        "## RESPONSE",
        row.get("response_json") or "",
    ]
    return "\n".join(parts)


# ---------------------------------------------------------------------- http --


@router.get("/audit/http")
def api_audit_http(
    session_id: str = "",
    provider: str = "",
    kind: str = "",
    method: str = "",
    ok: bool | None = None,
    q: str = "",
    since: str = "",
    until: str = "",
    days: int | None = Query(None, ge=0, le=3650),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    """Every outbound API call Axiom made (news, sentiment, search, crypto, macro,
    broker, webhook): provider, kind, URL, status, bytes and latency."""
    lo, hi = _window(since, until, days)
    store = _store()
    rows = store.list_http(
        session_id=session_id, provider=provider, kind=kind, method=method,
        ok=_as_bool(ok), q=q, since=lo, until=hi, limit=limit, offset=offset,
    )
    return {"requests": rows, "count": len(rows), "limit": limit, "offset": offset}


@router.get("/audit/http/{row_id}")
def api_audit_http_row(row_id: str):
    """One outbound call in full (URL, request body, response preview, error)."""
    row = _store().get_http(row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Request not found.")
    return row


# ----------------------------------------------------------------- decisions --


@router.get("/audit/decisions")
def api_audit_decisions(
    session_id: str = "",
    plan_id: str = "",
    subject: str = "",
    kind: str = "",
    outcome: str = "",
    actor: str = "",
    since: str = "",
    until: str = "",
    days: int | None = Query(None, ge=0, le=3650),
    limit: int = Query(200, ge=1, le=2000),
    offset: int = Query(0, ge=0),
):
    """The decision ledger: every trade decision with its reason, the evidence
    behind it, the LLM call that produced it and (later) its realized outcome."""
    lo, hi = _window(since, until, days)
    rows = _store().list_decisions(
        session_id=session_id, plan_id=plan_id, subject=subject, kind=kind,
        outcome=outcome, actor=actor, since=lo, until=hi, limit=limit, offset=offset,
    )
    return {"decisions": rows, "count": len(rows), "limit": limit, "offset": offset}


@router.get("/audit/decisions/{decision_id}")
def api_audit_decision(decision_id: str):
    """One decision, with the calls and tool steps that support it resolved."""
    store = _store()
    row = store.get_decision(decision_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Decision not found.")
    row["calls"] = [c for c in (store.get_call(cid) for cid in row.get("call_ids") or []) if c]
    return row


# ------------------------------------------------------------------ timeline --


@router.get("/audit/timeline")
def api_audit_timeline(
    session_id: str = Query(..., min_length=1),
    limit: int = Query(2000, ge=1, le=5000),
):
    """The unified harness for one session: LLM calls, decisions and outbound API
    calls merged into one time-ordered array of typed entries.

    This is the console's data source — building it server-side means the UI never
    has to join four lists and guess at ordering."""
    return {"session_id": session_id, "entries": _store().timeline(session_id=session_id, limit=limit)}


@router.get("/audit/sessions/{sid}/calls")
def api_audit_session_calls(sid: str, limit: int = Query(500, ge=1, le=2000)):
    """Every LLM call this session made, with its own token/cost roll-up."""
    store = _store()
    calls = store.list_calls(session_id=sid, limit=limit)
    return {
        "session_id": sid,
        "calls": calls,
        "count": len(calls),
        "cost": store.session_cost(sid),
    }


@router.get("/audit/sessions/{sid}/cost")
def api_audit_session_cost(sid: str):
    """Tokens and cost for one session, split by model and by pass (brief, critic,
    debate personas, risk triad, moderator, …)."""
    return _store().session_cost(sid)


@router.get("/audit/sessions/{sid}/conversation")
def api_audit_session_conversation(sid: str, limit: int = Query(500, ge=1, le=2000)):
    """The session as a chat-shaped thread for the Research console.

    Built from the ledger (authoritative, untruncated) with the session's tool
    steps and decisions woven in at their real timestamps, so the reader sees the
    actual sequence: system prompt → user turn → model tool call → tool result →
    decision. Falls back to the session's legacy `replay` when no ledger rows exist
    (a session that ran before the audit feature, or with auditing disabled), so the
    console is never empty for an old session."""
    from ...agent.store import steps_with_ids

    store = _store()
    calls = store.list_calls(session_id=sid, limit=limit)
    decisions = store.list_decisions(session_id=sid, limit=limit)
    timeline = store.timeline(session_id=sid, limit=limit)

    turns: list[dict] = []
    # The system prompt, once, from the first call's hash + the session's brief.
    if calls:
        first = store.get_call(sorted(calls, key=lambda c: c["seq"])[0]["id"])
        system = _system_message_of(first)
        if system:
            turns.append(
                {
                    "kind": "system",
                    "t": first["ts"],
                    "text": system,
                    "system_sha": first["system_sha"],
                    "prompt_id": first["prompt_id"],
                    "prompt_version": first["prompt_version"],
                    "provider": first["provider"],
                    "model": first["model"],
                }
            )

    # The user turn(s) come from the request payloads (the runner builds them).
    seen_user = set()
    for call in sorted(calls, key=lambda c: (c["ts"], c["seq"])):
        full = store.get_call(call["id"])
        for message in _messages_of(full):
            role = str(message.get("role") or "")
            content = str(message.get("content") or "")
            if role == "system" or not content:
                continue
            key = (role, content[:200])
            if role == "user" and key in seen_user:
                continue  # the same brief/history is re-sent every round
            if role == "user":
                seen_user.add(key)
            if role in ("user", "assistant"):
                turns.append(
                    {
                        "kind": role,
                        "t": full["ts"],
                        "text": content,
                        "call_id": full["id"],
                        "round": full["round"],
                    }
                )
        # The model's own output for this call.
        turns.append(
            {
                "kind": "llm",
                "t": full["ts"],
                "call_id": full["id"],
                "role": full["role"],
                "round": full["round"],
                "attempt": full["attempt"],
                "provider": full["provider"],
                "model": full["model"],
                "status": full["status"],
                "ok": full["ok"],
                "duration_ms": full["duration_ms"],
                "tokens_total": full["tokens_total"],
                "cost_usd": full["cost_usd"],
                "tool_names": full["tool_names"],
                "finish_reason": full["finish_reason"],
                "error": full["error"],
                "prompt_id": full["prompt_id"],
                "prompt_version": full["prompt_version"],
                "system_sha": full["system_sha"],
                "body_truncated": full["body_truncated"],
                "response_text": _response_text_of(full),
            }
        )

    # Tool steps (their real timestamps) — read from the session document, because
    # the step log is the session's own child table rather than an audit table.
    try:
        from ...main import agent_store

        session = agent_store.get(sid) or {}
        for step in steps_with_ids(session):
            turns.append(
                {
                    "kind": "tool",
                    "t": step.get("time") or step.get("ts") or 0,
                    "step_id": step.get("step_id"),
                    "tool": step.get("tool"),
                    "args": step.get("args") or {},
                    "ok": bool(step.get("ok", True)),
                    "duration_s": step.get("duration_s"),
                    "summary": step.get("summary") or "",
                    **({"shared_from": step["shared_from"]} if step.get("shared_from") else {}),
                }
            )
    except Exception as exc:  # noqa: BLE001 — steps are additive context
        log.debug("could not attach steps to conversation for %s: %s", sid, exc)

    for decision in decisions:
        turns.append(
            {
                "kind": "decision",
                "t": decision["ts"],
                "decision_id": decision["id"],
                "decision_kind": decision["kind"],
                "subject": decision["subject"],
                "side": decision["side"],
                "confidence": decision["confidence"],
                "sizing": decision["sizing"],
                "risk_score": decision["risk_score"],
                "reason": decision["reason"],
                "outcome": decision["outcome"],
                "call_ids": decision.get("call_ids") or [],
            }
        )

    turns.sort(key=lambda t: (t.get("t") or 0, _KIND_ORDER.get(t.get("kind"), 9), t.get("call_id") or ""))
    return {
        "session_id": sid,
        "turns": turns,
        "n_turns": len(turns),
        "has_ledger": bool(calls),
        "cost": store.session_cost(sid),
        "timeline": timeline,
    }


#: Render order for entries sharing a timestamp: the prompt, then the turns, then
#: what came of them. Without this a tool step and the model call that requested it
#: would sort arbitrarily.
_KIND_ORDER = {
    "system": 0,
    "user": 1,
    "assistant": 2,
    "llm": 3,
    "tool": 4,
    "decision": 5,
    "http": 6,
}


# -------------------------------------------------------------------- config --


@router.get("/audit/config")
def api_audit_config():
    """The audit settings actually in force, plus row counts and the time span —
    everything the Settings page needs to explain what is being recorded."""
    store = _store()
    config = _effective_config()
    config["counts"] = store.counts()
    config["raw_dir"] = str(_raw_dir())
    config["available"] = store.available()
    return config


@router.put("/audit/config")
def api_audit_config_put(payload: dict, request: Request):
    """Persist the mutable audit settings (retention, body capture, mirror).

    Environment variables still win at read time — this writes the stored default
    a deployment without those vars will use, which is what a UI toggle means.
    Admin-only: turning body capture off is a change to the evidence record."""
    from ...core import db
    from ...main import _admin_gate

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may change the audit config.")

    stored = _persisted_config()
    updates: dict[str, Any] = {}
    if "retain_days" in payload:
        try:
            updates["retain_days"] = max(0, int(payload["retain_days"]))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="retain_days must be an integer") from None
    if "store_bodies" in payload:
        updates["store_bodies"] = bool(payload["store_bodies"])
    if "raw_mirror" in payload:
        updates["raw_mirror"] = bool(payload["raw_mirror"])
    if "max_body" in payload:
        try:
            value = int(payload["max_body"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="max_body must be an integer") from None
        if value < 1024:
            raise HTTPException(status_code=422, detail="max_body must be at least 1024 bytes")
        updates["max_body"] = value
    stored.update(updates)
    db.set_setting(_SETTINGS_KEY, stored)
    log.info("audit config updated: %s", ", ".join(sorted(updates)) or "no changes")
    return api_audit_config()


def _raw_dir():
    from ...audit import raw_dir

    return raw_dir()


@router.post("/audit/purge")
def api_audit_purge(payload: dict | None = None, request: Request = None):  # type: ignore[assignment]
    """Delete ledger rows older than a cutoff.

    ``before`` (epoch or ISO) or ``days`` is required — there is deliberately no
    "purge everything" shortcut, because the ledger is the record of what the desk
    did and losing it silently is the failure this feature exists to prevent.
    ``scope`` limits the sweep to one table (default: all). Admin-only.
    """
    from ...main import _admin_gate

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may purge the audit ledger.")
    payload = payload or {}
    before = _parse_time(str(payload.get("before") or ""))
    if before is None:
        days = _as_float(payload.get("days"))
        if days is None or days <= 0:
            raise HTTPException(
                status_code=422,
                detail="provide 'before' (ISO or epoch) or a positive 'days'",
            )
        before = time.time() - days * 86400
    scope = str(payload.get("scope") or "all").strip().lower()
    if scope not in ("all", "calls", "http", "decisions", "exports"):
        raise HTTPException(status_code=422, detail=f"unknown scope {scope!r}")
    store = _store()
    deleted = store.purge(before=before, scope=scope)
    log.info("audit purge before=%s scope=%s deleted=%s", before, scope, deleted)
    return {"ok": True, "before": before, "scope": scope, "deleted": deleted, "counts": store.counts()}


# ------------------------------------------------------------ publication --


@router.post("/audit/export")
def api_audit_export(payload: dict | None = None, request: Request = None):
    """Build a publication audit bundle: one self-describing, hash-verified zip.

    This is the artifact a reviewer or a journal gets. It contains the report, every
    LLM call with its exact redacted request and response, every outbound API call,
    the decision rows, the tool steps, the prompt versions **actually used** with
    their bodies, a config snapshot, a `manifest.json` with a SHA-256 per file, and
    a `README.md` written for someone who has never seen Axiom.

    Request body: ``{scope?: session|plan|range|all, scope_id?, since?, until?,
    days?, include_bodies?(default true)}``. Admin-only: a bundle is the full evidence pack.
    """
    from ...main import _admin_gate

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may build an audit bundle.")
    payload = payload or {}
    scope = str(payload.get("scope") or "all").strip().lower()
    if scope not in ("session", "plan", "range", "all"):
        raise HTTPException(
            status_code=422,
            detail="scope must be one of session | plan | range | all",
        )
    scope_id = str(payload.get("scope_id") or "").strip()
    if scope in ("session", "plan") and not scope_id:
        raise HTTPException(status_code=422, detail=f"scope={scope} requires scope_id")

    lo, hi = _window(payload.get("since") or "", payload.get("until") or "", _as_float(payload.get("days")))
    try:
        from ...audit.exporter import build_bundle

        result = build_bundle(
            scope=scope,
            scope_id=scope_id,
            since=lo,
            until=hi,
            include_bodies=payload.get("include_bodies", True) is not False,
            actor=_author(request),
        )
    except Exception as exc:  # noqa: BLE001 — report a failed build, do not 500 blindly
        log.exception("audit bundle build failed")
        raise HTTPException(status_code=500, detail=f"bundle build failed: {exc}") from exc
    log.info("audit bundle %s built (%d bytes)", result["export_id"], result["bytes"])
    return result


@router.get("/audit/exports")
def api_audit_exports(request: Request, limit: int = Query(100, ge=1, le=1000)):
    """Every bundle built, newest first. A row outlives its file on purpose: "a
    bundle was built and handed over" is part of the audit record. Admin-only."""
    from ...main import _admin_gate

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may list audit exports.")
    return {"exports": _store().list_exports(limit=limit)}


@router.get("/audit/exports/{export_id}/download")
def api_audit_export_download(export_id: str, request: Request):
    """Download a bundle, verified against the hash recorded when it was built. Admin-only."""
    from fastapi.responses import FileResponse

    from ...audit.exporter import bundle_path
    from ...audit.store import sha256_file
    from ...main import _admin_gate

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may download an audit bundle.")

    path = bundle_path(export_id)
    if path is None:
        raise HTTPException(status_code=404, detail="Bundle not found (it may have been pruned).")
    try:
        digest = sha256_file(path)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"could not read the bundle: {exc}") from exc
    return FileResponse(
        path,
        media_type="application/zip",
        filename=f"axiom-audit-{export_id}.zip",
        headers={"X-Axiom-Bundle-Sha256": digest},
    )


@router.delete("/audit/exports/{export_id}")
def api_audit_export_delete(export_id: str, request: Request):
    """Delete a bundle file (the provenance row stays). Admin-only."""
    from ...main import _admin_gate

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may delete an audit export.")
    from ...audit.exporter import bundle_path

    path = bundle_path(export_id)
    if path is None:
        raise HTTPException(status_code=404, detail="Bundle not found.")
    try:
        path.unlink()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"could not delete the bundle: {exc}") from exc
    return {"ok": True, "export_id": export_id}


@router.get("/audit/sessions/{sid}/decisions")
def api_audit_session_decisions(sid: str, limit: int = Query(200, ge=1, le=2000)):
    """The decision rows one session produced."""
    return {"session_id": sid, "decisions": _store().list_decisions(session_id=sid, limit=limit)}


@router.post("/audit/sessions/{sid}/decisions/backfill")
def api_audit_backfill_decisions(sid: str):
    """Reconstruct decision rows for a session that predates the ledger.

    Sessions run before feature #94 have a ``trade_plan`` on the session document but
    no decision rows. This converts one on demand, stamped ``actor="backfill"`` so a
    reconstruction is never mistaken for a contemporaneous record.
    """
    try:
        from ...agent.decisions import backfill_session_decisions

        ids = backfill_session_decisions(sid)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        log.exception("decision backfill failed for %s", sid)
        raise HTTPException(status_code=500, detail=f"backfill failed: {exc}") from exc
    return {"ok": True, "session_id": sid, "written": len(ids), "ids": ids}
