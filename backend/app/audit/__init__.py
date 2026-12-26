"""The audit ledger's public surface (features #91, #92, #94).

Everything in the app records through this module, never through
:mod:`app.audit.store` directly, so there is exactly one place that decides:

- **whether** to record at all (``AXIOM_AUDIT_ENABLED``, plus a "quoting mock
  provider" exemption — see :func:`mocked`),
- **how** to shape the payload (redaction, size caps, usage/cost extraction),
- and what happens when it fails (**nothing** — a warning and move on).

The three writers are cheap and non-blocking in spirit but synchronous in fact:
they run one INSERT on the calling thread. That is the deliberate trade for
ordering guarantees (``seq``), and it is bounded by the body cap. Callers that
cannot afford it should not be on the request path at all.

Usage:
    from app.audit import record_llm_call, audit_context
    with audit_context(session_id=sid, role="critic"):
        call_id = record_llm_call(provider=..., model=..., request=..., response=...)
"""

from __future__ import annotations

import logging
import time
from typing import Any

from app.core.config import load_settings
from app.core.redact import key_id

from .context import (
    AuditContext,
    audit_context,
    current_context,
    current_context_row,
    reset_context,
    set_context,
)
from .pricing import cost_usd, estimate_call_tokens, extract_usage
from .provenance import APP_VERSION, app_version, build_stamp, git_sha
from .store import AuditStore as AuditStore
from .store import finish_reason_from as finish_reason_from
from .store import audit_store as audit_store
from .store import raw_dir as raw_dir
from .store import reset_store as reset_store
from .store import sha16 as sha16
from .store import tool_names_from as tool_names_from
from .store import valid_prompt_id as valid_prompt_id

log = logging.getLogger("axiom.audit")

__all__ = [
    "APP_VERSION",
    "AuditContext",
    "AuditStore",
    "app_version",
    "audit_context",
    "audit_enabled",
    "audit_store",
    "build_stamp",
    "cost_usd",
    "current_context",
    "current_context_row",
    "estimate_call_tokens",
    "extract_usage",
    "finish_reason_from",
    "git_sha",
    "key_id",
    "raw_dir",
    "record_decision",
    "record_http",
    "record_llm_call",
    "reset_context",
    "reset_store",
    "set_context",
    "sha16",
    "timed_llm_call",
    "valid_prompt_id",
]


def audit_enabled() -> bool:
    """Whether the audit ledger is switched on (env, read per call).

    Read at call time, not import time, so a test can flip it and so a long-lived
    process notices a settings change without a restart.
    """
    try:
        return bool(load_settings().audit_enabled)
    except Exception:  # noqa: BLE001 — an unreadable setting must not disable nothing
        return True


# --------------------------------------------------------------- writer: LLM --

