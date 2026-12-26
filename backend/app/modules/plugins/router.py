"""Marketplace endpoints for extension plugins (wave W3-G).

Contract (shared with the frontend — do not drift):

    GET  /api/plugins                -> { plugins: [...], registry: {source, status} }
                                         each plugins[] entry carries ``tier``
                                         ("core" | "optional", W5-A; absent
                                         manifest tier means "optional")
    POST /api/plugins/sync           -> { ok, pulled: [slug], failed: [slug] }
    POST /api/plugins/{slug}/enable  -> { ok, slug, error? }
    POST /api/plugins/{slug}/disable -> { ok, slug, error? }
    POST /api/plugins/reload         -> { ok, reloaded: [slug], failed: [slug] }

All error responses are HTTP 400/500 carrying ``{"ok": false, "error": str}``
(returned as JSONResponse rather than HTTPException so the body shape is
exact). The ext loader and the registry layer are imported lazily inside each
handler (same pattern as the watchlists/backtests modules) to avoid
import-order issues during app startup.
"""

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("axiom")

router = APIRouter(prefix="/api")


def _err(status_code: int, message: str) -> JSONResponse:
    """Uniform error body for this module: ``{"ok": false, "error": str}``."""
    return JSONResponse(status_code=status_code, content={"ok": False, "error": message})


def _admin_only(request: Request) -> JSONResponse | None:
    """A plugin is Python that runs in the app process. Installing or enabling one is root."""
    from ...main import _admin_gate

    gate = _admin_gate(request)
    if gate is not None:
        return _err(403, "Only an administrator may install or change plugins.")
    return None


@router.get("/plugins")
def api_list_plugins():
    """List installed extension plugins plus registry availability.

    Merges the on-disk inventory (``plugin.json`` per package) with the live
    loader registry: when the loader has loaded anything, ``enabled`` reflects
    actual liveness; otherwise it falls back to the ``.disabled.txt`` state.
    Registry status is served from the last sync verdict or a cheap HEAD probe
    (never heavy network work).
    """
    from ...core import plugin_registry

    try:
        plugins = plugin_registry.list_local_plugins()
        live = plugin_registry.live_slugs()
        if live:
            for entry in plugins:
                entry["enabled"] = entry["slug"] in live
        # Tier enrichment (W5-A, additive): overlay the loader's view of every
        # discovered plugin; a failure here degrades to "optional", never 500.
        try:
            from ...ext.loader import plugin_report

            tiers = plugin_report(plugin_registry.plugins_root())
        except Exception:  # noqa: BLE001
            log.exception("Plugin tier enrichment failed")
            tiers = {}
        for entry in plugins:
            slug = str(entry.get("slug"))
            info = tiers.get(slug)
            entry["tier"] = str(info.get("tier")) if info and info.get("tier") else "optional"
            entry["verify_status"] = "unverified"
            entry["routes_count"] = 0
            try:
                from ...ext import loader as _ext_loader

                r = _ext_loader.get_router(slug)
                if r is not None:
                    entry["routes_count"] = len(getattr(r, "routes", []) or [])
                if _ext_loader.get_ui_spec(slug) is not None:
                    entry["has_ui"] = True
            except Exception:  # noqa: BLE001
                pass
        try:
            from ...ext import store as _ext_store

            rows = _ext_store.list_plugin_rows()
            for entry in plugins:
                row = rows.get(str(entry.get("slug")))
                if row and row.get("verify_status"):
                    entry["verify_status"] = str(row["verify_status"])
        except Exception:  # noqa: BLE001
            pass
        source = plugin_registry.resolve_source()
        return {
            "plugins": plugins,
            "registry": {
                "source": source,
                "status": plugin_registry.registry_status(source),
            },
        }
    except Exception as exc:  # noqa: BLE001
        log.exception("Plugin listing failed")
        return _err(500, f"could not list plugins: {exc}")


@router.post("/plugins/sync")
def api_sync_plugins(request: Request, force: bool = False):
    """Pull plugin packages from the configured registry index.

    No-op returning ``ok: true`` when no remote registry is configured;
    otherwise downloads + extracts new/updated packages into ``plugins/``.
    Per-entry failures are reported in ``failed`` (by slug), not raised.
    """
    gate = _admin_only(request)
    if gate is not None:
        return gate
    from ...core import plugin_registry

    source = plugin_registry.resolve_source()
    if not source:
        return {"ok": True, "pulled": [], "failed": []}
    try:
        result = plugin_registry.sync_plugins(source, force=force)
    except Exception as exc:  # noqa: BLE001  (sync_plugins is fail-soft already)
        log.exception("Plugin sync crashed")
        return _err(500, f"plugin sync failed: {exc}")
    return {
        "ok": not result["failed"],
        "pulled": [entry["slug"] for entry in result["pulled"]],
        "failed": [entry["slug"] for entry in result["failed"]],
    }


