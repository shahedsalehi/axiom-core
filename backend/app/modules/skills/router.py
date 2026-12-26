"""Skills module: the library the agent (and the operator) reads from.

Endpoints (contract shared with the frontend — do not drift):

    GET    /api/skills                    -> {skills: [...], count, sources}
    POST   /api/skills/refresh            -> {ok, added, updated, removed, errors}
    GET    /api/skills/{slug}             -> full skill (body, frontmatter, preflight, files)
    POST   /api/skills/{slug}             -> create or update  {body?|text?, note?, fork?}
    DELETE /api/skills/{slug}             -> move to .trash (never unlink)
    POST   /api/skills/{slug}/enable      -> {ok, skill}
    POST   /api/skills/{slug}/disable     -> {ok, skill}
    GET    /api/skills/{slug}/versions    -> {versions: [...]}
    POST   /api/skills/{slug}/rollback    -> {ok, skill}  {version}
    GET    /api/skills/{slug}/files/{path}-> {text, bytes}

Order matters: `/api/skills/refresh` is registered **before** `/api/skills/{slug}`,
because a parametrised route registered first swallows the literal one and the endpoint
then answers 404-or-wrong-object with no error anywhere. That is the same trap
`/api/data/catalog` documents.

Errors are `{ok: false, error}` with 400 for a bad request and 404 for a missing skill —
the shape the rest of the API uses, and what `AsyncState` on the page expects.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...core.accounts import current_owner
from ...skills import schema as schema_mod
from ...skills.schema import SkillError, SkillFrontmatter
from ...skills.store import skill_store

log = logging.getLogger("axiom.skills")

router = APIRouter(prefix="/api")


class SkillWriteBody(BaseModel):
    """Create/update payload: a whole document, or a body with optional frontmatter edits."""

    text: str = ""
    body: str = ""
    note: str = Field(default="", max_length=500)
    fork: bool = False
    #: Frontmatter fields the editor may change without hand-writing YAML. Ignored when
    #: `text` is given (the document is authoritative in that case).
    description: str | None = None
    tags: list[str] | None = None
    allowed_tools: list[str] | None = None
    discoverable: bool | None = None


def _err(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": message})


def _has_frontmatter_edits(body: SkillWriteBody) -> bool:
    return any(
        value is not None
        for value in (body.description, body.tags, body.allowed_tools, body.discoverable)
    )


def _merge_front(front: dict, body: SkillWriteBody) -> SkillFrontmatter:
    """Rebuild the frontmatter with the editor's changes, bumping the file's version.

    One renderer (``skills.schema.render``) means the page never hand-writes YAML, which is
    the only way a UI and a parser stay in agreement about quoting, lists and nesting.
    """
    data = dict(front or {})
    if body.description is not None:
        data["description"] = body.description
    if body.tags is not None:
        data["tags"] = list(body.tags)
    if body.allowed_tools is not None:
        data["allowed_tools"] = list(body.allowed_tools)
    if body.discoverable is not None:
        data["discoverable"] = bool(body.discoverable)
    requires = data.get("requires") or {}
    return SkillFrontmatter(
        name=str(data.get("name") or ""),
        description=str(data.get("description") or ""),
        version=int(data.get("version") or 1) + 1,
        tags=tuple(data.get("tags") or ()),
        discoverable=bool(data.get("discoverable", True)),
        allowed_tools=tuple(data.get("allowed_tools") or ()),
        references=tuple(data.get("references") or ()),
        model=str(data.get("model") or "main"),
        requires={key: tuple(value or ()) for key, value in requires.items()},
        schedule=str(data.get("schedule") or ""),
        deliver=tuple(data.get("deliver") or ()),
        extra=dict(data.get("extra") or {}),
    )


def schema_render(front: SkillFrontmatter, body: str) -> str:
    return schema_mod.render(front, body)


@router.get("/skills")
def api_list_skills(
    source: str = "",
    tag: str = "",
    enabled: str = "",
):
    """List the skill library: slug, description, source, tags and whether it is enabled.

    `source` filters builtin/local/marketplace, `tag` matches one tag, `enabled`
    accepts `true`/`false` (anything else = both). Reads the index only, so it is cheap
    enough for the page to poll.

    **The first call on a fresh database refreshes.** The index is a catalogue of files,
    and the package ships builtins, so an empty index with a non-empty builtin root means
    "never scanned", not "no skills" — reporting zero there made `axiom skills` look broken
    on a clean install until something else happened to refresh.
    """
    store = skill_store()

    def _rows() -> list[dict]:
        flag: bool | None = None
        if enabled.strip().lower() in ("true", "1", "yes"):
            flag = True
        elif enabled.strip().lower() in ("false", "0", "no"):
            flag = False
        return store.list(enabled=flag, source=source or None, tag=tag or None)

    rows = _rows()
    if not rows:
        try:
            if not store.list():
                store.refresh()
                rows = _rows()
        except Exception:  # noqa: BLE001 — a listing must never 500 over a refresh
            log.debug("could not refresh the skill index while listing", exc_info=True)
    return {"count": len(rows), "skills": rows}


@router.post("/skills/refresh")
def api_refresh_skills():
    """Rescan both skill roots and reconcile the index (the file is the truth).

    A file that fails to parse does not remove its last good row; it is reported in
    `errors` so a half-saved edit cannot silently delete a working skill.
    """
    try:
        return {"ok": True, **skill_store().refresh()}
    except Exception as exc:  # noqa: BLE001
        log.exception("skills refresh failed")
        return _err(500, f"could not refresh skills: {exc}")


@router.get("/skills/{slug}")
def api_get_skill(slug: str):
    """One skill in full: frontmatter, procedure body, requirements, files, preflight."""
    doc = skill_store().get(slug)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"No such skill: {slug}")
    return doc


@router.post("/skills/{slug}")
def api_write_skill(slug: str, body: SkillWriteBody, request: Request):
    """Create or update a skill.

    Three shapes, in order of precedence:

    * `text` — replace the whole document.
    * `body` + optional `description`/`tags`/`allowed_tools`/`discoverable` — the editor
      path: the frontmatter is merged server-side and re-rendered, so the page never has
      to hand-write YAML (one renderer, no drift).
    * `body` alone — replace only the procedure.

    Writing a *builtin* requires `fork: true`, which copies it into the user root first —
    the package is read-only.
    """
    from ...main import require_admin

    require_admin(request, "Administrator access is required to create or edit skills.")
    store = skill_store()
    owner = current_owner(request) or ""
    try:
        exists = store.get(slug) is not None
        if body.text.strip():
            doc = (
                store.update(slug, body.text, note=body.note, fork=body.fork)
                if exists
                else store.create(slug, body.text, note=body.note, owner=owner)
            )
        elif body.body.strip() or _has_frontmatter_edits(body):
            current = store.get(slug)
            if current is None:
                return _err(404, f"No such skill: {slug}")
            if current.get("error"):
                return _err(400, current["error"])
            front = _merge_front(current.get("frontmatter") or {}, body)
            text = schema_render(front, body.body if body.body.strip() else current.get("body", ""))
            doc = store.update(slug, text, note=body.note, fork=True)
        else:
            return _err(
                400,
                "provide `text` (whole document), or `body`/frontmatter fields to edit",
            )
        return {"ok": True, "skill": doc, "versions": store.versions(slug)[:5]}
    except SkillError as exc:
        return _err(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("could not write skill %s", slug)
        return _err(500, f"could not write skill: {exc}")


@router.delete("/skills/{slug}")
def api_delete_skill(slug: str):
    """Remove a user skill by moving it to `.trash` — recoverable, never unlinked.

    A builtin cannot be deleted (the package is read-only); disable it instead.
    """
    try:
        return {"ok": True, **skill_store().delete(slug)}
    except SkillError as exc:
        return _err(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("could not delete skill %s", slug)
        return _err(500, f"could not delete skill: {exc}")


def _toggle(slug: str, enabled: bool):
    try:
        return {"ok": True, "skill": skill_store().set_enabled(slug, enabled)}
    except SkillError as exc:
        return _err(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("could not toggle skill %s", slug)
        return _err(500, f"could not toggle skill: {exc}")


@router.post("/skills/{slug}/enable")
def api_enable_skill(slug: str):
    """Enable a skill (including a builtin, whose override lives in the index)."""
    return _toggle(slug, True)


@router.post("/skills/{slug}/disable")
def api_disable_skill(slug: str):
    """Disable a skill without deleting it. A disabled skill cannot be activated."""
    return _toggle(slug, False)


@router.get("/skills/{slug}/versions")
def api_skill_versions(slug: str):
    """Version history, newest first (metadata only — bodies are fetched on rollback)."""
    store = skill_store()
    if store.get(slug) is None:
        raise HTTPException(status_code=404, detail=f"No such skill: {slug}")
    return {"slug": slug, "versions": store.versions(slug)}


class RollbackBody(BaseModel):
    version: int = Field(ge=1)
    note: str = Field(default="", max_length=500)


@router.post("/skills/{slug}/rollback")
def api_skill_rollback(slug: str, body: RollbackBody):
    """Write an old version back as the new current version (history stays append-only)."""
    store = skill_store()
    try:
        doc = store.rollback(slug, body.version, note=body.note)
        return {"ok": True, "skill": doc, "versions": store.versions(slug)[:5]}
    except SkillError as exc:
        return _err(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("could not roll back skill %s", slug)
        return _err(500, f"could not roll back: {exc}")


@router.get("/skills/{slug}/files/{path:path}")
def api_skill_file(slug: str, path: str):
    """Read one bundled reference file (traversal-checked, 200 KB cap)."""
    try:
        return {"ok": True, **skill_store().read_file(slug, path)}
    except SkillError as exc:
        return _err(400, str(exc))
