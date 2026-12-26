"""The prompt registry API (feature #93): see, edit and version every prompt.

Nineteen prompts drive this app (the research loop, the tool protocol, the three
briefs, the critic, the debate personas, the risk triad, the panel moderator and
its four persona framings, the plan compiler and the two extraction prompts). This
module is how a human reads them, edits them, compares versions, tests a change
against the mock provider, and publishes.

Route inventory (under the module prefix ``/api``):

```
GET    /prompts                        the catalogue + which are customised
GET    /prompts/bundle                 the resolved active set + combined hash
GET    /prompts/export                 the whole active set (json | markdown)
GET    /prompts/{tid}                  one prompt: builtin, active, variables, versions
GET    /prompts/{tid}/versions         version history
GET    /prompts/{tid}/versions/{v}     one version's body
GET    /prompts/{tid}/diff?a=&b=       unified diff between two versions
POST   /prompts/{tid}                  publish a new version (and activate it)
POST   /prompts/{tid}/activate         switch the active version
POST   /prompts/{tid}/reset            point back at the shipped built-in
DELETE /prompts/{tid}/versions         drop every published version
POST   /prompts/{tid}/preview          render a candidate body without publishing
POST   /prompts/{tid}/test-run         run the real pipeline on a candidate (mock provider)
```

The distinction that matters: **`preview` costs nothing and `test-run` actually
runs the agent** (against the mock provider, so still no network). Preview answers
"how does this render"; test-run answers "what does the pipeline do with it".
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

log = logging.getLogger("axiom.modules.prompts")

router = APIRouter(prefix="/api", tags=["prompts"])

#: How much of an edit to accept. A prompt far larger than this is a mistake (or an
#: attempt to stuff a document into the system message), and the column is TEXT.
MAX_PROMPT_CHARS = 200_000


def _require_admin(request: Request) -> None:
    """A prompt is the system message every run uses; publishing one is an admin act."""
    from ...main import _admin_gate

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may change prompts.")

#: Sample values for the placeholders, so Preview shows something other than holes.
SAMPLE_VARS: dict[str, str] = {
    "max_rounds": "16",
    "today": "2026-10-15",
    "learnings_block": "",
    "tools": "- backtest(symbol*, strategy*) — run a backtest",
    "symbols": "BTC-USD, ETH-USD, SOL-USD",
    "snapshot": "### Indices\nSPY 684.20 +0.41% | QQQ 612.55 +0.66% | ^VIX 14.90 −3.2%",
}


def _registry():
    """The prompt registry (lazy so this module imports without a database)."""
    from ...agent.prompts import prompt_registry

    return prompt_registry()


def _author(request: Any = None) -> str:
    """Who published this version, for the audit trail.

    Best-effort: with auth off there is no user, and the version still has to be
    attributable to *something* rather than blocking the publish.
    """
    if request is None:
        return ""
    try:
        from ...core.accounts import current_owner

        return str(current_owner(request) or "")
    except Exception:  # noqa: BLE001 — attribution must never block an edit
        return ""


def _validate_body(body: Any) -> str:
    if not isinstance(body, str):
        raise HTTPException(status_code=422, detail="body must be a string")
    if not body.strip():
        raise HTTPException(status_code=422, detail="a prompt version needs a non-empty body")
    if len(body) > MAX_PROMPT_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"body is {len(body)} chars; the limit is {MAX_PROMPT_CHARS}",
        )
    return body


# ---------------------------------------------------------------- catalogue --


@router.get("/prompts")
def api_prompts_list():
    """Every prompt the app can send, with its active version and whether a human
    has edited it (``customized``). Version 0 is always the shipped built-in."""
    reg = _registry()
    templates = reg.list()
    return {
        "templates": templates,
        "count": len(templates),
        "customized": [t["id"] for t in templates if t.get("customized")],
        "kinds": sorted({t["kind"] for t in templates}),
    }


@router.get("/prompts/bundle")
def api_prompts_bundle():
    """The resolved active set and its combined hash.

    This hash is stamped on every session and plan, which is what lets a published
    report state exactly which prompt set produced it."""
    return _registry().resolve_bundle()


@router.get("/prompts/export")
def api_prompts_export(format: str = Query("json", description="json|markdown")):
    """The whole active prompt set, for a publication appendix or a code review.

    Includes the built-in body alongside the active one so a diff is possible
    without the database."""
    reg = _registry()
    bundle = reg.resolve_bundle()
    entries = []
    for tid in sorted(bundle["entries"]):
        info = reg.get(tid) or {}
        entries.append(
            {
                "id": tid,
                "label": info.get("label", tid),
                "kind": info.get("kind", ""),
                "description": info.get("description", ""),
                "version": bundle["entries"][tid]["version"],
                "sha": bundle["entries"][tid]["sha"],
                "body": info.get("active", {}).get("body", ""),
                "builtin_body": info.get("builtin", {}).get("body", ""),
                "customized": bool(info.get("customized")),
            }
        )
    fmt = (format or "json").strip().lower()
    payload = {"bundle_hash": bundle["bundle_hash"], "count": len(entries), "prompts": entries}
    if fmt == "json":
        return payload
    if fmt in ("markdown", "md"):
        lines = [
            "# Axiom prompt bundle",
            "",
            f"Bundle hash: `{bundle['bundle_hash']}`",
            f"Prompts: {len(entries)}",
            "",
        ]
        for e in entries:
            lines += [
                f"## {e['label']} (`{e['id']}`)",
                "",
                f"- kind: `{e['kind']}`",
                f"- active version: **{e['version']}**" + (" (customised)" if e["customized"] else " (built-in)"),
                f"- sha: `{e['sha']}`",
                "",
                f"{e['description']}",
                "",
                "```text",
                e["body"],
                "```",
                "",
            ]
        return PlainTextResponse("\n".join(lines), media_type="text/markdown")
    raise HTTPException(status_code=422, detail=f"unknown format {format!r}; use json or markdown")


# -------------------------------------------------------------- one template --


@router.get("/prompts/{template_id}")
def api_prompts_get(template_id: str):
    """One prompt: the shipped built-in, the active body, both hashes, the declared
    placeholders and the full version history."""
    info = _registry().get(template_id)
    if info is None:
        raise HTTPException(status_code=404, detail=f"Unknown prompt {template_id!r}")
    info["sample_vars"] = {v: SAMPLE_VARS.get(v, "") for v in info.get("variables", [])}
    return info


@router.get("/prompts/{template_id}/versions")
def api_prompts_versions(template_id: str):
    """Version history, newest first, with the immutable built-in last."""
    info = _registry().get(template_id)
    if info is None:
        raise HTTPException(status_code=404, detail=f"Unknown prompt {template_id!r}")
    return {"template_id": template_id, "versions": info.get("versions", [])}


@router.get("/prompts/{template_id}/versions/{version}")
def api_prompts_version(template_id: str, version: int):
    """One version's body (version 0 is the shipped built-in)."""
    body = _registry().version_body(template_id, version)
    if body is None:
        raise HTTPException(status_code=404, detail=f"{template_id} has no version {version}")
    return {"template_id": template_id, "version": version, "body": body}