@router.post("/plugins/reload")
def api_reload_plugins(request: Request):
    """Hot-reload every installed plugin through the ext loader.

    Runs a fresh ``loader.load_all`` over ``plugins/`` (disabled entries are
    skipped by the loader itself). Individual load failures land in ``failed``
    while the rest still reload.
    """
    gate = _admin_only(request)
    if gate is not None:
        return gate
    from ...core import plugin_registry
    from ...ext import loader

    try:
        _, report = loader.load_all(plugin_registry.plugins_root())
    except Exception as exc:  # noqa: BLE001
        log.exception("Plugin reload crashed")
        return _err(500, f"plugin reload failed: {exc}")
    return {
        "ok": True,
        "reloaded": list(report.get("ok", [])),
        "failed": [entry["slug"] for entry in report.get("failed", [])],
    }


def _toggle(slug: str, *, enable: bool) -> dict[str, object] | JSONResponse:
    """Shared enable/disable flow: update ``.disabled.txt``, then apply live."""
    from ...core import plugin_registry
    from ...ext import loader

    root = plugin_registry.plugins_root()
    known = {entry["slug"] for entry in plugin_registry.list_local_plugins(root)}
    if slug not in known:
        return _err(400, f"unknown plugin '{slug}'")
    try:
        if enable:
            plugin_registry.remove_disabled(root, slug)
            loader.load_all(root)  # picks the slug back up unless it is broken
        else:
            plugin_registry.add_disabled(root, slug)
            loader.unload(slug)  # False when it was never live — still fine
    except OSError as exc:
        return _err(500, f"could not update {plugin_registry.DISABLED_FILE}: {exc}")
    except Exception as exc:  # noqa: BLE001
        log.exception("Plugin %s failed for '%s'", "enable" if enable else "disable", slug)
        return _err(500, f"plugin {'enable' if enable else 'disable'} failed: {exc}")
    return {"ok": True, "slug": slug}


@router.post("/plugins/{slug}/enable")
def api_enable_plugin(slug: str, request: Request):
    """Enable a plugin: remove it from .disabled.txt and (re)load it live."""
    gate = _admin_only(request)
    if gate is not None:
        return gate
    return _toggle(slug, enable=True)


@router.post("/plugins/{slug}/disable")
def api_disable_plugin(slug: str, request: Request):
    """Disable a plugin and unload it from the live process."""
    gate = _admin_only(request)
    if gate is not None:
        return gate
    return _toggle(slug, enable=False)


@router.get("/plugins/ui-nav")
def api_plugins_ui_nav():
    """Return enabled plugins that expose declarative UI panels for the sidebar."""
    from ...ext import loader

    try:
        items = loader.ui_nav_entries()
        return {"ok": True, "plugins": items}
    except Exception as exc:  # noqa: BLE001
        log.exception("Plugin UI nav listing failed")
        return _err(500, f"could not list plugin UI panels: {exc}")


@router.get("/plugins/{slug}/ui")
def api_plugin_ui(slug: str, view: str | None = None):
    """Return the validated declarative UI specification for an active plugin."""
    from ...ext import loader

    spec = loader.get_ui_spec(slug)
    if spec is None:
        return _err(404, f"plugin '{slug}' is not active or exposes no UI panel")
    manifest = loader.get_manifest(slug) or {}
    payload: dict[str, object] = {
        "ok": True,
        "slug": slug,
        "version": str(manifest.get("version") or ""),
        "tier": str(manifest.get("tier") or "optional"),
        "description": str(manifest.get("description") or ""),
        "ui": manifest.get("ui") or {},
        "spec": spec,
    }
    if view and isinstance(spec.get("views"), list):
        match = next((v for v in spec["views"] if isinstance(v, dict) and v.get("id") == view), None)
        if match is None:
            return _err(404, f"view '{view}' not found on plugin '{slug}'")
        payload["active_view"] = match
    return payload


@router.get("/plugins/{slug}/routes")
def api_plugin_routes(slug: str):
    """List dynamically mounted HTTP routes for an active plugin."""
    from ...ext import loader

    r = loader.get_router(slug)
    if r is None:
        return _err(404, f"plugin '{slug}' is not active or exposes no HTTP routes")
    rows = []
    for route in getattr(r, "routes", []) or []:
        methods = sorted(m for m in (getattr(route, "methods", None) or set()) if m not in ("HEAD", "OPTIONS"))
        rows.append(
            {
                "path": str(getattr(route, "path", "")),
                "full_path": f"/api/ext/{slug}{getattr(route, 'path', '')}",
                "methods": methods,
                "name": str(getattr(route, "name", "")),
                "summary": str(getattr(route, "summary", "") or ""),
            }
        )
    return {"ok": True, "slug": slug, "prefix": f"/api/ext/{slug}", "routes": rows}


def _find_plugin_manifest(slug: str) -> dict[str, object] | None:
    from ...core import plugin_registry
    from ...ext import loader

    manifest = loader.get_manifest(slug)
    if manifest is not None:
        return manifest
    for cand in loader.discover(plugin_registry.plugins_root()):
        if str(cand.get("slug")) == slug:
            return cand
    return None


