"""Unified plugin loader for Axiom extension plugins (v2).

Discovers plugin packages under ``plugins/`` (one directory per plugin with a
``plugin.json`` manifest), imports each entrypoint in isolation, checks
capability grants, and wires lifecycle hooks, commands, dynamic FastAPI
routers, declarative UI specs, strategies, data providers, jobs, and agent
tools. One broken plugin is logged and skipped, never fatal.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import logging
import re
import sys
import threading
import types
from pathlib import Path
from typing import Any

from app.core import permissions
from app.core.events import bus
from app.core.io_utils import atomic_write_text
from app.ext.sdk import (
    DEFAULT_DATA_ROOT,
    DEFAULT_TIER,
    CommandFn,
    Plugin,
    PluginContext,
    validate_manifest,
)
from app.ext.ui_schema import validate_ui_spec

log = logging.getLogger("axiom.ext.loader")

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins"
DISABLED_FILE = ".disabled.txt"
DISABLED_TEMPLATE = "# One plugin directory name or slug per line. Lines starting with '#' are ignored.\n"

CtxFactory = Any  # Callable[[dict], PluginContext]

_lock = threading.Lock()
_registry: dict[str, Plugin] = {}
_ctxs: dict[str, PluginContext] = {}
_manifests: dict[str, dict[str, Any]] = {}
_subs: dict[str, list[Any]] = {}  # slug -> [unsubscribe, ...]
_commands: dict[str, tuple[str, CommandFn, str | None]] = {}  # name -> (slug, fn, required_perm)
_routers: dict[str, Any] = {}  # slug -> FastAPI APIRouter
_ui_specs: dict[str, dict[str, Any]] = {}  # slug -> validated ui_spec
_strategies: dict[str, list[str]] = {}  # slug -> [strategy_name, ...]
_data_providers: dict[str, dict[str, Any]] = {}  # provider_name -> {slug, kind, handler}
_plugin_jobs: dict[str, dict[str, Any]] = {}  # "<slug>:<job_id>" -> {slug, ...}
_tool_manifests: dict[str, tuple[str, dict[str, Any]]] = {}  # tool_name -> (slug, manifest tool entry)
_modules: dict[str, list[str]] = {}  # slug -> synthetic module names to drop


def _read_disabled(plugins_dir: Path) -> set[str]:
    """Read ``.disabled.txt`` (creating it empty if missing); never raises."""
    path = plugins_dir / DISABLED_FILE
    out: set[str] = set()
    try:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, DISABLED_TEMPLATE)
        else:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.split("#", 1)[0].strip()
                if line:
                    out.add(line)
    except OSError:
        log.exception("Could not read/create %s; proceeding without disable list", path)
    return out


def _safe_publish(event_type: str, payload: dict[str, Any]) -> None:
    """Best-effort bus publish: an event failure never breaks loading."""
    try:
        bus.publish(event_type, payload)
    except Exception:  # noqa: BLE001
        log.exception("Failed to publish '%s' on the event bus", event_type)


def _sync_store_record(
    candidate: dict[str, Any],
    *,
    enabled: bool,
    last_error: str | None = None,
    plugins_dir: Path,
) -> None:
    """Mirror live plugin state into SQLite ``ext_plugins`` when using default PLUGIN_DIR."""
    if plugins_dir.resolve() != PLUGIN_DIR.resolve():
        return
    try:
        from app.ext import store

        pkg_dir = Path(candidate["dir"])
        source = "registry" if (pkg_dir / ".registry").is_file() else "local"
        store.upsert_plugin(
            str(candidate["slug"]),
            version=str(candidate.get("version") or "0.0.0"),
            tier=str(candidate.get("tier") or DEFAULT_TIER),
            enabled=enabled,
            source=source,
            install_path=str(pkg_dir),
            last_error=last_error,
        )
    except Exception:  # noqa: BLE001
        log.debug("Could not sync ext_plugins row for '%s'", candidate.get("slug"), exc_info=True)


def live_slugs() -> set[str]:
    """Thread-safe snapshot of slugs currently loaded by the ext loader."""
    with _lock:
        return set(_registry.keys())


def get_manifest(slug: str) -> dict[str, Any] | None:
    """Return a copy of the live manifest for ``slug``, or None if not loaded."""
    with _lock:
        m = _manifests.get(slug)
        return dict(m) if m is not None else None


def all_manifests() -> dict[str, dict[str, Any]]:
    """Return a shallow copy of all live plugin manifests keyed by slug."""
    with _lock:
        return {k: dict(v) for k, v in _manifests.items()}


def get_router(slug: str) -> Any | None:
    """Return the dynamically mounted FastAPI APIRouter for ``slug``, or None."""
    with _lock:
        return _routers.get(slug)


def get_ui_spec(slug: str) -> dict[str, Any] | None:
    """Return the validated declarative UI spec for ``slug``, or None."""
    with _lock:
        spec = _ui_specs.get(slug)
        return dict(spec) if spec is not None else None


def ui_nav_entries() -> list[dict[str, Any]]:
    """List enabled plugins that expose a declarative UI panel for the sidebar."""
    entries: list[dict[str, Any]] = []
    with _lock:
        slugs = sorted(_ui_specs.keys())
        for slug in slugs:
            manifest = _manifests.get(slug) or {}
            ui_meta = manifest.get("ui") or {}
            spec = _ui_specs.get(slug) or {}
            label = str(ui_meta.get("label") or spec.get("title") or slug)
            icon = str(ui_meta.get("icon") or "puzzle")
            views_src = ui_meta.get("views") or spec.get("views") or []
            views = [
                {"id": str(v.get("id")), "title": str(v.get("title") or v.get("id"))}
                for v in views_src
                if isinstance(v, dict) and v.get("id")
            ]
            links_src = ui_meta.get("links") or []
            links = [
                {"label": str(lnk.get("label")), "href": str(lnk.get("href"))}
                for lnk in links_src
                if isinstance(lnk, dict) and lnk.get("label") and lnk.get("href")
            ]
            entries.append(
                {
                    "slug": slug,
                    "label": label,
                    "icon": icon,
                    "tier": str(manifest.get("tier") or DEFAULT_TIER),
                    "views": views,
                    "links": links,
                }
            )
    return entries


def get_data_providers() -> dict[str, dict[str, Any]]:
    """Return a snapshot of plugin-registered data providers."""
    with _lock:
        return {k: dict(v) for k, v in _data_providers.items()}


def get_plugin_jobs() -> dict[str, dict[str, Any]]:
    """Return a snapshot of plugin-registered job definitions (always disabled by default)."""
    with _lock:
        return {k: dict(v) for k, v in _plugin_jobs.items()}


def get_tool_manifest(tool_name: str) -> tuple[str, dict[str, Any]] | None:
    """Return ``(slug, tool_manifest_entry)`` for a live plugin tool, or None."""
    with _lock:
        item = _tool_manifests.get(str(tool_name))
        return (item[0], dict(item[1])) if item is not None else None


def mcp_export_tools() -> list[dict[str, Any]]:
    """List live plugin tools opted into MCP export (``mutates=False`` and ``mcp_export=True``)."""
    out: list[dict[str, Any]] = []
    with _lock:
        items = sorted(_tool_manifests.items())
    for tool_name, (slug, entry) in items:
        if not permissions.is_granted(slug, "agent.tools"):
            continue
        if bool(entry.get("mutates", True)):
            continue
        if not bool(entry.get("mcp_export", False)):
            continue
        ev = entry.get("evidence") or {}
        calibrated = ev.get("calibrated", True) if isinstance(ev, dict) else True
        kind = str(ev.get("kind") or "metric") if isinstance(ev, dict) else "metric"
        out.append(
            {
                "name": tool_name,
                "slug": slug,
                "command": str(entry.get("command") or ""),
                "description": str(entry.get("description") or f"{slug}: {tool_name}"),
                "parameters": entry.get("parameters") or {"type": "object", "properties": {}},
                "mutates": False,
                "calibrated": bool(calibrated),
                "evidence_kind": kind,
            }
        )
    return out


def plugin_report(plugins_dir: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Describe every discovered plugin as ``{slug: {version, description, tier, enabled}}``."""
    directory = Path(plugins_dir) if plugins_dir else PLUGIN_DIR
    disabled = _read_disabled(directory)
    with _lock:
        live = set(_registry)
    use_live = bool(live)
    out: dict[str, dict[str, Any]] = {}
    for candidate in discover(directory):
        slug = str(candidate["slug"])
        if use_live:
            enabled = slug in live
        else:
            enabled = Path(candidate["dir"]).name not in disabled and slug not in disabled
        out[slug] = {
            "version": str(candidate.get("version") or ""),
            "description": str(candidate.get("description") or ""),
            "tier": str(candidate.get("tier") or DEFAULT_TIER),
            "enabled": enabled,
        }
    return out


