"""Research-agent endpoints, moved verbatim out of app/main.py (wave W4-J).

Contract freeze: paths, request/response shapes and status codes here are
byte-identical to the pre-module monolith (frontend + tests depend on them).
Covers the /api/agent family (39 routes: 29 session/panel/learning + 8 P1-1 DAG
+ 2 P1-3 hybrid RAG):

    GET/PUT  /api/agent/config         GET  /api/agent/providers
    POST     /api/agent/sessions       GET  /api/agent/sessions[/{sid}]
    POST     /api/agent/sessions/{sid}/run|lint|share|approve
    GET      /api/agent/sessions/{sid}/evidence
    DELETE   /api/agent/sessions/{sid}
    POST     /api/agent/parse-brief    POST /api/agent/panel
    GET      /api/agent/models         GET/POST/DELETE /api/agent/panels[/{name}]
    GET/POST /api/agent/learnings      DELETE /api/agent/learnings/{lid}
    POST     /api/agent/learnings/teach (P0-1 Teach button: tagged learning lane)
POST     /api/agent/learnings/{lid}/promote (P1-4 promote to global)
    GET      /api/agent/rag            GET  /api/agent/market-context
    GET      /api/agent/rag/search     POST /api/agent/rag/vault (P1-3 vault proxy)
    POST     /api/agent/morning-brief | weekly-brief | portfolio-review
             | crypto-brief

    GET/PUT  /api/agent/config         GET  /api/agent/providers
    POST     /api/agent/sessions       GET  /api/agent/sessions[/{sid}]
    POST     /api/agent/sessions/{sid}/run|lint|share|approve
    GET      /api/agent/sessions/{sid}/evidence
    DELETE   /api/agent/sessions/{sid}
    POST     /api/agent/parse-brief    POST /api/agent/panel
    GET/POST /api/agent/models        GET/POST/DELETE /api/agent/panels[/{name}]
    GET/POST /api/agent/learnings      DELETE /api/agent/learnings/{lid}
    GET      /api/agent/rag            GET  /api/agent/market-context
    POST     /api/agent/morning-brief | weekly-brief | portfolio-review
             | crypto-brief

Domain logic lives in `app.agent.*` and is imported rather than copied.
Shared state/helpers that stayed in the monolith (`agent_cfg`, `agent_store`,
`_start_session`, `_start_panel`, `_alpaca_client`, `_redact_keys`,
`_evidence_step`, `cache` in `app/main.py`) are imported lazily inside
handlers to avoid circular imports; everything else imports at module level.
`AgentApprovalRequest` moved here from main.py (only these routes used it).
"""

import json
import os
import time
import re
from datetime import date, datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ... import universe
from ...agent.config import PROVIDERS
from ...agent.tools import _clean as _json_clean
from ...core.accounts import current_owner
from ...engine import strategies

router = APIRouter(prefix="/api")

# Contract freeze: every (method, path) this module serves, exactly as they
# existed in app/main.py before the W4-J migration. tests/test_agent_module.py
# asserts the live router matches this list 1:1.
ROUTE_INVENTORY: list[tuple[str, str]] = [
    ("GET", "/api/agent/config"),
    ("PUT", "/api/agent/config"),
    ("GET", "/api/agent/providers"),
    ("POST", "/api/agent/sessions"),
    ("POST", "/api/agent/parse-brief"),
    ("POST", "/api/agent/chat"),
    ("POST", "/api/agent/chat/stream"),
    ("GET", "/api/agent/chat/{sid}/history"),
    ("POST", "/api/agent/eval"),
    ("GET", "/api/agent/eval/runs"),
    ("GET", "/api/agent/eval/runs/{run_id}"),
    ("POST", "/api/agent/eval/runs/{run_id}/settle"),
    ("GET", "/api/agent/eval/compare"),
    ("GET", "/api/agent/sessions/{sid}/diagnose"),
    ("POST", "/api/agent/sessions/{sid}/resume"),
    ("GET", "/api/agent/sessions/{sid}/trajectory"),
    ("POST", "/api/agent/panel"),
    ("GET", "/api/agent/models"),
    ("POST", "/api/agent/models"),
    ("GET", "/api/agent/panels"),
    ("POST", "/api/agent/panels"),
    ("DELETE", "/api/agent/panels/{name}"),
    ("GET", "/api/agent/learnings"),
    ("GET", "/api/agent/rag"),
    ("GET", "/api/agent/rag/search"),
    ("POST", "/api/agent/rag/vault"),
    ("POST", "/api/agent/learnings"),
    ("POST", "/api/agent/learnings/teach"),
    ("POST", "/api/agent/learnings/{lid}/promote"),
    ("DELETE", "/api/agent/learnings/{lid}"),
    ("POST", "/api/agent/sessions/{sid}/share"),
    ("GET", "/api/agent/market-context"),
    ("POST", "/api/agent/morning-brief"),
    ("POST", "/api/agent/evening-brief"),
    ("POST", "/api/agent/portfolio-review"),
    ("POST", "/api/agent/desk-run"),
    ("POST", "/api/agent/stock-research"),
    ("POST", "/api/agent/weekly-brief"),
    ("POST", "/api/agent/crypto-brief"),
    ("GET", "/api/agent/sessions"),
    ("POST", "/api/agent/sessions/{sid}/run"),
    ("POST", "/api/agent/sessions/{sid}/lint"),
    ("GET", "/api/agent/sessions/{sid}"),
    ("GET", "/api/agent/sessions/{sid}/evidence"),
    ("POST", "/api/agent/sessions/{sid}/approve"),
    ("DELETE", "/api/agent/sessions/{sid}"),
    ("POST", "/api/agent/dag/plan"),
    ("GET", "/api/agent/dag/{plan_id}"),
    ("PUT", "/api/agent/dag/{plan_id}"),
    ("POST", "/api/agent/dag/{plan_id}/approve"),
    ("POST", "/api/agent/dag/{plan_id}/run"),
    ("GET", "/api/agent/dag/runs/{run_id}"),
    ("GET", "/api/agent/dag/runs/{run_id}/artifacts/{task_id}"),
    ("GET", "/api/agent/dag/runs/{run_id}/evidence"),
]


@router.get("/agent/config")
def api_agent_config(request: Request, include_key: bool = Query(False)):
    """Current research-agent config.
    Keys: provider, provider_label, api, base_url, model, temperature,
    max_rounds, hitl, *_api_key_set flags, default_models, alpaca_* settings.

    **API keys are not returned by default.** ``include_key=true`` returns them, and
    exists only so the Settings form can offer an explicit "reveal" — a credential
    should not ride along on an ordinary page load, where a proxy log, a devtools
    capture or a screenshot would pick it up. The form uses the ``*_api_key_set``
    flags to show that a key is configured without ever holding its value. Revealing
    the stored keys is an admin action."""
    from ...main import _admin_gate, agent_cfg

    if include_key:
        gate = _admin_gate(request)
        if gate is not None:
            raise HTTPException(status_code=403, detail="Only an administrator may reveal API keys.")
    return agent_cfg.public(include_key=include_key)