@router.get("/plugins/{slug}/settings")
def api_get_plugin_settings(slug: str):
    """Return a plugin's settings schema and current values (secrets masked)."""
    from ...ext import store

    manifest = _find_plugin_manifest(slug)
    if manifest is None:
        return _err(404, f"unknown plugin '{slug}'")
    schema = manifest.get("settings_schema") or {}
    if not isinstance(schema, dict):
        schema = {}
    values = store.load_settings(slug, schema, mask_secrets=True)
    return {"ok": True, "slug": slug, "schema": schema, "values": values}


@router.put("/plugins/{slug}/settings")
async def api_save_plugin_settings(slug: str, request: Request):
    """Validate and update a plugin's settings (admin-only; secrets redacted in audit)."""
    gate = _admin_only(request)
    if gate is not None:
        return gate
    from ...ext import loader, store

    manifest = _find_plugin_manifest(slug)
    if manifest is None:
        return _err(404, f"unknown plugin '{slug}'")
    schema = manifest.get("settings_schema") or {}
    if not isinstance(schema, dict) or not schema:
        return _err(400, f"plugin '{slug}' declares no settings_schema")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _err(400, "request body must be valid JSON")
    if not isinstance(body, dict):
        return _err(400, "settings payload must be a JSON object")
    values = body.get("values") if isinstance(body.get("values"), dict) else body
    try:
        from ...main import _current_user

        user = _current_user(request)
        updated_by = str(user.get("username") or "") if isinstance(user, dict) else None
    except Exception:  # noqa: BLE001
        updated_by = None
    try:
        redacted = store.save_settings(slug, schema, values, updated_by=updated_by)
    except ValueError as exc:
        return _err(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("Failed to save settings for plugin '%s'", slug)
        return _err(500, f"could not save settings: {exc}")

    # Notify live plugin instance if loaded.
    try:
        inst = loader.get_plugin(slug)
        ctx = loader.get_context(slug)
        ctx.config = store.load_settings(slug, schema, mask_secrets=False)
        inst.on_settings_changed(ctx)
    except KeyError:
        pass
    except Exception:  # noqa: BLE001
        log.exception("on_settings_changed hook failed for plugin '%s'", slug)

    masked = store.load_settings(slug, schema, mask_secrets=True)
    return {"ok": True, "slug": slug, "updated": sorted(redacted.keys()), "values": masked}


@router.get("/plugins/mcp-tools")
def api_plugins_mcp_tools():
    """List read-only plugin tools explicitly opted into dynamic MCP export."""
    from ...ext import loader

    try:
        tools = loader.mcp_export_tools()
        return {"ok": True, "tools": tools}
    except Exception as exc:  # noqa: BLE001
        log.exception("Failed to list MCP-exportable plugin tools")
        return _err(500, f"could not list MCP plugin tools: {exc}")


@router.post("/plugins/{slug}/commands/{command}")
async def api_invoke_plugin_mcp_command(slug: str, command: str, request: Request):
    """Invoke a read-only plugin command opted into MCP export (never allows mutating commands)."""
    from ...ext import loader

    exportable = {
        (t["slug"], t["command"]): t
        for t in loader.mcp_export_tools()
    }
    meta = exportable.get((slug, command))
    if meta is None:
        return _err(403, f"command '{command}' on plugin '{slug}' is not exported for read-only MCP invocation")
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        return _err(400, "payload must be a JSON object")
    try:
        result = loader.invoke_command(command, body)
    except KeyError as exc:
        return _err(404, str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("Plugin MCP command '%s.%s' failed", slug, command)
        return _err(500, f"plugin command failed: {exc}")
    if isinstance(result, dict):
        result.setdefault("_epistemic_calibrated", meta["calibrated"])
        result.setdefault("_evidence_kind", meta["evidence_kind"])
        result.setdefault("_plugin_source", f"plugin:{slug}")
    return result


@router.post("/plugins/{slug}/verify")
def api_verify_plugin(slug: str, request: Request, strict: bool = False):
    """Run the isolated subprocess verifier on an installed plugin and record its status."""
    gate = _admin_only(request)
    if gate is not None:
        return gate
    from ...core import plugin_registry
    from ...ext import store, verifier

    root = plugin_registry.plugins_root()
    plugin_dir = (root / slug).resolve()
    if plugin_dir.parent != root.resolve() or not plugin_dir.is_dir():
        return _err(404, f"unknown plugin '{slug}'")
    try:
        receipt = verifier.verify_plugin(plugin_dir, strict=bool(strict), write_receipt=False)
    except Exception as exc:  # noqa: BLE001
        log.exception("Plugin verification failed for '%s'", slug)
        return _err(500, f"verification failed: {exc}")
    status = "pass" if receipt.get("ok") else "fail"
    try:
        store.set_verify_status(
            slug,
            status,
            sha256_tree=str(receipt.get("sha256_tree") or ""),
            verified_at=str(receipt.get("verified_at") or ""),
        )
    except Exception:  # noqa: BLE001
        pass
    return receipt