@router.get("/prompts/{template_id}/diff")
def api_prompts_diff(
    template_id: str,
    a: int = Query(..., description="from version (0 = built-in)"),
    b: int = Query(..., description="to version"),
):
    """A line-level unified diff between two versions of one prompt."""
    try:
        return _registry().diff(template_id, a, b)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ------------------------------------------------------------------ authoring --


@router.post("/prompts/{template_id}")
def api_prompts_publish(template_id: str, payload: dict, request: Request):
    """Publish a new version of a prompt (and make it active by default).

    The body is stored **verbatim** — it is the artifact being published, so
    normalising it would make the record a lie. Request body:
    ``{body, change_note?, activate?(default true)}``"""
    _require_admin(request)
    body = _validate_body(payload.get("body"))
    reg = _registry()
    known = {t["id"] for t in reg.list()}
    if template_id not in known:
        raise HTTPException(status_code=404, detail=f"Unknown prompt {template_id!r}")
    try:
        result = reg.publish(
            template_id,
            body,
            change_note=str(payload.get("change_note") or ""),
            author=_author(request),
            activate=payload.get("activate", True) is not False,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    log.info(
        "prompt %s published as v%s by %s", template_id, result["version"], result["author"] or "unknown"
    )
    return result


@router.post("/prompts/{template_id}/activate")
def api_prompts_activate(template_id: str, payload: dict | None = None, request: Request = None):  # type: ignore[assignment]
    """Switch which version is in force (``version: 0`` restores the built-in)."""
    _require_admin(request)
    payload = payload or {}
    try:
        version = int(payload.get("version"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="version must be an integer") from None
    try:
        return _registry().activate(template_id, version)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/prompts/{template_id}/reset")
def api_prompts_reset(template_id: str, request: Request):
    """Point the template back at the shipped built-in.

    The published versions stay in the history on purpose: an audit trail that
    loses the version it superseded is not an audit trail."""
    _require_admin(request)
    if _registry().get(template_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown prompt {template_id!r}")
    return _registry().reset(template_id)


@router.delete("/prompts/{template_id}/versions")
def api_prompts_delete_versions(template_id: str, request: Request):
    """Drop every published version, returning the template to the shipped one."""
    _require_admin(request)
    if _registry().get(template_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown prompt {template_id!r}")
    deleted = _registry().delete_versions(template_id)
    return {"ok": True, "deleted": deleted, "active_version": 0}


# ------------------------------------------------------------------- trying --


@router.post("/prompts/{template_id}/preview")
def api_prompts_preview(template_id: str, payload: dict | None = None):
    """Render a candidate body **without publishing it**.

    Request body: ``{body?}`` (defaults to the active body) and ``{vars?}``
    (defaults to built-in sample values). Returns the rendered text, the
    placeholders that had no value, and the byte size — the cheapest way to see
    what an edit actually produces."""
    payload = payload or {}
    reg = _registry()
    if reg.get(template_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown prompt {template_id!r}")

    candidate = payload.get("body")
    if candidate is None:
        info = reg.get(template_id) or {}
        body = (info.get("active") or {}).get("body", "")
        entry_vars = info.get("variables", [])
    else:
        body = _validate_body(candidate)
        # An edited body may reference placeholders the shipped one did not; the
        # caller supplies the values, so the declared list is only a default.
        entry_vars = (_registry().get(template_id) or {}).get("variables", [])

    variables: dict[str, Any] = {v: SAMPLE_VARS.get(v, "") for v in entry_vars}
    supplied = payload.get("vars")
    if isinstance(supplied, dict):
        variables.update({str(k): v for k, v in supplied.items()})

    # Render through the registry so the SAME format rules apply as at run time
    # (that equivalence is the whole point of a preview).
    rendered = _render_candidate(reg, template_id, body, variables)
    return {
        "template_id": template_id,
        "text": rendered.text,
        "chars": len(rendered.text),
        "missing": list(rendered.missing),
        "vars": variables,
    }


class _Rendered:
    """Minimal carrier so `preview` can share the registry's rendering rules."""

    def __init__(self, text: str, missing: tuple[str, ...] = ()) -> None:
        self.text = text
        self.missing = missing


def _render_candidate(reg, template_id: str, body: str, variables: dict[str, Any]) -> _Rendered:
    """Render ``body`` with the registry's rules for ``template_id``.

    Uses the shipped template's format mode, so a preview of a "replace"-mode
    prompt (the tool protocol, whose body embeds literal JSON) does not try to
    ``format`` braces that are meant to be sent to the model verbatim.
    """
    from ...agent.prompts import _MissingRecorder, builtin_catalogue

    entry = builtin_catalogue().get(template_id)
    mode = entry.format_mode if entry is not None else "format"
    if mode == "replace":
        text = body
        for key in (entry.variables if entry is not None else tuple(variables)):
            token = "{" + key + "}"
            if token in text:
                text = text.replace(token, str(variables.get(key, "")))
        return _Rendered(text)
    mapping = _MissingRecorder(variables)
    try:
        return _Rendered(body.format_map(mapping), tuple(mapping.missing))
    except (KeyError, IndexError, ValueError, AttributeError) as exc:
        log.warning("preview of %s could not be formatted: %s", template_id, exc)
        return _Rendered(body, ())


@router.post("/prompts/{template_id}/test-run")
def api_prompts_test_run(template_id: str, payload: dict | None = None, request: Request = None):
    """Run the **real pipeline** on a candidate body, against the mock provider.

    Preview tells you how an edit renders; this tells you what the pipeline does
    with it. It publishes the candidate as a non-active version first (so the run
    is reproducible from its version number), runs one mock session, and reports
    the session id — then leaves the active version alone, because a test is not a
    publish.

    No network is involved: the mock provider's replies are canned, and the tools
    it calls are real but read only the local cache."""
    payload = payload or {}
    body = payload.get("body")
    reg = _registry()
    info = reg.get(template_id)
    if info is None:
        raise HTTPException(status_code=404, detail=f"Unknown prompt {template_id!r}")

    if body is not None:
        body = _validate_body(body)
        # Park the candidate at a version number so the run is attributable, but do
        # NOT activate it — an experiment must not change what the desk sends.
        version = None
        try:
            published = reg.publish(
                template_id,
                body,
                change_note="test-run candidate (not activated)",
                author=_author(request),
                activate=False,
            )
            version = published["version"]
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    else:
        version = (info.get("active") or {}).get("version", 0)

    try:
        from ...agent.runner import run_agent
        from ...agent.store import session_store
    except Exception as exc:  # noqa: BLE001 — a missing agent module is a 500 with a reason
        raise HTTPException(status_code=503, detail=f"agent unavailable: {exc}") from exc

    # Temporarily point the template at the candidate, run, then put it back. The
    # publish above used activate=False, so "putting it back" is the previous
    # active version, which agent_sessions does not need to know about.
    before = (info.get("active") or {}).get("version", 0)
    reg.activate(template_id, version)
    try:
        store = session_store()
        sid = store.create(
            {
                "title": f"Prompt test: {template_id} v{version}",
                "objective": (
                    "Validate a prompt edit. Run two quick experiments and reply with "
                    '{"report": "..."} — this is a prompt smoke test, not research.'
                ),
                "kind": "research",
                "prompt_test": {"template_id": template_id, "version": version},
            }
        )
        from ...agent.config import MemberConfig

        mock = MemberConfig(provider="mock", model="mock-1", max_rounds=3)
        result = run_agent(mock, store, sid)
    except Exception as exc:  # noqa: BLE001 — report the failure, do not 500
        log.exception("prompt test-run failed for %s", template_id)
        raise HTTPException(status_code=500, detail=f"test run failed: {exc}") from exc
    finally:
        # Always restore: a failed experiment must not leave the desk on a
        # candidate prompt.
        try:
            reg.activate(template_id, before)
        except Exception:  # noqa: BLE001
            log.warning("could not restore prompt %s to v%s after a test run", template_id, before)

    return {
        "template_id": template_id,
        "tested_version": version,
        "active_version": before,
        "activated": False,
        "session_id": sid,
        "status": result.get("status"),
        "report_preview": (result.get("report") or "")[:800],
        "note": (
            "The candidate was saved as a version but NOT activated, so the desk keeps "
            "sending the previous prompt. Open the session to read the full run."
        ),
    }