def record_llm_call(
    *,
    request: Any = None,
    response: Any = None,
    provider: str = "",
    api: str = "",
    model: str = "",
    base_url: str = "",
    endpoint: str = "",
    api_key: str = "",
    status: int = 0,
    ok: bool | None = None,
    error: str = "",
    attempt: int = 1,
    duration_ms: int = 0,
    started_at: float | None = None,
    ts: float | None = None,
    finish_reason: str = "",
    tool_calls: list | None = None,
    system_text: str = "",
    messages: list | None = None,
    prompt_id: str = "",
    prompt_version: int = 0,
    request_id: str = "",
    extra: dict | None = None,
    # Attribution: these default from the ambient audit context, and an explicit
    # value wins (the transport layer leaves them blank; a direct caller — a
    # test, a script — can name them outright).
    session_id: str | None = None,
    parent_id: str | None = None,
    plan_id: str | None = None,
    role: str | None = None,
    round: int | None = None,
) -> str:
    """Record one LLM HTTP attempt. Returns the call id (``""`` when skipped).

    ``api_key`` is accepted only to compute a non-reversible ``key_id`` — the
    value itself is never stored, never logged and never returned.
    """
    if not audit_enabled():
        return ""
    try:
        messages = messages or []
        # The prompt/response bodies are what make this audit-worthy, so both the
        # request payload and the raw provider reply are captured verbatim (then
        # redacted and capped by the store).
        prompt_chars = sum(
            len(str(m.get("content") or "")) for m in messages if isinstance(m, dict)
        )
        if not prompt_chars and isinstance(request, dict):
            prompt_chars = len(str(request))

        response_text = _response_text(response)
        usage = extract_usage(response)
        estimated = 0
        tokens_prompt = usage["prompt"]
        tokens_completion = usage["completion"]
        if not usage["found"]:
            tokens_prompt, tokens_completion = estimate_call_tokens(request, response_text)
            estimated = 1
        tokens_total = usage["total"] or (tokens_prompt + tokens_completion)

        names = [
            str(tc.get("name") or "")
            for tc in (tool_calls or [])
            if isinstance(tc, dict)
        ]
        # The store derives usage, finish reason and tool names from the raw
        # payload itself; the wrapper only fills them in when it already has the
        # parsed reply in hand, so a direct caller cannot end up with blanks.
        if not names:
            names = tool_names_from(response)

        if not finish_reason:
            finish_reason = finish_reason_from(response)

        if ok is None:
            ok = 0 < int(status or 0) < 400

        overrides: dict[str, Any] = {}
        for key, value in (
            ("session_id", session_id),
            ("parent_id", parent_id),
            ("plan_id", plan_id),
            ("role", role),
            ("round", round),
        ):
            if value is not None:
                overrides[key] = value

        return audit_store().record_llm_call(
            ts=started_at if started_at is not None else (ts if ts is not None else time.time()),
            ended_at=time.time(),
            duration_ms=duration_ms,
            provider=provider,
            api=api,
            model=model,
            base_url=base_url,
            key_id=key_id(api_key),
            endpoint=endpoint,
            status=status,
            ok=ok,
            error=error,
            attempt=attempt,
            finish_reason=finish_reason,
            n_messages=len(messages),
            prompt_chars=prompt_chars,
            response_chars=len(response_text),
            n_tool_calls=len(tool_calls or names),
            tool_names=names,
            tokens_prompt=tokens_prompt,
            tokens_completion=tokens_completion,
            tokens_total=tokens_total,
            tokens_estimated=estimated,
            cost_usd=cost_usd(model, tokens_prompt, tokens_completion, provider),
            system_sha=sha16(system_text) if system_text else "",
            prompt_id=prompt_id,
            prompt_version=prompt_version,
            request_id=request_id,
            request=request if request is not None else {},
            response=response if response is not None else {},
            **(extra or {}),
            **overrides,
        )
    except Exception as exc:  # noqa: BLE001 — never break a run over an audit row
        log.warning("record_llm_call failed: %s", exc)
        return ""


def _response_text(response: Any) -> str:
    """Best-effort text of a provider response (for char counts and estimation)."""
    if response is None:
        return ""
    if isinstance(response, str):
        return response
    try:
        import json

        return json.dumps(response, default=str)
    except (TypeError, ValueError):
        return str(response)


class timed_llm_call:
    """Context manager timing one call and recording it on exit.

    Used by the capture layer so the retry loop can record every attempt
    (including transport failures that never produce a ``Response``) with one
    consistent duration measurement.

    Usage:
        with timed_llm_call(provider=..., request=..., ...) as rec:
            rec["response"] = resp.json()
            rec["status"] = resp.status_code
    """

    #: Parameters :func:`record_llm_call` accepts (kept in sync by a test).
    _PARAMS = frozenset(
        {
            "request", "response", "provider", "api", "model", "base_url",
            "endpoint", "api_key", "status", "ok", "error", "attempt",
            "duration_ms", "started_at", "finish_reason", "tool_calls",
            "system_text", "messages", "prompt_id", "prompt_version",
            "request_id", "extra",
        }
    )

    def __init__(self, **fields: Any) -> None:
        self.fields = fields
        self.record: dict[str, Any] = dict(fields)
        self._t0 = 0.0
        self.call_id = ""

    def __enter__(self) -> dict[str, Any]:
        self._t0 = time.perf_counter()
        self.record.setdefault("started_at", time.time())
        return self.record

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.record["duration_ms"] = int((time.perf_counter() - self._t0) * 1000)
        if exc is not None:
            self.record.setdefault("error", f"{type(exc).__name__}: {exc}")
            self.record.setdefault("status", 0)
            self.record["ok"] = False
        # Whitelist the recorder's own parameters so a caller stuffing extra
        # keys into the dict (for its own bookkeeping) cannot TypeError here.
        payload = {k: v for k, v in self.record.items() if k in self._PARAMS}
        self.call_id = record_llm_call(**payload)
        return False  # never swallow the exception