@router.put("/agent/config")
def api_agent_config_put(payload: dict, request: Request):
    """Update the agent config JSON (provider, model, keys) and persist it.
    Body uses config keys like provider, api_key, base_url, model, temperature,
    max_rounds, hitl and the optional news/Alpaca API keys; responds with the
    same public config shape as GET /api/agent/config.

    Admin-only: a config write can change the model endpoint (where prompts and tool
    results are sent), the Alpaca keys, and the live-trading enable flag."""
    from ...main import _admin_gate, agent_cfg

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may change the agent config.")
    try:
        return agent_cfg.update(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/agent/providers")
def api_agent_providers():
    """List supported LLM providers and their presets.
    Returns {providers: {name: {label, api, base_url, model, env_key}}}."""
    return {"providers": PROVIDERS}


@router.post("/agent/sessions")
def api_agent_create(payload: dict):
    """Create a research session with an optional date or zoned `news_as_of` cutoff."""
    from ...main import _start_session, agent_store

    brief = {
        "title": str(payload.get("title") or "Research"),
        "objective": str(payload.get("objective") or ""),
        "symbols": payload.get("symbols") or [],
        "strategies": payload.get("strategies") or [],
        "context": str(payload.get("context") or ""),
        "schedule": {
            "enabled": bool(payload.get("schedule_enabled", False)),
            "every_hours": float(payload.get("schedule_hours", 24) or 24),
        },
    }
    if payload.get("news_as_of"):
        from ...data.documents import publication_cutoff

        try:
            brief["news_as_of"] = publication_cutoff(str(payload["news_as_of"]))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Optional memory partition (P1-4): omitted means unbucketed, which readers
    # treat as shared "legacy" heritage, so a session stays shared unless the caller
    # deliberately partitions it. Deliberately NOT derived from the session user --
    # that would silently hide new sessions from everyone else.
    sid = agent_store.create(brief, owner=payload.get("scope") or None)
    if payload.get("run", True):
        _start_session(sid)
    return agent_store.get_summary(sid)


@router.post("/agent/parse-brief")
def api_agent_parse_brief(payload: dict):
    """One-line brief parsing (#23): NL request -> structured brief via LLM."""
    from ...main import agent_cfg, cache

    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Provide a brief text to parse.")
    known_symbols = list(cache.cached_symbols()) + list(universe.build_universe())
    known_strategies = [s["name"] for s in strategies.list_strategies()]
    from ...agent.brief import parse_brief
    from ...agent.llm import make_client

    brief = parse_brief(
        make_client(agent_cfg), text, known_symbols, known_strategies
    )
    return brief


@router.post("/agent/panel")
def api_agent_panel(payload: dict):
    """Multi-model consensus & bull/bear debate (#4): run the same brief on 2+
    models in parallel (any mix of local/cloud), then synthesize.

    payload: {title, objective, symbols, strategies, context,
              panel: {mode: consensus|debate|auto,
                      max_rounds,
                      members: [{provider, model, base_url?, api_key?, role?, label?, temperature?}],
                      moderator?: {mode: auto|member|separate|none, ...}},
              run: bool}
    """
    from ...agent.panel import validate_panel_members
    from ...main import _start_panel, agent_store

    panel_cfg = payload.get("panel") or {}
    try:
        members = validate_panel_members(panel_cfg.get("members") or [])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if len(members) < 2:
        raise HTTPException(status_code=400, detail="A panel needs at least 2 members.")
    providers = {p for p in PROVIDERS}
    for m in members:
        if not m.get("provider") or m.get("provider") not in providers:
            raise HTTPException(
                status_code=400,
                detail="Each panel member needs a provider from: {}".format(", ".join(sorted(providers))),
            )
    panel_cfg = dict(panel_cfg)
    panel_cfg["members"] = members
    brief = {
        "title": str(payload.get("title") or "Panel research"),
        "objective": str(payload.get("objective") or ""),
        "symbols": payload.get("symbols") or [],
        "strategies": payload.get("strategies") or [],
        "context": str(payload.get("context") or ""),
        "kind": "panel",
        "schedule": {"enabled": False},
    }
    sid = agent_store.create(brief)
    agent_store.update(sid, panel=panel_cfg)
    if payload.get("run", True):
        if not _start_panel(sid):
            raise HTTPException(status_code=409, detail="Panel is already running.")
    return agent_store.get_summary(sid)


@router.get("/agent/models")
def api_agent_models(provider: str = "lmstudio", base_url: str = ""):
    """List models available for a provider (for the Panel page's model
    picker and the Settings page's model list). Local servers are probed
    keyless; providers without a listable catalog yield []."""
    from ...agent.panel import CATALOG_PROVIDERS, fetch_provider_models

    if provider not in CATALOG_PROVIDERS:
        return {"models": []}
    base = base_url or PROVIDERS.get(provider, {}).get("base_url", "")
    return {"provider": provider, "base_url": base,
            "models": fetch_provider_models(provider, base)}


def _resolve_catalog_key(provider: str, explicit: str) -> str:
    """Key resolution for model-catalog fetches: the key typed in the UI
    wins, then the stored key when that provider is active, then the
    provider's env var. Never raises; "" means an unauthenticated probe."""
    if (explicit or "").strip():
        return explicit.strip()
    try:
        from ...main import agent_cfg

        if agent_cfg.provider() == provider and agent_cfg.api_key():
            return agent_cfg.api_key()
    except Exception:  # noqa: BLE001
        pass
    return os.environ.get(PROVIDERS.get(provider, {}).get("env_key") or "", "") or ""


@router.post("/agent/models")
def api_agent_models_post(payload: dict):
    """List models for a provider using the caller's API key (for the
    Settings page's model picker). Body {provider, base_url?, api_key?};
    the key travels in the POST body (never a query string) and is not
    stored. Responds {provider, base_url, models: [ids]}."""
    from ...agent.panel import fetch_provider_models

    provider = str((payload or {}).get("provider") or "").strip()
    if not provider or provider not in PROVIDERS:
        return {"models": []}
    base = str((payload or {}).get("base_url") or "").strip()
    base = base or PROVIDERS.get(provider, {}).get("base_url", "")
    key = _resolve_catalog_key(provider, str((payload or {}).get("api_key") or ""))
    return {"provider": provider, "base_url": base,
            "models": fetch_provider_models(provider, base, key)}


@router.get("/agent/panels")
def api_agent_panels_list():
    """List saved multi-model panel presets (API keys redacted).
    Returns {panels: [{name, mode, max_rounds, members, moderator}]}."""
    from ...agent.panel import panel_store

    return {"panels": panel_store().list()}


@router.post("/agent/panels")
def api_agent_panels_save(payload: dict):
    """Save (create or replace) a panel preset by name.
    Body {name, mode, max_rounds, members: [{provider, role, model, ...}],
    moderator}; responds with the saved entry (keys redacted)."""
    from ...agent.panel import panel_store

    try:
        return panel_store().save(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/agent/panels/{name}")
def api_agent_panels_delete(name: str):
    """Delete a saved panel preset by name; 404 if it doesn't exist."""
    from ...agent.panel import panel_store

    if not panel_store().delete(name):
        raise HTTPException(status_code=404, detail="Panel preset not found.")
    return {"ok": True}


@router.get("/agent/learnings")
def api_agent_learnings(
    request: Request,
    symbols: str = "",
    strategies: str = "",
    kind: str = Query(None),
    tag: str = Query(None),
    owner: str = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    """Knowledge base (#25, P0-1): list persistent agent learnings. Supports kind/tag/owner filters.

    `owner` filters provenance (teach/remember/legacy); the memory partition
    (P1-4) comes from the caller's session and is applied separately."""
    from ...agent.knowledge import knowledge_store

    syms = [s for s in symbols.split(",") if s.strip()] if symbols else None
    strats = [s for s in strategies.split(",") if s.strip()] if strategies else None
    return {
        "learnings": knowledge_store().list(
            symbols=syms,
            strategies=strats,
            limit=limit,
            kind=kind,
            tag=tag,
            owner=owner,
            scope=current_owner(request),
        )
    }


@router.get("/agent/rag")
def api_agent_rag(request: Request, q: str = "", symbols: str = "", strategies: str = "", top_k: int = Query(8, ge=1, le=20), explain: int = Query(0, ge=0, le=1), mode: str = ""):
    """Semantic RAG (#51): retrieve relevant memory (knowledge + journal +
    past sessions) for a query — char n-gram similarity, no external deps.

    Teach-aware ranking (P0-2): `kind:teach` entries with symbol overlap
    (or context/benchmark tags) outrank legacy peers; injection is capped at
    800 chars. Pass `explain=1` for scored rows `{hits:[{text, source,
    score, why}]}` (verifier triage); the default `{query, results}`
    shape is unchanged. `mode` (P1-3: auto|trigram|hybrid, default
    `AXIOM_RAG_MODE`) selects the ranking tier; hybrid blends
    0.60*embedding + 0.30*trigram + 0.10*recency with the same boosts."""
    from ...agent.rag import rag_search

    syms = [s for s in symbols.split(",") if s.strip()]
    strats = [s for s in strategies.split(",") if s.strip()]
    hits = rag_search(
        q,
        symbols=syms,
        strategies=strats,
        top_k=top_k,
        total_chars=800,
        mode=mode or "auto",
        # Memory partition (P1-4): retrieval is scoped to the caller's own
        # learnings plus shared and heritage ones. Anonymous stays unscoped, and
        # every pre-partition record reads as legacy, so this changes nothing until
        # records actually carry a bucket.
        owner=current_owner(request),
    )
    if explain:
        return {
            "hits": [
                {"text": h.get("text", ""), "source": h.get("source", "?"),
                 "score": h.get("score", 0.0), "why": h.get("why", [])}
                for h in hits
            ],
        }
    return {
        "query": q,
        "results": hits,
    }


@router.get("/agent/rag/search")
def api_agent_rag_search(q: str = "", symbols: str = "", top_k: int = Query(8, ge=1, le=20)):
    """Leased web-search proxy (P1-3): Tavily → Exa → local keyless fallback.

    No key required; absence of keys is not an error — the local
    `news.web_search` path serves keyless and the endpoint never 500s.
    Returns `{query, results:[{title, url, snippet, provider}]}`."""
    from ...agent.vault_proxy import rerank, vault_search

    syms = [s for s in symbols.split(",") if s.strip()]
    try:
        docs = vault_search(q, top_k=top_k, symbols=syms)
        docs = rerank(q, docs, top_k=top_k)
    except Exception:  # noqa: BLE001 — vault must never 500
        docs = []
    return {"query": q, "results": docs}


@router.post("/agent/rag/vault")
def api_agent_rag_vault(payload: dict):
    """Leased web-search proxy (P1-3, POST form): same providers as
    `GET /api/agent/rag/search`. Body `{query, top_k=8, symbols=[]}`.
    No key required; never 500s."""
    from ...agent.vault_proxy import rerank, vault_search

    body = payload if isinstance(payload, dict) else {}
    query = str(body.get("query") or body.get("q") or "")
    try:
        top_k = max(1, min(20, int(body.get("top_k") or 8)))
    except (TypeError, ValueError):
        top_k = 8
    raw_syms = body.get("symbols") or []
    if isinstance(raw_syms, str):
        raw_syms = [s for s in raw_syms.split(",")]
    syms = [str(s).strip() for s in (raw_syms or []) if str(s).strip()]
    try:
        docs = vault_search(query, top_k=top_k, symbols=syms)
        docs = rerank(query, docs, top_k=top_k)
    except Exception:  # noqa: BLE001 — vault must never 500
        docs = []
    return {"query": query, "results": docs}


@router.post("/agent/learnings")
def api_agent_learnings_add(payload: dict):
    """Add a learning to the knowledge base (#25)."""
    from ...agent.knowledge import knowledge_store

    try:
        item = knowledge_store().add(
            str(payload.get("text") or ""),
            symbols=payload.get("symbols") or [],
            strategies=payload.get("strategies") or [],
            # Optional memory partition (P1-4). Omitted means unbucketed, which
            # every reader treats as shared "legacy" heritage -- so creating a
            # learning stays shared unless a caller deliberately partitions it.
            scope=payload.get("scope") or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return item


@router.post("/agent/learnings/teach")
def api_agent_learnings_teach(payload: dict, request: Request):
    """Teach button lane (P0-1): human-initiated correction as a tagged learning."""
    from fastapi.responses import JSONResponse

    from ...agent.knowledge import ALLOWED_TAGS, knowledge_store
    from ...core.accounts import COOKIE_NAME, SESSIONS
    from ...core.config import load_settings
    from ...core.io_utils import atomic_write_json

    # kill switch
    if not load_settings().teach_enabled:
        return JSONResponse(status_code=503, content={"detail": "Teach lane disabled (AXIOM_TEACH_ENABLED=0)"})

    text = str(payload.get("text") or "").strip()
    if len(text) < 10:
        raise HTTPException(status_code=400, detail="text must be at least 10 characters")
    if len(text) > 1000:
        # will be truncated by store but enforce upper bound validation
        text = text[:1000]
    # tags validation
    tags = payload.get("tags")
    if tags is not None:
        if not isinstance(tags, list):
            raise HTTPException(status_code=400, detail="tags must be a list")
        # validate each tag
        for t in tags:
            tl = str(t).strip().lower()
            if tl not in ALLOWED_TAGS:
                raise HTTPException(status_code=400, detail=f"Unknown tag: {tl!r}. Allowed: {sorted(ALLOWED_TAGS)}")
    # severity validation
    severity = str(payload.get("severity") or "med").strip().lower()
    if severity not in {"low", "med", "high"}:
        raise HTTPException(status_code=400, detail=f"Unknown severity: {severity!r}")

    symbols = payload.get("symbols") or []
    strategies = payload.get("strategies") or []
    source_session = str(payload.get("source_session") or payload.get("sourceSession") or "").strip()
    file_benchmark = bool(payload.get("file_benchmark") or payload.get("fileBenchmark") or False)

    # normalize symbols/strategies to list[str]
    if isinstance(symbols, str):
        symbols = [s.strip() for s in symbols.split(",") if s.strip()]
    if isinstance(strategies, str):
        strategies = [s.strip() for s in strategies.split(",") if s.strip()]
    symbols = [str(s).strip() for s in symbols if str(s).strip()]
    strategies = [str(s).strip() for s in strategies if str(s).strip()]

    # owner resolution
    owner = "legacy"
    try:
        if load_settings().auth_enabled:
            username = SESSIONS.validate(request.cookies.get(COOKIE_NAME) or "")
            owner = username.lower() if username else "global"
        else:
            owner = "global"
    except Exception:  # noqa: BLE001
        owner = "global"

    # 1h anti-spam dedup: same text + same source_session within 1h
    try:
        ks = knowledge_store()
        now = time.time()
        for existing in ks._load():
            if existing.get("text", "")[:1000] == text[:1000] and str(existing.get("source_session") or "") == source_session:
                if abs(float(existing.get("ts", 0)) - now) < 3600:
                    return JSONResponse(
                        status_code=429,
                        content={"detail": "Duplicate teach within 1h", "id": existing.get("id"), "entry": existing},
                    )
    except Exception:  # noqa: BLE001
        pass

    # create teach entry
    try:
        ks = knowledge_store()
        entry = ks.add(
            text,
            symbols=symbols,
            strategies=strategies,
            source_session=source_session,
            kind="teach",
            tags=tags,
            origin="teach",
            severity=severity,
            owner=owner,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # file_benchmark sidecar
    if file_benchmark:
        try:
            # build snapshot
            session_snapshot = {}
            if source_session:
                try:
                    from ...main import agent_store as _agent_store

                    sess = _agent_store.get(source_session)
                    if sess is not None:
                        brief = sess.get("brief") or {}
                        plan_ids = sess.get("plan_id")
                        # plan_store list?
                        session_snapshot = {"brief": brief, "plan_ids": plan_ids}
                except Exception:  # noqa: BLE001
                    session_snapshot = {"brief": {}, "plan_ids": None}
            reporter = owner
            candidate = {
                "id": entry.get("id"),
                "ts": entry.get("ts"),
                "text": entry.get("text"),
                "symbols": entry.get("symbols"),
                "strategies": entry.get("strategies"),
                "tags": entry.get("tags"),
                "source_session": source_session,
                "reporter": reporter,
                "session_snapshot": session_snapshot,
            }
            # Overridable, because this path is derived from the module location:
            # without a seam, any test exercising the teach endpoint with
            # file_benchmark wrote candidate files into the real runtime tree.
            override = (os.getenv("AXIOM_BENCHMARK_DIR") or "").strip()
            cand_dir = (
                Path(override)
                if override
                else Path(__file__).resolve().parent.parent.parent.parent
                / "data_cache"
                / "agent"
                / "benchmark_candidates"
            )
            cand_dir.mkdir(parents=True, exist_ok=True)
            cand_path = cand_dir / f"{entry.get('id')}.json"
            atomic_write_json(cand_path, candidate, indent=2)
        except Exception:  # noqa: BLE001
            # benchmark write is best-effort; don't fail the teach
            pass

    return {"ok": True, "id": entry.get("id"), "entry": entry}


@router.post("/agent/learnings/{lid}/promote")
def api_agent_learnings_promote(lid: str, request: Request, payload: dict | None = None):
    """Promote a learning into the shared `global` bucket (P1-4).

    Body `{reason?}`. A caller may promote a record they own, a shared one, or
    any record when they are an admin; with auth off anyone may (local curation).
    Responds `{ok, id, owner: "global"}`; 404 when the id does not exist, 403 when
    the guard refuses. This is the counterpart of partitioning a record on the way
    in -- without it a bucket would be a one-way door.
    """
    from ...agent.knowledge import knowledge_store
    from ...core.accounts import USERS, is_admin

    actor = current_owner(request)
    try:
        item = knowledge_store().promote(
            lid,
            actor=actor,
            # main's is_admin() takes the user ROW; the branch's took a username.
            is_admin=is_admin(USERS.get(actor)) if actor else False,
            reason=str((payload or {}).get("reason") or ""),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Learning not found.") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"ok": True, "id": item["id"], "owner": "global"}


@router.delete("/agent/learnings/{lid}")
def api_agent_learnings_delete(lid: str, request: Request):
    """Delete a knowledge-base learning by id; 404 if not found.

    With auth on this is guarded by the memory partition (P1-4): a caller may only
    delete a record in their own bucket unless they are an admin, so one member
    cannot remove another's learning (or the shared heritage) -- 403 when refused.
    """
    from ...agent.knowledge import knowledge_store
    from ...core.accounts import USERS, is_admin

    actor = current_owner(request)
    try:
        deleted = knowledge_store().delete(
            lid, actor=actor, is_admin=is_admin(USERS.get(actor)) if actor else False
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Learning not found.")
    return {"ok": True}


@router.post("/agent/sessions/{sid}/share")
def api_agent_share(sid: str):
    """Create a shareable read-only link for a finished session (#32)."""
    from ...agent.shares import share_store
    from ...main import agent_store

    session = agent_store.get(sid)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    report = session.get("report") or ""
    if not report.strip():
        raise HTTPException(status_code=400, detail="Session has no report to share.")

    b = session.get("brief", {})
    share = share_store().create(
        title=b.get("title", "Research report"),
        report=report,
        critique=session.get("critique"),
        provider=session.get("provider", ""),
    )
    return {"id": share["id"], "share_id": share["id"]}


@router.get("/agent/market-context")
def api_market_context():
    """Pre-open market snapshot for morning briefs (#42)."""
    from ...agent.morning import market_context
    from ...main import cache
    try:
        syms = list(cache.cached_symbols())
    except Exception:  # noqa: BLE001 — a CIFS/disk hiccup must not 500 the page
        syms = []
    return market_context(syms)


def _brief_symbols(watchlist: list | None, limit: int = 20) -> list[str]:
    """The symbols a brief should actually research.

    ``cache.cached_symbols()[:12]`` was the first twelve parquet files in *filesystem glob
    order* — effectively alphabetical — so the "universe" was arbitrary rather than chosen.
    Prefer the caller's watchlist, then the catalog's core tier, then the cache.
    """
    if watchlist:
        return [str(s).strip().upper() for s in watchlist if str(s).strip()][:limit]
    try:
        from ...universe import by_tier

        core = by_tier("core")
        if core:
            return core[:limit]
    except Exception:  # noqa: BLE001 — a missing catalog must not break a brief
        pass
    try:
        from ...main import cache

        return list(cache.cached_symbols())[:limit]
    except Exception:  # noqa: BLE001
        return []


def _snapshot_json(ctx: dict, limit: int = 12000) -> str:
    """Serialise the market snapshot **without ever emitting invalid JSON**.

    ``json.dumps(ctx)[:6000]`` cut mid-token, so the model was handed a corrupted snapshot
    exactly when the context was richest. Drop whole low-value sections until it fits, and
    fall back to a valid, explicit truncation marker rather than a broken string.
    """
    try:
        text = json.dumps(ctx, default=str)
    except Exception:  # noqa: BLE001
        return "{}"
    if len(text) <= limit:
        return text
    shrunk = dict(ctx)
    for key in ("news", "economy_model", "movers", "crypto", "sectors", "bonds", "commodities"):
        shrunk.pop(key, None)
        try:
            text = json.dumps(shrunk, default=str)
        except Exception:  # noqa: BLE001
            continue
        if len(text) <= limit:
            return json.dumps({**shrunk, "_note": "some sections were dropped to fit the prompt"})
    return json.dumps(
        {
            "_truncated": True,
            "_keys": sorted(str(k) for k in ctx.keys()),
            "_note": "the snapshot was too large for one prompt; rebuild it with a narrower watchlist",
        }
    )


def _render(template_id: str, **variables) -> str:
    """Render a brief prompt through the registry (feature #93).

    Falls back to the shipped constant via ``active_body``, so a brief can never
    fail because of a prompt-registry problem.
    """
    from ...agent.morning import CRYPTO_BRIEF, EVENING_BRIEF, MORNING_BRIEF, WEEKLY_BRIEF
    from ...agent.prompts import active_body

    fallbacks = {
        "brief.morning": MORNING_BRIEF,
        "brief.evening": EVENING_BRIEF,
        "brief.weekly": WEEKLY_BRIEF,
        "brief.crypto": CRYPTO_BRIEF,
    }
    return active_body(template_id, fallback=fallbacks.get(template_id, ""), **variables)


def _morning_reference(store, owner: str, now: datetime) -> tuple[str, str]:
    from ...core.accounts import normalize_owner

    for row in store.list(owner=owner or "", kind="morning", status="done", limit=25):
        created = datetime.fromtimestamp(row["created_at"], tz=now.tzinfo)
        if created.date() != now.date() or created.hour >= 12 or created > now:
            continue
        session = store.get(row["id"]) or {}
        if normalize_owner(session.get("owner_user")) != normalize_owner(owner):
            continue
        report = re.split(r"(?im)^\s*#{1,6}\s*TRADE PLAN\b", session.get("report") or "", maxsplit=1)[0].strip()
        if report:
            return row["id"], report[:4500]
    return "", ""


def _start_market_brief(
    payload: dict,
    *,
    kind: str,
    title_prefix: str,
    objective: str,
    template_id: str,
    owner: str = "",
) -> dict:
    from ...agent.morning import market_context
    from ...data.market_hours import EASTERN
    from ...main import _start_session, agent_store, cache

    editorial = False
    watchlist = payload.get("watchlist") or []
    syms = _brief_symbols(watchlist)
    try:
        from ...data import market_hours as _mh
        from ...main import fetcher as _fetcher

        _stale = [s for s in syms if _mh.should_refresh_daily(cache.last_fetch(s), cache.last_bar_date(s))]
        if _stale:
            _fetcher.update_all(_stale, force=False)
    except Exception:  # noqa: BLE001
        pass
    ctx = market_context(syms)
    snapshot = _snapshot_json(ctx)
    if not editorial:
        try:
            from ...agent.morning import enrich_snapshot

            snapshot = enrich_snapshot(snapshot, symbols=syms)
        except Exception:
            pass
        try:
            from ...agent.morning import portfolio_block

            if book := portfolio_block():
                snapshot = snapshot + "\n\n" + book
        except Exception:  # noqa: BLE001
            pass
    now = datetime.now(EASTERN)
    today = now.date().isoformat()
    if editorial:
        objective = ("Prepare an editorial opening brief on market conditions and the next observable catalysts."
                     if kind == "morning" else "Prepare an editorial closing brief on confirmed moves and unresolved scenarios.")
        context = f"## Market leads for {today}\n{snapshot}"
    else:
        context = _render(template_id, today=today, snapshot=snapshot,
                          economy_block=(ctx.get("economy_model") or {}).get("markdown", "(unavailable)"))
    morning_link: dict = {}
    if kind == "evening":
        morning_id, morning_report = _morning_reference(agent_store, owner, now)
        if morning_id:
            morning_link = {"morning_session_id": morning_id}
            context += ("\n\n## Morning scenarios for review\n"
                        "Use the morning report below as historical context. Compare its stated scenarios against "
                        "verified closing observations. Acknowledge unresolved scenarios.\n\n" + morning_report)
        else:
            context += "\n\nNo completed morning brief is available for this session. Avoid reconstructing morning scenarios."
    brief = {
        "title": f"{title_prefix} — {today}",
        "objective": objective,
        "kind": kind,
        "editorial_draft": editorial,
        "symbols": syms,
        "strategies": payload.get("strategies") or ["sma_cross", "rsi", "macd"],
        "context": context,
        **morning_link,
        "schedule": {
            "enabled": bool(payload.get("schedule_enabled", False)),
            "every_hours": float(payload.get("schedule_hours", 24) or 24),
        },
    }
    sid = agent_store.create(brief, owner=owner or None)
    if payload.get("run", True):
        _start_session(sid)
    return agent_store.get_summary(sid)


@router.post("/agent/morning-brief")
def api_morning_brief(payload: dict, request: Request = None):
    """Create + run a morning brief session (#42): market context injected,
    report ends with a structured ## TRADE PLAN block (#43)."""
    spec = {
        "kind": "morning",
        "title_prefix": "Morning Brief",
        "objective": "Pre-market briefing: recap, what's in play today, and 1-3 actionable trade ideas.",
        "template_id": "brief.morning",
    }
    from ...core.accounts import current_owner

    owner = current_owner(request) if request is not None else str(payload.get("owner_user") or "")
    return _start_market_brief(payload, owner=owner or "", **spec)


@router.post("/agent/evening-brief")
def api_evening_brief(payload: dict | None = None, request: Request = None):
    """Create + run an evening market-close brief session ('The Closing Tape')."""
    spec = {
        "kind": "evening",
        "title_prefix": "Evening Brief",
        "objective": "Market-close recap: session tape, sector rotation, catalysts, and tomorrow's watchlist.",
        "template_id": "brief.evening",
    }
    from ...core.accounts import current_owner

    payload = payload or {}
    owner = current_owner(request) if request is not None else str(payload.get("owner_user") or "")
    return _start_market_brief(payload, owner=owner or "", **spec)


@router.post("/agent/desk-run")
def api_agent_desk_run(payload: dict, request: Request = None):  # type: ignore[assignment]
    """Run the DAILY DESK RUN: exit verdicts + 0-3 new ideas from the deterministic funnel.

    This is the swing-trading deliverable (plan P2-4). Unlike the morning brief it is handed
    the owner's policy, the ledger book, the monitor's flags and a bounded candidate list, and
    it is explicitly allowed to return no ideas. Body: `{run?, watchlist?, owner_user?}`.

    Owner-scoped: a member's desk run reads their policy and book, not the admin's. The
    scheduler calls this handler as a plain function (no HTTP request), so `request` is optional
    and the job's owner travels in `payload["owner_user"]`.
    """
    from ...agent.desk import build_desk_brief
    from ...core.accounts import current_owner
    from ...main import _start_session, agent_store, cache
    from ...portfolio.context import broker_context, earnings_map, option_dte_map, resolve_mode

    if request is not None:
        owner = current_owner(request) or ""
    else:
        owner = str(payload.get("owner_user") or "")
    watchlist = [str(s).upper().strip() for s in (payload.get("watchlist") or []) if str(s).strip()]

    # 1. policy + book (the configured mode, not a hard-wired paper account)
    from ...portfolio import ledger as ledger_mod
    from ...portfolio.allocation import snapshot as alloc_snapshot
    from ...portfolio.policy import describe, load as load_policy
    from ...portfolio.sync import reconcile_report, sync_alpaca

    policy = load_policy(owner)
    mode = resolve_mode(policy)
    ledger = ledger_mod.ledger_store()

    # 2. sync first (the plan's step 1). Guarded: a broker failure must not stop the brief, and
    # it leaves stop_symbols as None ("unknown"), not empty ("nothing has a stop").
    ctx = broker_context(mode)
    sync_summary = {}
    if ctx.get("configured"):
        try:
            sync_summary = sync_alpaca(ctx["client"], ledger, account_mode=mode, owner_user=owner)
        except Exception as exc:  # noqa: BLE001
            sync_summary = {"error": str(exc)}
    book_rows = [
        r
        for r in ledger.list(owner=owner or None, limit=500)
        if str(r.get("account_mode") or "paper") == mode
        and str(r.get("status")) in ("open", "pending", "closing")
    ]
    rows = [r for r in book_rows if r.get("tradable", True) and r.get("status") == "open"]
    equity = ctx.get("equity")
    stop_symbols = ctx.get("stop_symbols")  # set | None

    # 3. monitor, with the facts it needs
    from ...portfolio.monitor import evaluate as monitor_eval

    quotes: dict[str, float] = {}
    syms = sorted({str(r.get("symbol")) for r in rows if r.get("symbol")})
    try:
        from ...data.fetcher import get_quotes

        for q in get_quotes(syms) or []:
            if q.get("price"):
                quotes[str(q["symbol"]).upper()] = float(q["price"])
    except Exception:  # noqa: BLE001
        quotes = {}
    if ctx.get("client") is not None:
        try:
            from ...portfolio.context import option_quote_map

            quotes.update(option_quote_map(ctx["client"], syms))
        except Exception:  # noqa: BLE001
            pass
    flags = monitor_eval(
        rows,
        quotes=quotes,
        policy=policy,
        stop_symbols=stop_symbols,
        earnings_in_days=earnings_map(syms),
        option_dte=option_dte_map(syms),
    )

    # 4. funnel over the cached universe (bounded, cached — no network fetch here)
    from ...engine.funnel import build as build_funnel
    from ...portfolio.setups import describe as setups_describe
    from ...portfolio.setups import scorecard as setup_scorecard

    setup_stats = setup_scorecard(ledger, owner=owner)

    series_map: dict = {}
    universe = watchlist or []
    if not universe:
        try:
            from ...swing_universe import desk_symbols

            universe = desk_symbols()
        except Exception:  # noqa: BLE001
            from ...universe import by_tier

            universe = by_tier("core")[:60]
    for sym in universe:
        try:
            df = cache.load(sym)
        except Exception:  # noqa: BLE001
            df = None
        if df is not None and len(df):
            series_map[sym] = df
    if "SPY" not in series_map:
        try:
            spy_df = cache.load("SPY")
            if spy_df is not None and len(spy_df):
                series_map["SPY"] = spy_df
        except Exception:  # noqa: BLE001
            pass
    if "^VIX" not in series_map:
        try:
            vix_df = cache.load("^VIX")
            if vix_df is not None and len(vix_df):
                series_map["^VIX"] = vix_df
        except Exception:  # noqa: BLE001
            pass
    try:
        from ...data.market_hours import latest_completed_session_date

        fresh_after = latest_completed_session_date().isoformat()
    except Exception:  # noqa: BLE001
        fresh_after = None
    from ...engine.setup_stats import digest as measured_digest
    from ...engine.setup_stats import load as load_measured
    from ...engine.funnel import load_tradable
    from ...execution.oms import trades_this_week
    from ...portfolio.nav import nav_for_sizing

    measured = load_measured()
    combined_stats = dict(setup_stats)
    combined_stats["muted"] = measured.get("muted") or []
    combined_stats["measured"] = measured_digest(measured).get("by_setup") or {}
    nav = nav_for_sizing(book_rows, account_equity=float(equity) if equity else None, policy=policy)
    nav_snapshot = nav["snapshot"]
    resolved_fx = float(nav_snapshot.get("fx_cad_usd") or 1.0)
    pre_snap = alloc_snapshot(
        book_rows,
        equity=float(nav["risk_nav"] or 0.0) or None,
        policy=policy,
        trades_this_week=trades_this_week(ledger, owner, policy),
        fx_cad_usd=resolved_fx,
    )
    funnel = build_funnel(
        series_map,
        policy=policy,
        held={r.get("symbol") for r in rows},
        setup_stats=combined_stats,
        fresh_after=fresh_after,
        earnings_in_days=earnings_map(sorted(series_map.keys())),
        held_rows=rows,
        bucket_pct={k: v.get("pct") for k, v in (pre_snap.get("buckets") or {}).items()},
        tradable=load_tradable(),
    )
    # 5. stance + pace: today's expression of the policy, and how much of the week is spent
    from ...portfolio import planner as planner_mod
    from ...portfolio import stance as stance_mod

    days_left = max(1, 5 - date.today().weekday())
    stance_res = stance_mod.evaluate(
        owner=owner,
        regime=(funnel.get("regime") or {}).get("label", "unknown"),
        opportunity_count=int(funnel.get("count") or 0),
        advance=True,
    )
    pace = planner_mod.plan(
        funnel.get("candidates") or [],
        used=trades_this_week(ledger, owner, policy),
        limit=int((policy.get("cadence") or {}).get("max_trades_per_week", 10)),
        days_left=days_left,
        base_bar=float((policy.get("cadence") or {}).get("planner", {}).get("base_bar_r", 0.2)),
        setup_stats=setup_stats,
        enabled=bool(((policy.get("cadence") or {}).get("planner") or {}).get("enabled", True)),
    )
    shortlist = pace.get("shortlist") or []

    # 6. assemble and start
    snap = alloc_snapshot(
        book_rows,
        equity=float(nav["risk_nav"] or 0.0) or None,
        policy=stance_mod.apply_to_policy(policy, owner),
        trades_this_week=pace.get("used", 0),
        fx_cad_usd=resolved_fx,
    )
    brief = build_desk_brief(
        policy_block=describe(policy),
        rows=rows,
        flags=flags.get("flags") or [],
        candidates=shortlist,
        snapshot=snap,
        regime=funnel.get("regime"),
        setup_block=setups_describe(setup_stats),
        data_date=_data_date(rows, series_map),
        stance_block=stance_mod.describe(stance_res),
        planner_block=planner_mod.describe(pace),
    )
    brief["candidate_symbols"] = [str(c.get("symbol")) for c in shortlist if c.get("symbol")]
    screen_fields = (
        "setup_type", "bar_date", "rank", "rr", "invalidation", "features",
        "dollar_volume_20d_estimate", "earnings_in_days", "expectancy_source",
    )
    brief["screen_evidence"] = {
        c["symbol"]: {**{k: c.get(k) for k in screen_fields}, "regime": (funnel.get("regime") or {}).get("label")}
        for c in shortlist if c.get("symbol")
    }
    brief["mode"] = mode
    # The post-processor reads owner/candidates from the brief to enforce the desk guards.
    brief["owner_user"] = owner
    sid = agent_store.create(brief, owner=owner or None)
    if payload.get("run", True):
        _start_session(sid)
    summary = agent_store.get_summary(sid)
    summary["funnel"] = {
        "candidates": funnel.get("count"),
        "by_setup": funnel.get("by_setup"),
        "regime": (funnel.get("regime") or {}).get("label"),
    }
    summary["monitor"] = {"critical": flags.get("critical"), "flags": len(flags.get("flags") or [])}
    summary["stance"] = stance_res
    summary["pace"] = {k: pace.get(k) for k in ("used", "limit", "remaining", "per_day", "bar_r")}
    summary["planner"] = {"shortlist": len(shortlist), "cut": len(pace.get("cut") or [])}
    summary["reconcile"] = reconcile_report(sync_summary) if sync_summary else "broker not configured"
    summary["mode"] = mode
    summary["nav"] = {key: nav_snapshot[key] for key in ("household_nav", "tradable_equity", "stale_marks")}
    summary["data_date"] = _data_date(rows, series_map)
    return summary


@router.post("/agent/stock-research")
def api_stock_research(payload: dict, request: Request = None):  # type: ignore[assignment]
    """Create + run a focused stock/event research session (kind `stock`).

    Body `{symbol, question?, run?}`. The handler pre-fetches the live quote, today's technicals
    (including the labelled partial bar), company news and the earnings calendar, then hands the
    model the full evidence protocol. The report appears on Research and a 0-1 idea plan can be
    published to Plans. The scheduler can call this as a plain function (no request).
    """
    from ...agent.stock import build_stock_brief
    from ...core.accounts import current_owner
    from ...main import _start_session, agent_store
    from ...portfolio.context import resolve_mode
    from ...portfolio.policy import load as load_policy

    symbol = str(payload.get("symbol") or "").strip().upper()
    if not symbol:
        raise HTTPException(status_code=400, detail="A 'symbol' is required for stock research.")
    if request is not None:
        owner = current_owner(request) or ""
    else:
        owner = str(payload.get("owner_user") or "")
    question = str(payload.get("question") or "").strip()
    mode = resolve_mode(load_policy(owner))
    brief = build_stock_brief(symbol, question, owner=owner, mode=mode)
    sid = agent_store.create(brief, owner=owner or None)
    if payload.get("run", True):
        _start_session(sid)
    return agent_store.get_summary(sid)


def _data_date(rows: list[dict], series_map: dict) -> str:
    """The newest bar date the funnel actually saw, so the brief can state it (Q1-5)."""
    newest = ""
    for df in (series_map or {}).values():
        try:
            last = df.index.max()
            stamp = str(last)[:10]
            if stamp > newest:
                newest = stamp
        except Exception:  # noqa: BLE001
            continue
    return newest


@router.post("/agent/portfolio-review")
def api_agent_portfolio_review(payload: dict):
    """Run (or schedule) the DAILY PORTFOLIO REVIEW agent.

    Reviews the last few days of research against the current PAPER portfolio
    and decides what to keep, close, buy or trim — ending in a ## TRADE PLAN
    that can be executed on paper. Optionally schedules itself to re-run daily.
    """
    from datetime import timedelta

    from ...agent.morning import portfolio_review_brief
    from ...data.alpaca import AlpacaError
    from ...main import _start_session, agent_store

    lookback_days = int(payload.get("lookback_days", 3))
    from ...agent.tools._base import _policy_client

    client, _mode = _policy_client()
    positions = []
    account = {}
    config_note = ""
    if client.configured:
        try:
            positions = client.positions()
            account = client.account()
        except AlpacaError as exc:
            config_note = f" (Alpaca fetch failed: {exc})"
    else:
        config_note = " (Alpaca not configured — the agent will see no positions)"

    # last N days of plans (with their parsed trade ideas)
    from ...agent.plan import plan_store

    plans = plan_store().list(limit=50)
    cutoff = (date.today() - timedelta(days=lookback_days)).isoformat()
    recent = []
    for p in plans:
        if p.get("date", "") < cutoff:
            continue
        d = plan_store().get(p["id"])
        recent.append(
            {
                "date": p.get("date"),
                "title": p.get("title"),
                "trade_plan": (d or {}).get("trade_plan", []) if d else [],
            }
        )
        if len(recent) >= 8:
            break

    review = portfolio_review_brief(recent, positions, account, today=date.today().isoformat())
    brief = {
        "title": review["title"],
        "objective": review["objective"],
        "symbols": sorted({p.get("symbol") for p in positions if p.get("symbol")} | {i.get("symbol") for pl in recent for i in (pl.get("trade_plan") or []) if i.get("symbol")}),
        "strategies": [],
        "context": review["context"] + config_note,
        "kind": "portfolio_review",
        "schedule": {
            "enabled": bool(payload.get("schedule_enabled", False)),
            "every_hours": float(payload.get("schedule_hours", 24) or 24),
        },
    }
    sid = agent_store.create(brief)
    if payload.get("run", True):
        _start_session(sid)
    return agent_store.get_summary(sid)


@router.post("/agent/weekly-brief")
def api_weekly_brief(payload: dict, request: Request = None):
    """Weekly research brief (added overnight): market recap + this week's
    outlook + 1-3 trades. Same pipeline as the morning brief but framed weekly."""
    from ...agent.morning import market_context
    from ...core.accounts import current_owner
    from ...data.market_hours import EASTERN
    from ...main import _start_session, agent_store, cache

    owner = current_owner(request) if request is not None else str(payload.get("owner_user") or "")
    editorial = False
    today = datetime.now(EASTERN).date().isoformat()
    watchlist = payload.get("watchlist") or []
    syms = _brief_symbols(watchlist)
    # Same stale-data guard as morning brief: refresh daily bars for the
    # watchlist before building the snapshot so weekly change_5d is fresh.
    # Without this the weekly recap can be 2+ weeks stale (e.g. end=2026-08-07
    # on 2026-08-24) and the agent is forced to infer weekly moves from news.
    try:
        from ...data import market_hours as _mh
        from ...main import fetcher as _fetcher

        _stale = [s for s in syms if _mh.should_refresh_daily(cache.last_fetch(s), cache.last_bar_date(s))]
        if _stale:
            _fetcher.update_all(_stale, force=False)
    except Exception:  # noqa: BLE001
        pass
    ctx = market_context(syms)
    snapshot = _snapshot_json(ctx)
    # The weekly body comes from the prompt registry (feature #93). It used to be a
    # second, inline copy of `WEEKLY_BRIEF` right here — which meant editing the
    # weekly prompt in Prompt Studio would silently NOT affect this endpoint. The
    # registry is now the single source, and the template constant stays as the
    # accessor's fallback.
    template = f"## Market leads for {today}\n{snapshot}" if editorial else _render(
        "brief.weekly", today=today, snapshot=snapshot,
        economy_block=(ctx.get("economy_model") or {}).get("markdown", "(unavailable)"),
    )
    # Wave 2: debate scorecard — make the weekly brief outcome-aware about its
    # own past bull/bear calls. Guarded + additive; brace-free so .format below
    # stays safe.
    try:
        from ...agent.knowledge import EpisodeStore

        stats_store = None if editorial else EpisodeStore()
        if stats_store is not None and (st := stats_store.stats(days=90)).get("n"):
            scorecard = (
                "## Debate scorecard (last 90 days)\n"
                "{hits} hits / {misses} misses "
                "(hit rate {rate}%) over {n} calls. "
                "Weigh your own past accuracy when arguing each side.\n".format(
                    hits=st.get("hits"),
                    misses=st.get("misses"),
                    rate=round((st.get("hit_rate") or 0) * 100),
                    n=st.get("n"),
                )
            )
            template = template + scorecard
            # Per-role accuracy (per-agent episodic memory): each debate
            # persona gets its own track record line. Brace-free text only.
            try:
                by_role = stats_store.stats_by_role(days=90)
                role_sents = []
                for label, role_key in (("Bull-side", "bull"), ("Bear-side", "bear")):
                    rs = by_role.get(role_key) or {}
                    rn = int(rs.get("n") or 0)
                    if rn > 0:
                        rate = round(float(rs.get("hit_rate") or 0.0) * 100)
                        role_sents.append(
                            "{label} accuracy: {rate}% ({hits}/{n}).".format(
                                label=label, rate=rate, hits=rs.get("hits"), n=rn
                            )
                        )
                if role_sents:
                    template = template + "\n".join(role_sents) + "\n"
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    brief = {
        "title": f"Weekly Research Brief — {today}",
        "objective": ("Prepare an editorial weekly recap of the market and the coming week's observable catalysts."
                      if editorial else "Weekly market recap, coming-week outlook, and 1-3 validated trade ideas."),
        "kind": "weekly",
        "editorial_draft": editorial,
        "symbols": syms,
        "strategies": payload.get("strategies") or ["sma_cross", "ema_cross", "rsi", "macd"],
        "context": template,
        "schedule": {"enabled": bool(payload.get("schedule_enabled", False)),
                     "every_hours": float(payload.get("schedule_hours", 168) or 168)},
    }
    sid = agent_store.create(brief, owner=owner or None)
    if payload.get("run", True):
        _start_session(sid)
    return agent_store.get_summary(sid)


@router.post("/agent/crypto-brief")
def api_agent_crypto_brief(payload: dict):
    """Create + run a DAILY CRYPTO BRIEF session: live TOP-N crypto market
    summary injected as context (breadth, BTC/ETH, movers), report ends with a
    structured ## TRADE PLAN block. Body overrides: {run, top (5..50),
    symbols, schedule_enabled, schedule_hours}."""
    from ...agent.morning import _crypto_summary_block, enrich_snapshot
    from ...main import _start_session, agent_store
    from ...modules.crypto.summary import top_crypto_symbols

    try:
        top = max(5, min(50, int(payload.get("top") or 20)))
    except (TypeError, ValueError):
        top = 20
    symbols = [str(s).strip().upper() for s in (payload.get("symbols") or []) if str(s).strip()]
    if not symbols:
        # Resolve the live TOP-N ranking at request time; falls back to the
        # static ranked universe inside top_crypto_symbols on any failure.
        symbols = top_crypto_symbols(top)

    # Live crypto snapshot + guarded memory blocks (same injection style the
    # morning brief uses for equities). Any failure degrades to a placeholder.
    snapshot = ""
    try:
        snapshot = _crypto_summary_block(symbols, top_n=top) or ""
    except Exception:  # noqa: BLE001
        snapshot = ""
    try:
        extra = enrich_snapshot(snapshot, symbols=list(symbols)[:12])
        if extra and extra.strip():
            snapshot = extra
    except Exception:  # noqa: BLE001
        pass
    brief = {
        "title": str(payload.get("title") or "Daily Crypto Brief"),
        "objective": (
            "Daily crypto briefing: TOP-20 market structure recap "
            "(BTC/ETH leadership, dominance, breadth), per-coin validation, "
            "and 0-3 spot-style trade ideas."
        ),
        "kind": "crypto",
        "symbols": list(symbols)[:top],
        "strategies": payload.get("strategies") or ["ema_cross", "rsi", "macd"],
        "context": _render(
            "brief.crypto",
            today=date.today().isoformat(),
            symbols=", ".join(list(symbols)[:50]) or "(unresolved)",
            snapshot=snapshot or "(crypto market summary unavailable)",
        ),
        "schedule": {"enabled": bool(payload.get("schedule_enabled", False)),
                     "every_hours": float(payload.get("schedule_hours", 24) or 24)},
    }
    sid = agent_store.create(brief)
    if payload.get("run", True):
        _start_session(sid)
    return agent_store.get_summary(sid)


@router.get("/agent/sessions")
def api_agent_sessions(
    request: Request,
    limit: int = Query(200, ge=1, le=1000),
    status: str = "",
    kind: str = "",
):
    """List research sessions (newest first) as summaries, capped via
    `limit` (hard ceiling 1000 — ops hardening sweep).
    Each: {id, status, title, objective, symbols, strategies, runs,
    report_preview, plan_id, schedule, provider, kind, last_error,
    last_error_at, active_skills}.

    `status` and `kind` filter in SQL and accept a comma-separated set
    (`?status=error,failed`, `?kind=morning,weekly`). "Show me the morning briefs
    that failed" used to require opening every session to read its error event.

    Scoped to the caller's memory partition (P1-4): their own sessions plus the
    shared and pre-partition ones. Anonymous or auth-off callers see everything.
    Every session written before partitioning reads as `legacy`, so this has no
    visible effect until records are actually given a bucket."""
    from ...main import agent_store

    rows = agent_store.list(
        owner=current_owner(request),
        status=status or None,
        kind=kind or None,
    )
    return {"sessions": rows[:limit]}


@router.post("/agent/sessions/{sid}/run")
async def api_agent_run(sid: str):
    """Start (or restart) a research session run in the background.
    Returns the session summary; 409 if the session is already running."""
    from ...main import _start_session, agent_store

    if agent_store.get(sid) is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    if not _start_session(sid):
        raise HTTPException(status_code=409, detail="Session is already running.")
    return agent_store.get_summary(sid)


@router.post("/agent/sessions/{sid}/resume")
def api_agent_resume(sid: str):
    """Resume an interrupted (or failed) run, with its existing history.

    A run whose process died is `interrupted` after boot (P5) rather than a phantom
    `running`. Resuming restarts the agent on the same session: the ledger already holds
    the conversation, so it continues rather than begins. Only a stopped run can resume —
    a live one answers 409, which is what stops a double-spend.
    """
    from ...main import _start_session, agent_store

    doc = agent_store.get(sid)
    if doc is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    status = str(doc.get("status") or "")
    if status in ("running", "queued", "awaiting_approval"):
        raise HTTPException(status_code=409, detail="This run is already in flight.")
    if status not in ("interrupted", "error", "failed", "cancelled"):
        raise HTTPException(
            status_code=400,
            detail=f"Only a stopped run can be resumed; this one is '{status}'.",
        )
    if not _start_session(sid):
        raise HTTPException(status_code=409, detail="This run is already in flight.")
    return {"ok": True, "session_id": sid, "resumed": True}


@router.get("/agent/sessions/{sid}/trajectory")
def api_agent_trajectory(sid: str):
    """The run's trajectory: every step, joined to the tokens and cost of its round.

    The ledger records each LLM call with its `round` and token/cost totals; the runner
    stamps each step with the round that requested it. Joining them on that key answers
    "where did this run spend its money and time" without a new table or an estimate.
    """
    from ...agent.store import steps_with_ids
    from ...main import agent_store

    doc = agent_store.get(sid)
    if doc is None:
        raise HTTPException(status_code=404, detail="Session not found.")

    calls: list[dict] = []
    try:
        from ...audit.store import current_store

        calls = current_store().list_calls(session_id=sid, limit=1000)
    except Exception:  # noqa: BLE001 — a missing ledger must not 500 the trajectory
        calls = []

    rounds: dict[int, dict] = {}
    for call in calls:
        key = int(call.get("round") or 0)
        bucket = rounds.setdefault(
            key, {"round": key, "calls": 0, "tokens": 0, "cost_usd": 0.0, "models": []}
        )
        bucket["calls"] += 1
        bucket["tokens"] += int(call.get("tokens_total") or 0)
        bucket["cost_usd"] = round(
            float(bucket["cost_usd"]) + float(call.get("cost_usd") or 0), 6
        )
        model = str(call.get("model") or "")
        if model and model not in bucket["models"]:
            bucket["models"].append(model)

    steps: list[dict] = []
    for step in steps_with_ids(doc):
        rnd = int(step.get("round") or 0)
        bucket = rounds.get(rnd, {})
        steps.append(
            {
                "step_id": step.get("step_id", ""),
                "tool": step.get("tool", ""),
                "ok": bool(step.get("ok", True)),
                "duration_s": step.get("duration_s", 0),
                "round": rnd,
                "tokens": int(bucket.get("tokens") or 0),
                "cost_usd": float(bucket.get("cost_usd") or 0),
            }
        )
    total_tokens = sum(int(c.get("tokens_total") or 0) for c in calls)
    total_cost = round(sum(float(c.get("cost_usd") or 0) for c in calls), 6)
    return {
        "session_id": sid,
        "status": doc.get("status", ""),
        "steps": steps,
        "rounds": [rounds[k] for k in sorted(rounds)],
        "totals": {
            "calls": len(calls),
            "tokens": total_tokens,
            "cost_usd": total_cost,
            "steps": len(steps),
            "tool_seconds": round(
                sum(float(s.get("duration_s") or 0) for s in steps), 2
            ),
        },
    }


@router.post("/agent/sessions/{sid}/lint")
def api_agent_lint(sid: str):
    """Tool-grounded claim linter (#73): verify the session report's numbers
    against the tool results it actually observed."""
    from ...agent.claimlinter import lint_report
    from ...main import agent_store

    session = agent_store.get(sid)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    report = session.get("report") or ""
    if not report.strip():
        raise HTTPException(status_code=400, detail="Session has no report to lint.")
    return lint_report(report, session.get("steps") or [])


@router.get("/agent/sessions/{sid}")
def api_agent_get(sid: str):
    """Full session document (brief, report, events, steps, tool_calls,
    provenance, replay, critique, pending gates, trade_plan) with api_key
    values redacted. tool_calls/provenance (#24) pin every report number to a
    captured tool call."""
    from ...main import _redact_keys, agent_store

    session = agent_store.get(sid)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    return _redact_keys(session)


def _evidence_coverage_payload(trade_plan: list, trails: list, report: str) -> dict:
    """Shared helper for session + plan evidence endpoints (P0-5)."""
    try:
        from ...agent.morning import evidence_coverage

        cov = evidence_coverage(trade_plan or [], trails or [], report or "")
    except Exception:
        cov = {"trailed": [], "missing": [], "coverage_pct": 1.0, "check": "pass"}
    return cov


@router.get("/agent/sessions/{sid}/evidence")
def api_agent_session_evidence(sid: str):
    """Evidence trail for a research session (audit view, read-only): every
    tool step with its stable step_id, truncated args/result summaries and the
    source URLs it used; plus each trade-plan idea's idea_id and the steps that
    support it. Also returns structured coverage {trailed, missing, coverage_pct}
    and check pass|warn computed from trade_plan + evidence trails + inline refs.
    Old sessions without stamped ids get them derived from position; 404 if the
    session doesn't exist."""
    import time as _time

    from ...agent.morning import extract_evidence_trails
    from ...agent.store import annotate_ideas, steps_with_ids
    from ...main import _evidence_step, agent_store

    sess = agent_store.get(sid)
    if sess is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    steps = steps_with_ids(sess)
    ideas = []
    for i in annotate_ideas(sess.get("trade_plan") or [], sid, steps):
        ideas.append({
            "idea_id": i["idea_id"],
            "symbol": str(i.get("symbol") or ""),
            "side": str(i.get("side") or ""),
            "evidence": i.get("evidence") or [],
        })
    brief = sess.get("brief") or {}
    # P0-5 unified shape (§8.4.3): coverage from stored or recomputed trails
    report = sess.get("report") or ""
    trade_plan = sess.get("trade_plan") or []
    trails = sess.get("evidence_trails")
    if not isinstance(trails, list):
        try:
            trails = extract_evidence_trails(report) or []
        except Exception:
            trails = []
    cov = sess.get("evidence_coverage") if isinstance(sess.get("evidence_coverage"), dict) else _evidence_coverage_payload(trade_plan, trails, report)
    generated_at = _time.strftime("%Y-%m-%dT%H:%M:%S")
    return {
        "session_id": sid,
        "status": sess.get("status"),
        "title": brief.get("title", "") if isinstance(brief, dict) else "",
        "n_steps": len(steps),
        "steps": [_evidence_step(s) for s in steps],
        "ideas": ideas,
        # P0-5 unified fields (§8.4.3)
        "trade_plan": trade_plan,
        "trails": trails,
        "coverage": cov,
        "check": cov.get("check", "pass"),
        "generated_at": generated_at,
    }


class AgentApprovalRequest(BaseModel):
    action: str = Field(..., description="'approve' or 'reject'")


@router.post("/agent/sessions/{sid}/approve")
def api_agent_approve(sid: str, req: AgentApprovalRequest, request: Request):
    """Resolve a pending action: a HITL tool gate (#21) or a self-configuration proposal.

    A HITL gate releases the blocked tool call (the runner is polling for the verdict). A
    **proposal** (P3) is different: the change was never attempted, so approval *applies*
    it here — settings and plugin code wait for a human, while skills and jobs never enter
    this path at all. `config_set` additionally requires an admin, because it changes the
    instance rather than the session.
    """
    from ...main import _admin_gate, agent_store

    session = agent_store.get(sid)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    from ...core.accounts import auth_enabled, current_owner

    actor = current_owner(request)
    if auth_enabled() and actor and str(session.get("owner_user") or "") not in (actor, "global", "legacy", ""):
        raise HTTPException(status_code=403, detail="This session belongs to another user.")
    pending = session.get("pending") or {}
    if not pending:
        raise HTTPException(status_code=400, detail="No pending tool call for this session.")
    action = req.action.strip().lower()
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="action must be 'approve' or 'reject'.")

    if pending.get("kind") == "proposal":
        from ...agent import proposals

        # These appliers change the instance or write executable code, not the caller's data.
        admin_tools = {"config_set", "plugin_scaffold", "skill_delete", "skill_update", "skill_create"}
        if action == "approve" and pending.get("tool") in admin_tools:
            gate = _admin_gate(request)
            if gate is not None:
                return gate
        result = proposals.resolve(agent_store, sid, action)
        if not result.get("ok"):
            raise HTTPException(status_code=400, detail=str(result.get("error") or "refused"))
        return result

    verdict = "approved" if action == "approve" else "rejected"
    pending["_verdict"] = verdict
    agent_store.update(sid, pending=pending)
    agent_store.set_status(sid, "running")
    agent_store.append_event(
        sid,
        "gate",
        "`{name}` {verdict} by the user.".format(name=pending.get("name"), verdict=verdict),
    )
    return {"ok": True, "verdict": verdict}


@router.delete("/agent/sessions/{sid}")
def api_agent_delete(sid: str, request: Request):
    """Delete a research session by id; 404 if not found.

    Owner-scoped: a member may delete their own session, not another member's. Shared/heritage
    sessions need an admin, the same `can_manage` policy the knowledge store uses."""
    from ...core.accounts import USERS, auth_enabled, can_manage, is_admin
    from ...main import agent_store

    if auth_enabled():
        row = agent_store.get(sid)
        if row is None:
            raise HTTPException(status_code=404, detail="Session not found.")
        actor = current_owner(request)
        if not can_manage(row.get("owner_user"), actor, is_admin(USERS.get(actor))):
            raise HTTPException(status_code=403, detail="This session belongs to another user.")
    if not agent_store.delete(sid):
        raise HTTPException(status_code=404, detail="Session not found.")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Plan-as-Contract DAG executor (P1-1). Gated by AXIOM_DAG_ENABLED (default
# off): every route below returns 501 while the flag is off so the default
# verify gate never sees a behavior change.
# ---------------------------------------------------------------------------


def _require_dag():
    """Raise 501 unless the DAG executor flag is on (fresh env read)."""
    from ...core.config import load_settings

    if not load_settings().dag_enabled:
        raise HTTPException(status_code=501, detail="DAG executor is disabled (AXIOM_DAG_ENABLED=0).")


def _dag_scope(request: Request) -> str:
    """The caller's memory-partition bucket ("" when auth is deliberately off)."""
    try:
        from ...main import _current_scope

        return _current_scope(request)
    except Exception:  # noqa: BLE001 — scoping must not break the page
        return ""


def _dag_visible(doc: dict | None, request: Request) -> bool:
    from ...core.accounts import owner_visible

    return doc is not None and owner_visible(doc.get("owner_user"), _dag_scope(request))


@router.post("/agent/dag/plan")
def api_dag_plan(payload: dict, request: Request):
    """Compile a research brief into a Plan-as-Contract DAG (P1-1).

    Body {title, objective, symbols?, strategies?, context?} compiles via the
    planner LLM (mock provider yields the deterministic template chain); pass
    {tasks: [...]} to submit an explicit contract instead (validated by the
    schema gate, 400 on violation). Responds with the saved plan document
    (status draft); 501 while AXIOM_DAG_ENABLED=0."""
    from ...agent.llm import make_client
    from ...agent.plan_executor import dag_store
    from ...agent.plan_schema import PlanSchemaError, PlanSpec
    from ...agent.planner import plan_from_brief
    from ...main import agent_cfg

    _require_dag()
    brief = payload.get("brief") if isinstance(payload.get("brief"), dict) else None
    if brief is None:
        brief = {
            "title": str(payload.get("title") or "DAG research"),
            "objective": str(payload.get("objective") or ""),
            "symbols": payload.get("symbols") or [],
            "strategies": payload.get("strategies") or [],
            "context": str(payload.get("context") or ""),
        }
    if payload.get("tasks"):
        try:
            plan = PlanSpec.from_dict(
                {"title": brief.get("title", ""), "brief": brief, "tasks": payload.get("tasks")}
            )
            meta: dict = {"repairs": 0, "fallback": False, "explicit": True}
        except PlanSchemaError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        plan, meta = plan_from_brief(make_client(agent_cfg), brief)
    doc = dag_store().save_plan(plan, meta, owner=_dag_scope(request))
    return doc


@router.get("/agent/dag/runs/{run_id}")
def api_dag_run_get(run_id: str, request: Request):
    """Full DAG run record (status, per-layer task ids, artifacts, hashes,
    synthesis report, trade plan, evidence coverage); 404 if unknown; 501
    while AXIOM_DAG_ENABLED=0."""
    from ...agent.plan_executor import dag_store

    _require_dag()
    doc = dag_store().get_run(run_id)
    if not _dag_visible(doc, request):
        raise HTTPException(status_code=404, detail="DAG run not found.")
    return doc


@router.get("/agent/dag/runs/{run_id}/artifacts/{task_id}")
def api_dag_artifact(run_id: str, task_id: str, request: Request, format: str = "json"):
    """One task's artifact (P1-1): ?format=json (default, capped rows) or csv
    for dataframe artifacts. 404 on unknown run/task; 501 while disabled."""
    from ...agent.plan_executor import dag_store

    _require_dag()
    doc = dag_store().get_run(run_id)
    if not _dag_visible(doc, request):
        raise HTTPException(status_code=404, detail="DAG run not found.")
    rec = (doc.get("artifacts") or {}).get(task_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"No artifact for task '{task_id}'.")
    path = str(rec.get("path") or "")
    if not path:
        return {"task_id": task_id, "kind": rec.get("kind", ""), "status": rec.get("status", ""),
                "format": format, "rows": [], "note": "no artifact file (task failed or skipped)."}
    fmt = (format or "json").strip().lower()
    try:
        if path.endswith(".parquet"):
            import pandas as pd

            df = pd.read_parquet(path)
            if fmt == "csv":
                return {"task_id": task_id, "kind": "dataframe", "status": rec.get("status", ""),
                        "format": "csv", "csv": df.head(500).to_csv(index=False)[:500000]}
            records = df.head(500).to_dict(orient="records")
            return {"task_id": task_id, "kind": "dataframe", "status": rec.get("status", ""),
                    "format": "json", "rows": json.loads(json.dumps(records, default=str)),
                    "n_rows": len(df), "truncated": len(df) > 500}
        import pathlib as _pl

        text = _pl.Path(path).read_text(encoding="utf-8")
        payload = json.loads(text)
        return {"task_id": task_id, "kind": rec.get("kind", ""), "status": rec.get("status", ""),
                "format": "json", "data": json.loads(json.dumps(payload, default=str)[:500000])}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Could not read artifact: {exc}") from exc


@router.get("/agent/dag/runs/{run_id}/evidence")
def api_dag_evidence(run_id: str, request: Request):
    """Evidence for report synthesis (P1-1): per-idea coverage (which taskIds
    back each idea), the trade plan and the synthesis report. 404 on unknown
    run; 501 while AXIOM_DAG_ENABLED=0."""
    from ...agent.plan_executor import dag_store

    _require_dag()
    doc = dag_store().get_run(run_id)
    if not _dag_visible(doc, request):
        raise HTTPException(status_code=404, detail="DAG run not found.")
    return {
        "run_id": run_id,
        "plan_id": doc.get("plan_id", ""),
        "status": doc.get("status", ""),
        "coverage": doc.get("coverage") or {},
        "trade_plan": doc.get("trade_plan") or [],
        "report": doc.get("report") or "",
    }


@router.get("/agent/dag/{plan_id}")
def api_dag_plan_get(plan_id: str, request: Request):
    """Full DAG plan document (contract tasks, status draft|approved, layers
    for the DAG view); 404 if unknown; 501 while AXIOM_DAG_ENABLED=0."""
    from ...agent.plan_executor import dag_store, topo_layers
    from ...agent.plan_schema import PlanSpec

    _require_dag()
    doc = dag_store().get_plan(plan_id)
    if not _dag_visible(doc, request):
        raise HTTPException(status_code=404, detail="DAG plan not found.")
    try:
        layers = [[t.id for t in layer] for layer in topo_layers(PlanSpec.from_dict(doc.get("plan") or {}))]
    except Exception:  # noqa: BLE001
        layers = []
    doc = dict(doc)
    doc["layers"] = layers
    return doc


@router.put("/agent/dag/{plan_id}")
def api_dag_plan_put(plan_id: str, payload: dict, request: Request):
    """Edit a draft plan's contract (tool_args/checks per task): body {tasks:
    [...]} or {title?, tasks?}; revalidated by the schema gate (400 on
    violation, 400 once approved); 404 if unknown; 501 while disabled."""
    from ...agent.plan_executor import dag_store
    from ...agent.plan_schema import PlanSchemaError, PlanSpec

    _require_dag()
    store = dag_store()
    doc = store.get_plan(plan_id)
    if not _dag_visible(doc, request):
        raise HTTPException(status_code=404, detail="DAG plan not found.")
    if doc.get("status") != "draft":
        raise HTTPException(status_code=400, detail="Only draft plans can be edited (plan is already approved).")
    raw = dict(doc.get("plan") or {})
    if payload.get("title") is not None:
        raw["title"] = str(payload.get("title") or "")[:200]
    if payload.get("tasks") is not None:
        raw["tasks"] = payload.get("tasks")
    try:
        plan = PlanSpec.from_dict(raw)
    except PlanSchemaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    updated = store.update_plan(plan_id, plan)
    if updated is None:
        raise HTTPException(status_code=400, detail="Plan could not be updated.")
    return updated


@router.post("/agent/dag/{plan_id}/approve")
def api_dag_approve(plan_id: str, request: Request):
    """Approve a draft DAG plan for execution (draft -> approved, idempotent);
    404 if unknown; 501 while AXIOM_DAG_ENABLED=0."""
    from ...agent.plan_executor import dag_store

    _require_dag()
    store = dag_store()
    if not _dag_visible(store.get_plan(plan_id), request):
        raise HTTPException(status_code=404, detail="DAG plan not found.")
    doc = store.approve_plan(plan_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="DAG plan not found.")
    return {"ok": True, "plan_id": plan_id, "status": doc.get("status")}


@router.post("/agent/dag/{plan_id}/run")
async def api_dag_run(plan_id: str, request: Request):
    """Start a DAG plan run in the background (async like session runs).

    Creates the run record (status running) and executes layer by layer;
    poll GET runs/{runId}. 400 unless the plan is approved, 404 if unknown,
    409 if this plan is already running; 501 while AXIOM_DAG_ENABLED=0."""
    import uuid as _uuid

    from ...agent.plan_executor import dag_store
    from ...main import _start_dag

    _require_dag()
    store = dag_store()
    doc = store.get_plan(plan_id)
    if not _dag_visible(doc, request):
        raise HTTPException(status_code=404, detail="DAG plan not found.")
    if doc.get("status") != "approved":
        raise HTTPException(status_code=400, detail="Approve the plan before running it.")
    run_id = str(_uuid.uuid4())[:12]
    store.save_run({"run_id": run_id, "plan_id": plan_id, "title": doc.get("title", ""),
                    "status": "running", "artifacts": {}, "hashes": {},
                    "owner_user": doc.get("owner_user", "")})
    if not _start_dag(plan_id, run_id):
        raise HTTPException(status_code=409, detail="This plan is already running.")
    return {"ok": True, "plan_id": plan_id, "run_id": run_id, "status": "running"}


# ------------------------------------------------------------------ chat (conversation) --
#
# A conversational turn over the same tool registry a research run uses. The session is created
# BEFORE the loop so `audit_context(session_id=...)` can attribute every LLM call: the ledger
# derives a row's session id from that context, and a session created afterwards leaves the calls
# unattributed, which reads in the Console as "No replay available".


class ChatTurnBody(BaseModel):
    """One user message. `session_id` empty starts a new conversation."""

    message: str = Field(min_length=1, max_length=8000)
    session_id: str = ""
    #: Optional per-turn overrides. `None` means the module default.
    max_tool_calls: int | None = Field(default=None, ge=1, le=50)
    title: str = ""
    actor: str = ""
    #: Procedures to activate before the turn (the UI's "ask with this skill" path).
    skills: list[str] = Field(default_factory=list)
    #: Hide and refuse every mutating tool for this turn. The MCP `ask_axiom` bridge sets it
    #: so a foreign agent can investigate but can never trade or write memory through chat.
    read_only: bool = False


def _chat_budget(body: ChatTurnBody) -> int:
    from ...agent import chat as chat_mod

    if body.max_tool_calls:
        return max(1, min(int(body.max_tool_calls), 50))
    return chat_mod.MAX_TOOL_CALLS


def _is_admin_request(request: Request | None) -> bool:
    if request is None:
        return True
    from ...main import _admin_gate

    return _admin_gate(request) is None


def _session_visible_or_403(sid: str, request: Request | None) -> None:
    if request is None:
        return
    from ...core.accounts import auth_enabled, current_owner, owner_visible
    from ...main import _admin_gate, agent_store

    if not auth_enabled() or _admin_gate(request) is None:
        return
    sess = agent_store.get(sid)
    if sess is not None and not owner_visible(sess.get("owner_user"), current_owner(request)):
        raise HTTPException(status_code=403, detail="Access denied for this session.")


@router.post("/agent/chat")
def api_agent_chat(body: ChatTurnBody, request: Request = None):  # type: ignore[assignment]
    """One conversational turn: returns the reply and the tool calls behind it.

    Creates a `kind="chat"` session when `session_id` is empty, so a conversation is auditable,
    appears on the Research page and exports in a publication bundle like any other session.
    The reply is a complete answer, not a report envelope.
    """
    from ...agent import chat as chat_mod

    effective_read_only = bool(body.read_only) or not _is_admin_request(request)
    owner = (current_owner(request) or "") if request is not None else ""
    sid = body.session_id.strip()
    if sid:
        _session_visible_or_403(sid, request)
    created = not sid
    if not sid:
        sid = chat_mod.open_chat_session(
            actor=owner or body.actor, title=body.title, first_message=body.message
        )
        if not sid:
            raise HTTPException(
                status_code=503, detail="Could not open a session for the conversation."
            )

    turn = chat_mod.chat_turn(
        sid,
        body.message,
        max_tool_calls=_chat_budget(body),
        skills=list(body.skills or []),
        read_only=effective_read_only,
    )
    payload = turn.to_dict()
    payload["created_session"] = created
    # A control-plane tool may have left a proposal waiting. Surfacing it on the turn is
    # what lets the UI show an Approve/Reject card instead of the user discovering it in
    # the audit log.
    try:
        from ...main import agent_store

        payload["pending"] = (agent_store.get(sid) or {}).get("pending")
    except Exception:  # noqa: BLE001 — the reply matters more than the badge
        payload["pending"] = None
    return _json_clean(payload)


def _chat_turn_frames(sid: str, created: bool, body: "ChatTurnBody", *, read_only: bool | None = None):
    """Yield one SSE frame per event while the turn runs.

    `chat_turn` is synchronous and calls `on_event` from its own stack, so it runs on a
    worker thread and `on_event` puts frames on a queue this generator drains. Before
    this, the queue was only read AFTER `chat_turn` returned: every frame arrived at
    once at the end, the tool chips never showed "running", and a nine-second turn
    looked like a hang — exactly what the stream exists to prevent.
    """
    import json as _json
    import queue as _queue
    import threading

    from ...agent import chat as chat_mod

    effective_read_only = bool(body.read_only) if read_only is None else bool(read_only)

    def _frame(event: str, payload: dict) -> str:
        return "event: {}\ndata: {}\n\n".format(event, _json.dumps(payload, default=str))

    yield _frame("turn", {"session_id": sid, "created_session": created})

    events: "_queue.Queue[tuple[str, object]]" = _queue.Queue()
    _RESULT = "__result__"
    _ERROR = "__error__"

    def sink(kind: str, payload: dict) -> None:
        # `done` is suppressed: the endpoint emits its own with the full result payload,
        # and two `done` frames would make a client think the turn finished twice.
        if kind == "done":
            return
        events.put((kind, payload))

    def work() -> None:
        try:
            turn = chat_mod.chat_turn(
                sid,
                body.message,
                max_tool_calls=_chat_budget(body),
                on_event=sink,
                skills=list(body.skills or []),
                read_only=effective_read_only,
            )
            events.put((_RESULT, turn))
        except BaseException as exc:  # noqa: BLE001 — the stream must close cleanly
            events.put((_ERROR, {"message": str(exc), "kind": "server"}))

    worker = threading.Thread(target=work, name=f"chat-stream:{sid}", daemon=True)
    worker.start()

    while True:
        try:
            kind, payload = events.get(timeout=0.25)
        except _queue.Empty:
            # A comment frame keeps an idle proxy from closing the connection while a
            # long model call or tool is in flight.
            yield ": keepalive\n\n"
            continue
        if kind == _RESULT:
            turn = payload
            break
        if kind == _ERROR:
            yield _frame("error", payload)  # type: ignore[arg-type]
            return
        yield _frame(kind, payload)  # type: ignore[arg-type]

    payload = turn.to_dict()
    payload["created_session"] = created
    try:
        from ...main import agent_store

        payload["pending"] = (agent_store.get(sid) or {}).get("pending")
    except Exception:  # noqa: BLE001
        payload["pending"] = None
    yield _frame("done", payload)


@router.post("/agent/chat/stream")
def api_agent_chat_stream(body: ChatTurnBody, request: Request = None):  # type: ignore[assignment]
    """One conversational turn, streamed as Server-Sent Events.

    Events: `turn`, `tool`, `tool_result`, `error`, `done` (see
    `docs/2026-10-17-axiom-cli-and-mcp-design.md` §5.5). Token-level streaming is deliberately not
    attempted here: providers differ in whether they can stream tool calls, and losing tool use to
    gain partial text would be a bad trade. The status events are what make a terminal session feel
    live; the reply arrives in `done`.
    """
    from fastapi.responses import StreamingResponse

    from ...agent import chat as chat_mod

    effective_read_only = bool(body.read_only) or not _is_admin_request(request)
    owner = (current_owner(request) or "") if request is not None else ""
    sid = body.session_id.strip()
    if sid:
        _session_visible_or_403(sid, request)
    created = not sid
    if not sid:
        sid = chat_mod.open_chat_session(
            actor=owner or body.actor, title=body.title, first_message=body.message
        )
        if not sid:
            raise HTTPException(
                status_code=503, detail="Could not open a session for the conversation."
            )

    return StreamingResponse(
        _chat_turn_frames(sid, created, body, read_only=effective_read_only),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/agent/chat/{sid}/history")
def api_agent_chat_history(sid: str, request: Request = None):  # type: ignore[assignment]
    """The conversation as the model has seen it, newest last."""
    from ...agent import chat as chat_mod
    from ...agent.store import session_store

    _session_visible_or_403(sid, request)
    messages = chat_mod.chat_history(sid)
    transcript = chat_mod.chat_transcript(sid, store=session_store())
    return _json_clean(
        {
            "session_id": sid,
            "messages": messages,
            "transcript": transcript,
            "n_messages": len(messages),
            "n_transcript": len(transcript),
            "has_ledger": bool(messages),
        }
    )

# --------------------------------------------------------------- evaluation grid


class AgentEvalRequest(BaseModel):
    """A decision-level evaluation grid (TradingAgents study, P1)."""

    symbols: list[str] = Field(default_factory=list)
    start: str
    end: str
    every_days: int = Field(default=7, ge=1, le=30)
    horizon_days: int = Field(default=5, ge=1, le=60)
    benchmark: str = ""
    rounds: int = Field(default=1, ge=1, le=3)
    label: str = ""


@router.post("/agent/eval")
def api_agent_eval_start(body: AgentEvalRequest, request: Request):
    """Start a decision-level evaluation over a ticker x date grid.

    Runs the debate prompts on a compact, dated evidence pack for each cell, enters at the
    first close after the decision date, and scores alpha against the symbol's regional
    benchmark. Returns immediately; poll `GET /api/agent/eval/runs/{run_id}`.

    This is what makes a prompt change measurable: edit the prompt, rerun the grid, compare
    the hit rate and average alpha over the same cells.
    """
    from ...agent.eval import MAX_CELLS, EvalConfig, build_cells, start_eval

    symbols = []
    for raw in body.symbols:
        symbol = str(raw or "").strip().upper()
        if symbol and symbol not in symbols:
            symbols.append(symbol)
    if not symbols:
        raise HTTPException(status_code=400, detail="Provide at least one symbol.")
    try:
        first = date.fromisoformat(body.start[:10])
        last = date.fromisoformat(body.end[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="start and end must be YYYY-MM-DD.") from None

    if last < first:
        raise HTTPException(status_code=400, detail="end is before start.")
    cells = build_cells(symbols, body.start, body.end, body.every_days)
    if not cells:
        raise HTTPException(status_code=400, detail="The grid is empty.")
    if len(cells) > MAX_CELLS:
        raise HTTPException(
            status_code=400,
            detail=f"{len(cells)} cells; the cap is {MAX_CELLS}. Widen every_days or shorten the range.",
        )
    config = EvalConfig(
        symbols=symbols,
        start=body.start[:10],
        end=body.end[:10],
        every_days=body.every_days,
        horizon_days=body.horizon_days,
        benchmark=body.benchmark.strip().upper(),
        rounds=body.rounds,
        label=body.label,
    )
    run_id = start_eval(config, owner=_dag_scope(request))
    return {
        "run_id": run_id,
        "cells": len(cells),
        "status": "running",
        "where_to_watch": f"/api/agent/eval/runs/{run_id}",
    }


@router.get("/agent/eval/runs")
def api_agent_eval_runs(request: Request, limit: int = 20):
    """Recent evaluation grids, newest first, with their summaries."""
    from ...agent.eval import EvalStore

    return _json_clean({"runs": EvalStore().runs(limit, scope=_dag_scope(request) or None)})


@router.get("/agent/eval/runs/{run_id}")
def api_agent_eval_run(run_id: str, request: Request):
    """One evaluation grid: its config, summary and every cell with its score."""
    from ...core.accounts import owner_visible
    from ...agent.eval import EvalStore

    store = EvalStore()
    run = store.run(run_id)
    if run is None or not owner_visible(run.get("owner_user"), _dag_scope(request)):
        raise HTTPException(status_code=404, detail=f"no such eval run: {run_id}")
    run["cells"] = store.cells(run_id)
    return _json_clean(run)

@router.post("/agent/eval/runs/{run_id}/settle")
def api_agent_eval_settle(run_id: str, request: Request):
    """Score pending saved decisions with completed bars from the local cache."""
    from ...agent.eval import EvalStore, settle_outcomes
    from ...core.accounts import owner_visible

    store = EvalStore()
    run = store.run(run_id)
    if run is None or not owner_visible(run.get("owner_user"), _dag_scope(request)):
        raise HTTPException(status_code=404, detail=f"no such eval run: {run_id}")
    if run["status"] != "done":
        raise HTTPException(status_code=409, detail="Only finished evaluations can settle pending outcomes.")
    settled = settle_outcomes(store, run)
    return _json_clean({"settled": settled, "run": {**store.run(run_id), "cells": store.cells(run_id)}})


@router.get("/agent/eval/compare")
def api_agent_eval_compare(request: Request, baseline: str, candidate: str):
    """Compare two visible saved grids on matching decisions, evidence and scored outcomes."""
    from ...agent.eval import EvalStore, compare_outcomes
    from ...core.accounts import owner_visible

    store = EvalStore()
    scope = _dag_scope(request)
    for run_id in (baseline, candidate):
        run = store.run(run_id)
        if run is None or not owner_visible(run.get("owner_user"), scope):
            raise HTTPException(status_code=404, detail="Evaluation run not found.")
    if baseline == candidate:
        raise HTTPException(status_code=400, detail="Choose two different evaluation runs.")
    return _json_clean(compare_outcomes(store.cells(baseline), store.cells(candidate)))


@router.get("/agent/sessions/{sid}/diagnose")
def api_agent_diagnose(sid: str, request: Request = None):  # type: ignore[assignment]
    """Why did this run fail? The same payload as the `diagnose_run` tool.

    The tool existed and the Research page showed a red status with no explanation; this is
    the endpoint behind the page's Diagnose button.
    """
    from ...agent.tools.diagnostics import t_diagnose_run

    _session_visible_or_403(sid, request)
    result = t_diagnose_run({"session_id": sid})
    if not result.get("ok") and "no such session" in str(result.get("error", "")).lower():
        raise HTTPException(status_code=404, detail=f"no such session: {sid}")
    return _json_clean(result)