def discover(plugins_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Scan ``<dir>/*/plugin.json`` and return validated manifests as dicts."""
    directory = Path(plugins_dir) if plugins_dir else PLUGIN_DIR
    candidates: list[dict[str, Any]] = []
    if not directory.is_dir():
        log.warning("Plugins dir %s does not exist; nothing to discover", directory)
        return candidates
    for manifest_path in sorted(directory.glob("*/plugin.json")):
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest = validate_manifest(raw)
        except Exception:  # noqa: BLE001
            log.exception("Skipping invalid plugin manifest %s", manifest_path)
            continue
        entry = dict(manifest)
        entry["dir"] = str(manifest_path.parent)
        candidates.append(entry)
    return candidates


def load_all(
    plugins_dir: Path | str | None = None,
    ctx_factory: CtxFactory | None = None,
) -> tuple[dict[str, Plugin], dict[str, Any]]:
    """Load every discovered enabled plugin; returns ``(registry, report)``."""
    directory = Path(plugins_dir) if plugins_dir else PLUGIN_DIR
    factory = ctx_factory or _default_ctx_factory
    disabled = _read_disabled(directory)
    report: dict[str, Any] = {"ok": [], "failed": [], "skipped": [], "tiers": {}}
    registry: dict[str, Plugin] = {}

    for candidate in discover(directory):
        slug = str(candidate["slug"])
        report["tiers"][slug] = str(candidate.get("tier") or DEFAULT_TIER)
        try:
            permissions.set_grants(slug, list(candidate.get("permissions") or []))
        except Exception:  # noqa: BLE001
            log.exception("Failed to sync grants for '%s'", slug)
        if Path(candidate["dir"]).name in disabled or slug in disabled:
            log.info("Skipping plugin '%s' (listed in %s)", slug, DISABLED_FILE)
            report["skipped"].append({"slug": slug, "reason": f"listed in {DISABLED_FILE}"})
            _sync_store_record(candidate, enabled=False, plugins_dir=directory)
            continue
        with _lock:
            if slug in _registry:
                log.info("Reloading live plugin '%s'; unloading previous instance", slug)
                _unload_locked(slug)
        try:
            instance, ctx = _load_one(candidate, factory)
        except Exception as exc:  # noqa: BLE001
            log.exception("Failed to load plugin '%s'", slug)
            err_msg = f"{type(exc).__name__}: {exc}"
            report["failed"].append({"slug": slug, "error": err_msg})
            _sync_store_record(candidate, enabled=False, last_error=err_msg, plugins_dir=directory)
            continue
        with _lock:
            if slug in _registry:
                _unload_locked(slug)
            registry[slug] = instance
            _registry[slug] = instance
            _ctxs[slug] = ctx
            _manifests[slug] = candidate
        _sync_store_record(candidate, enabled=True, plugins_dir=directory)
        log.info("Loaded plugin '%s' v%s from %s", slug, candidate.get("version"), candidate.get("dir"))
        report["ok"].append(slug)

    with _lock:
        report["registry"] = {slug: type(inst).__name__ for slug, inst in _registry.items()}
    _safe_publish(
        "plugin.loaded",
        {
            "loaded": list(report["ok"]),
            "failed": [str(entry.get("slug", "")) for entry in report["failed"]],
        },
    )
    return registry, report


def unload(slug: str) -> bool:
    """Tear down ``slug``: drop all registered surfaces and synthetic modules."""
    with _lock:
        removed = _unload_locked(slug)
    if removed:
        _safe_publish("plugin.unloaded", {"slug": slug})
    return removed


def reset() -> None:
    """Unload every live plugin (used between test runs and by hot reload)."""
    with _lock:
        for slug in list(_registry):
            _unload_locked(slug)


def get_plugin(slug: str) -> Plugin:
    """Return the live plugin instance for ``slug`` or raise KeyError."""
    with _lock:
        if slug in _registry:
            return _registry[slug]
    raise KeyError(f"No live plugin '{slug}'. Loaded: {sorted(_registry)}")


def get_context(slug: str) -> PluginContext:
    """Return the :class:`PluginContext` the loader handed to ``slug``."""
    with _lock:
        if slug in _ctxs:
            return _ctxs[slug]
    raise KeyError(f"No live context for '{slug}'. Loaded: {sorted(_ctxs)}")


def commands() -> list[dict[str, str]]:
    """List registered commands as ``[{"name", "plugin"}]`` sorted by name."""
    with _lock:
        return [{"name": name, "plugin": slug} for name, (slug, _, _) in sorted(_commands.items())]


def invoke_command(name: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Invoke a loaded plugin's command with ``(its ctx, payload)``; returns its dict."""
    with _lock:
        entry = _commands.get(name)
    if entry is None:
        raise KeyError(f"Unknown command '{name}'. Available: {sorted(_commands)}")
    slug, fn, required_perm = entry
    token = permissions.current_plugin.set(slug)
    try:
        if required_perm:
            permissions.require(required_perm, slug)
        else:
            grants = permissions.granted(slug)
            if not grants:
                raise permissions.PermissionDenied(slug, "permissions.none_granted")
        result = fn(get_context(slug), dict(payload or {}))
    except permissions.PermissionDenied as exc:
        log.warning(
            "permission denied: plugin '%s' lacks '%s' for command '%s'",
            slug,
            exc.permission,
            name,
        )
        return {"denied": True, "plugin": slug, "permission": exc.permission, "command": name}
    finally:
        permissions.current_plugin.reset(token)
    if not isinstance(result, dict):
        raise TypeError(f"Command '{name}' must return a dict, got {type(result).__name__}")
    return result


def _default_ctx_factory(manifest: dict[str, Any]) -> PluginContext:
    slug = str(manifest["slug"])
    schema = manifest.get("settings_schema") or {}
    config: dict[str, Any] = {}
    if isinstance(schema, dict) and schema:
        try:
            from app.ext import store

            config = store.load_settings(slug, schema, mask_secrets=False)
        except Exception:  # noqa: BLE001
            config = {k: v.get("default") for k, v in schema.items() if isinstance(v, dict)}
    return PluginContext(
        slug,
        config=config,
        data_dir=DEFAULT_DATA_ROOT / slug,
        allowed_hosts=list(manifest.get("allowed_hosts") or ()),
    )


def _load_one(candidate: dict[str, Any], factory: CtxFactory) -> tuple[Plugin, PluginContext]:
    """Import + instantiate + set up one plugin; raises on any failure."""
    plugin_dir = Path(candidate["dir"])
    cls, module_names = _import_entrypoint(str(candidate["entrypoint"]), plugin_dir, candidate)
    if not (isinstance(cls, type) and issubclass(cls, Plugin)):
        raise TypeError(f"entrypoint {candidate['entrypoint']!r} is not a Plugin subclass")
    instance = cls()
    ctx = factory(dict(candidate))
    slug = str(candidate["slug"])
    token = permissions.current_plugin.set(slug)
    try:
        instance.setup(ctx)
        _register_side(instance, ctx, slug, candidate)
    except Exception:
        try:
            instance.teardown()
        except Exception:  # noqa: BLE001
            log.exception("teardown() after failed setup() also failed for '%s'", slug)
        _cleanup_slug_locked_or_safe(slug)
        _drop_modules(module_names)
        raise
    finally:
        permissions.current_plugin.reset(token)
    _modules[slug] = module_names
    return instance, ctx


def _cleanup_slug_locked_or_safe(slug: str) -> None:
    for off in _subs.pop(slug, []):
        _quiet_off(off)
    with _lock:
        for name in [n for n, (s, _, _) in _commands.items() if s == slug]:
            _commands.pop(name, None)
        _routers.pop(slug, None)
        _ui_specs.pop(slug, None)
        strat_names = _strategies.pop(slug, [])
        for pname in [k for k, v in _data_providers.items() if v.get("slug") == slug]:
            _data_providers.pop(pname, None)
        for jkey in [k for k, v in _plugin_jobs.items() if v.get("slug") == slug]:
            _plugin_jobs.pop(jkey, None)
        for tname in [k for k, (s, _) in _tool_manifests.items() if s == slug]:
            _tool_manifests.pop(tname, None)
    _unregister_strategies(strat_names)
    _drop_agent_tools(slug)


def _unregister_strategies(names: list[str]) -> None:
    if not names:
        return
    try:
        from app.engine.strategies import unregister_strategy

        for name in names:
            unregister_strategy(name)
    except Exception:  # noqa: BLE001
        log.debug("Could not unregister strategies %s", names, exc_info=True)


def _extract_mounted_route_set(router: Any) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for route in getattr(router, "routes", []) or []:
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", None) or set()
        for method in methods:
            if method in ("HEAD", "OPTIONS"):
                continue
            out.add((str(method).upper(), str(path)))
    return out


def _register_side(
    instance: Plugin,
    ctx: PluginContext,
    slug: str,
    manifest: dict[str, Any] | None = None,
) -> None:
    """Subscribe hooks, commands, routes, UI specs, strategies, data providers, jobs, tools."""
    offs: list[Any] = []
    for event_type, handlers in instance.collect_hooks().items():
        for handler in handlers:
            def _wrap(h=handler, ev=event_type, s=slug):  # type: ignore[no-untyped-def]
                def _inner(payload: dict[str, Any]):  # type: ignore[no-untyped-def]
                    tok = permissions.current_plugin.set(s)
                    try:
                        permissions.require("events.subscribe", s)
                        return h(payload)
                    except permissions.PermissionDenied as exc:
                        log.warning(
                            "permission denied: plugin '%s' lacks '%s' for event '%s'",
                            s,
                            exc.permission,
                            ev,
                        )
                        return {"denied": True, "plugin": s, "permission": exc.permission, "event": ev}
                    finally:
                        permissions.current_plugin.reset(tok)

                return _inner

            offs.append(ctx.event_bus.subscribe(event_type, _wrap()))
    _subs[slug] = offs

    cmd_perms = instance.collect_command_permissions()
    for name, fn in instance.collect_commands().items():
        with _lock:
            if name in _commands:
                raise ValueError(f"command '{name}' already registered by '{_commands[name][0]}'")
            _commands[name] = (slug, fn, cmd_perms.get(name))

    # Dynamic FastAPI router (requires routes.mount)
    router = instance.routes(ctx)
    mounted_routes: set[tuple[str, str]] | None = None
    if router is not None:
        permissions.require("routes.mount", slug)
        for route in getattr(router, "routes", []) or []:
            rpath = str(getattr(route, "path", ""))
            if not rpath.startswith("/"):
                raise ValueError(f"plugin '{slug}' route path {rpath!r} must start with '/'")
            if rpath.startswith("/api/"):
                raise ValueError(f"plugin '{slug}' route path {rpath!r} must be relative (no '/api/' prefix)")
        mounted_routes = _extract_mounted_route_set(router)
        with _lock:
            _routers[slug] = router

    # Declarative UI spec (requires ui.panel)
    ui_spec = instance.ui_spec(ctx)
    if ui_spec is not None:
        permissions.require("ui.panel", slug)
        validated = validate_ui_spec(ui_spec, mounted_routes=mounted_routes)
        with _lock:
            _ui_specs[slug] = validated

    # @strategy registrations (requires strategy.register or legacy backtest.run)
    strat_items = instance.collect_strategies()
    if strat_items:
        if not (
            permissions.is_granted(slug, "strategy.register")
            or permissions.is_granted(slug, "backtest.run")
        ):
            raise permissions.PermissionDenied(slug, "strategy.register")
        from app.engine.strategies import register_strategy

        registered_names: list[str] = []
        for cls, meta in strat_items:
            if meta.get("name"):
                cls.name = meta["name"]
            if meta.get("label"):
                cls.label = meta["label"]
            if meta.get("params_schema") is not None:
                cls.params_schema = meta["params_schema"]
            register_strategy(cls)
            registered_names.append(str(cls.name))
        with _lock:
            _strategies[slug] = registered_names

    # @data_provider registrations (requires data.provider)
    providers = instance.collect_data_providers()
    if providers:
        permissions.require("data.provider", slug)
        with _lock:
            for item in providers:
                pname = str(item["name"])
                if pname in _data_providers and _data_providers[pname]["slug"] != slug:
                    raise ValueError(
                        f"data provider '{pname}' already registered by '{_data_providers[pname]['slug']}'"
                    )
                _data_providers[pname] = {
                    "slug": slug,
                    "name": pname,
                    "kind": item["kind"],
                    "handler": item["handler"],
                }

    # @job registrations (requires jobs.register; always disabled by default)
    jobs = instance.collect_jobs()
    if jobs:
        permissions.require("jobs.register", slug)
        with _lock:
            for item in jobs:
                jkey = f"{slug}:{item['job_id']}"
                _plugin_jobs[jkey] = {
                    "slug": slug,
                    "job_id": item["job_id"],
                    "schedule": item["schedule"],
                    "expr": item["expr"],
                    "trading_days_only": item["trading_days_only"],
                    "enabled_by_default": False,
                    "handler": item["handler"],
                }

    _register_agent_tools(manifest or {}, slug)


def _register_agent_tools(manifest: dict[str, Any], slug: str) -> None:
    """Expose a plugin's declared commands as agent tools (requires ``agent.tools``)."""
    entries = manifest.get("tools") or []
    if not isinstance(entries, list) or not entries:
        return
    from app.capabilities import registry as capabilities
    from app.capabilities.types import CapabilityMeta

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        cmd = str(entry.get("command") or "").strip()
        if not name or not cmd:
            continue
        meta = CapabilityMeta(
            category="plugin",
            mutates=bool(entry.get("mutates", True)),
            cost="moderate",
            timeout_s=float(entry.get("timeout_s") or 180),
        )
        try:
            capabilities.register(
                name,
                _tool_via_command(cmd),
                description=str(entry.get("description") or f"{slug}: {cmd}"),
                parameters=entry.get("parameters")
                or {"type": "object", "properties": {}, "required": []},
                meta=meta,
                source=f"plugin:{slug}",
            )
            with _lock:
                _tool_manifests[name] = (slug, dict(entry))
        except Exception as exc:  # noqa: BLE001 — one bad tool must not fail the plugin
            log.warning("plugin '%s': could not register tool '%s': %s", slug, name, exc)


def _tool_via_command(cmd: str):
    """A capability handler that dispatches through the command gate (permissions apply)."""

    def _call(args: dict[str, Any]) -> dict[str, Any]:
        return invoke_command(cmd, dict(args or {}))

    return _call


def _drop_agent_tools(slug: str) -> None:
    try:
        from app.capabilities import registry as capabilities

        capabilities.unregister_source(f"plugin:{slug}")
    except Exception:  # noqa: BLE001
        log.debug("could not unregister tools for plugin '%s'", slug, exc_info=True)


def _unload_locked(slug: str) -> bool:
    instance = _registry.pop(slug, None)
    if instance is None:
        return False
    for off in _subs.pop(slug, []):
        _quiet_off(off)
    for name in [n for n, (s, _, _) in _commands.items() if s == slug]:
        _commands.pop(name, None)
    _routers.pop(slug, None)
    _ui_specs.pop(slug, None)
    strat_names = _strategies.pop(slug, [])
    for pname in [k for k, v in _data_providers.items() if v.get("slug") == slug]:
        _data_providers.pop(pname, None)
    for jkey in [k for k, v in _plugin_jobs.items() if v.get("slug") == slug]:
        _plugin_jobs.pop(jkey, None)
    for tname in [k for k, (s, _) in _tool_manifests.items() if s == slug]:
        _tool_manifests.pop(tname, None)
    _unregister_strategies(strat_names)
    _drop_agent_tools(slug)
    _drop_modules(_modules.pop(slug, []))
    _ctxs.pop(slug, None)
    _manifests.pop(slug, None)
    try:
        instance.teardown()
    except Exception:  # noqa: BLE001
        log.exception("teardown() failed for plugin '%s'", slug)
    log.info("Unloaded plugin '%s'", slug)
    return True


def _quiet_off(off: Any) -> None:
    try:
        off()
    except Exception:  # noqa: BLE001
        log.exception("Unsubscribe callable failed during unload")


def _drop_modules(module_names: list[str]) -> None:
    for name in module_names:
        sys.modules.pop(name, None)


def _import_entrypoint(
    entrypoint: str, plugin_dir: Path, candidate: dict[str, Any]
) -> tuple[type[Plugin], list[str]]:
    """Import an ``"module:ClassName"`` entrypoint in a fresh synthetic package."""
    module_part, _, class_name = entrypoint.partition(":")
    module_part = module_part.strip()
    class_name = class_name.strip()

    slug_token = re.sub(r"\W+", "_", str(candidate["slug"]))
    digest = hashlib.sha1(str(plugin_dir.resolve()).encode("utf-8")).hexdigest()[:8]
    pkg_name = f"_axiom_ext_{slug_token}_{digest}"

    parts = [p for p in module_part.split(".") if p]
    chain = [pkg_name] + [".".join([pkg_name, *parts[: i + 1]]) for i in range(len(parts))]
    for name in chain:
        sys.modules.pop(name, None)

    init_py = plugin_dir / "__init__.py"
    if init_py.exists():
        spec = importlib.util.spec_from_file_location(
            pkg_name, init_py, submodule_search_locations=[str(plugin_dir)]
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot build import spec for plugin package at {plugin_dir}")
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = pkg
        spec.loader.exec_module(pkg)
    else:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(plugin_dir)]
        pkg.__package__ = pkg_name
        sys.modules[pkg_name] = pkg

    target: types.ModuleType | Any = pkg
    if parts:
        target = importlib.import_module(chain[-1])
    cls = getattr(target, class_name, None)
    if cls is None:
        raise ImportError(f"entrypoint {entrypoint!r}: no class {class_name!r} found")
    return cls, chain


__all__ = [
    "CtxFactory",
    "PLUGIN_DIR",
    "PluginContext",
    "all_manifests",
    "commands",
    "discover",
    "get_context",
    "get_data_providers",
    "get_manifest",
    "get_plugin",
    "get_plugin_jobs",
    "get_router",
    "get_tool_manifest",
    "get_ui_spec",
    "invoke_command",
    "live_slugs",
    "load_all",
    "mcp_export_tools",
    "plugin_report",
    "reset",
    "ui_nav_entries",
    "unload",
]