#: Same set as ``timed_llm_call._PARAMS``, module-level for reuse elsewhere.
_RECORD_LLM_PARAMS = timed_llm_call._PARAMS


# -------------------------------------------------------------- writer: HTTP --

def record_http(
    *,
    method: str,
    url: str,
    status: int = 0,
    ok: bool | None = None,
    error: str = "",
    duration_ms: int = 0,
    response_body: Any = None,
    response_bytes: int = 0,
    request_body: Any = None,
    provider: str = "",
    kind: str = "",
    caller: str = "",
    from_cache: bool | None = None,
    session_id: str | None = None,
    started_at: float | None = None,
    ts: float | None = None,
) -> str:
    """Record one outbound API call. Returns the row id (``""`` when skipped)."""
    if not audit_enabled():
        return ""
    try:
        from urllib.parse import urlparse

        parsed = urlparse(url if isinstance(url, str) else str(url))
        preview = ""
        if response_body is not None:
            preview = (
                response_body
                if isinstance(response_body, str)
                else _response_text(response_body)
            )
        if ok is None:
            ok = 0 < int(status or 0) < 400
        if not response_bytes and preview:
            response_bytes = len(preview.encode("utf-8", "replace"))
        return audit_store().record_http(
            ts=started_at if started_at is not None else (ts if ts is not None else time.time()),
            duration_ms=duration_ms,
            method=method,
            url=url if isinstance(url, str) else str(url),
            host=parsed.netloc,
            path=parsed.path,
            status=status,
            ok=ok,
            error=error,
            response_bytes=response_bytes,
            response_preview=preview[:2048],
            request_body=request_body,
            provider=provider,
            kind=kind,
            caller=caller,
            from_cache=bool(from_cache),
            session_id=session_id,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("record_http failed: %s", exc)
        return ""


# --------------------------------------------------------- writer: decisions --

def record_decision(
    *,
    kind: str = "idea",
    subject: str = "",
    side: str = "",
    instrument: str = "",
    confidence: str = "",
    sizing: str = "",
    risk_score: Any = None,
    reason: str = "",
    rationale: str = "",
    evidence_refs: list | None = None,
    call_ids: list | None = None,
    step_ids: list | None = None,
    outcome: str = "",
    outcome_pct: Any = None,
    prompt_id: str = "",
    prompt_version: int = 0,
    actor: str = "agent",
    session_id: str = "",
    plan_id: str = "",
    extra: dict | None = None,
    ts: float | None = None,
) -> str:
    """Record one decision. Returns the row id (``""`` when skipped)."""
    if not audit_enabled():
        return ""
    try:
        return audit_store().record_decision(
            ts=ts,
            kind=kind,
            subject=subject,
            side=side,
            instrument=instrument,
            confidence=confidence,
            sizing=sizing,
            risk_score=risk_score,
            reason=reason,
            rationale=rationale,
            evidence_refs=evidence_refs or [],
            call_ids=call_ids or [],
            step_ids=step_ids or [],
            outcome=outcome,
            outcome_pct=outcome_pct,
            prompt_id=prompt_id,
            prompt_version=prompt_version,
            actor=actor,
            session_id=session_id,
            plan_id=plan_id,
            extra=extra or {},
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("record_decision failed: %s", exc)
        return ""
