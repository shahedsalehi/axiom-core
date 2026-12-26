"""Axiom Extension SDK v2.

Everything a plugin author touches lives here: the :class:`Plugin` base class,
the per-plugin :class:`PluginContext`, decorators (``@hook``, ``@command``,
``@strategy``, ``@data_provider``, ``@job``), :class:`PluginKV`,
:class:`PluginHTTP`, and manifest v1/v2 validation.

Usage (inside a plugin module):
    from app.ext.sdk import Plugin, PluginContext, command, hook

    class Notifier(Plugin):
        slug = "notifier"
        version = "1.0.0"
        description = "logs brief completion"
        permissions = ["events.subscribe"]

        def setup(self, ctx: PluginContext) -> None:
            self.ctx = ctx

        @hook("brief.completed")
        def on_brief(self, payload: dict) -> None:
            self.ctx.log.info("brief done: %s", payload)

        @command("ping")
        def ping(self, ctx: PluginContext, payload: dict) -> dict:
            return {"pong": True}
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.core import permissions
from app.core.events import EventBus, Unsubscribe, bus

log = logging.getLogger("axiom.ext.sdk")

Handler = Callable[[dict[str, Any]], Any]

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$")
SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)
ENTRYPOINT_RE = re.compile(r"^[A-Za-z_][\w.]*\s*:\s*[A-Za-z_][\w.]*$")
#: Agent-tool names declared by a plugin manifest. Lower snake_case, like core tools.
TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")

VALID_TIERS = ("core", "optional", "reference", "experimental")
DEFAULT_TIER = "optional"
VALID_SCHEMA_VERSIONS = (1, 2)
VALID_EVIDENCE_KINDS = ("metric", "series", "event", "filing", "simulation")
VALID_PROVIDER_KINDS = ("bars", "quotes", "news", "fundamentals", "events", "macro")
VALID_SETTING_TYPES = ("string", "integer", "number", "boolean", "enum")
VALID_JOB_SCHEDULES = ("cron", "interval")

HOOK_ATTR = "__axiom_hook__"
COMMAND_ATTR = "__axiom_command__"
COMMAND_PERM_ATTR = "__axiom_command_permission__"
STRATEGY_ATTR = "__axiom_strategy__"
DATA_PROVIDER_ATTR = "__axiom_data_provider__"
JOB_ATTR = "__axiom_job__"

DEFAULT_DATA_ROOT = Path(__file__).resolve().parents[3] / "data_cache" / "ext"


def hook(event_type: str) -> Callable[[Callable], Callable]:
    """Mark a ``Plugin`` method as a handler for ``event_type``."""
    if not isinstance(event_type, str) or not event_type.strip():
        raise ValueError("hook() needs a non-empty event name")

    def deco(fn: Callable) -> Callable:
        setattr(fn, HOOK_ATTR, event_type)
        return fn

    return deco


def command(name: str, *, permission: str | None = None) -> Callable[[Callable], Callable]:
    """Mark a ``Plugin`` method as an invocable command with the given name.

    Command methods receive ``(ctx, payload)`` and must return a dict; they
    become callable via ``loader.invoke_command(name, payload)``.
    Optionally specify ``permission`` to require a specific capability token.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("command() needs a non-empty command name")
    if permission is not None and (not isinstance(permission, str) or not permission.strip()):
        raise ValueError("command(permission=...) must be a non-empty string or None")

    def deco(fn: Callable) -> Callable:
        setattr(fn, COMMAND_ATTR, name)
        if permission is not None:
            setattr(fn, COMMAND_PERM_ATTR, permission.strip())
        return fn

    return deco


def strategy(
    name: str | None = None,
    *,
    label: str = "",
    params_schema: list[dict[str, Any]] | None = None,
) -> Callable[[Any], Any]:
    """Mark a ``Strategy`` subclass or factory method on a ``Plugin`` for registration."""
    def deco(target: Any) -> Any:
        setattr(
            target,
            STRATEGY_ATTR,
            {
                "name": name,
                "label": label,
                "params_schema": list(params_schema) if params_schema is not None else None,
            },
        )
        return target

    return deco


def data_provider(name: str, *, kind: str = "bars") -> Callable[[Callable], Callable]:
    """Mark a ``Plugin`` method as a read-only data provider adapter."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("data_provider() needs a non-empty name")
    if kind not in VALID_PROVIDER_KINDS:
        raise ValueError(f"data_provider kind must be one of {VALID_PROVIDER_KINDS} (got {kind!r})")

    def deco(fn: Callable) -> Callable:
        setattr(fn, DATA_PROVIDER_ATTR, {"name": name.strip(), "kind": kind})
        return fn

    return deco


def job(
    job_id: str,
    *,
    schedule: str = "cron",
    expr: str = "0 9 * * 1-5",
    trading_days_only: bool = False,
) -> Callable[[Callable], Callable]:
    """Mark a ``Plugin`` method as a scheduled job definition (always created disabled)."""
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("job() needs a non-empty job_id")
    if schedule not in VALID_JOB_SCHEDULES:
        raise ValueError(f"job schedule must be one of {VALID_JOB_SCHEDULES} (got {schedule!r})")
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("job() needs a non-empty schedule expr")

    def deco(fn: Callable) -> Callable:
        setattr(
            fn,
            JOB_ATTR,
            {
                "job_id": job_id.strip(),
                "schedule": schedule,
                "expr": expr.strip(),
                "trading_days_only": bool(trading_days_only),
            },
        )
        return fn

    return deco


class PluginKV:
    """Namespaced JSON key-value store backed by SQLite ``ext_plugin_kv``.

    Gated by ``files.write`` when executed inside a plugin context.
    """

    def __init__(self, slug: str, *, enforce_permissions: bool = False, db_target: Any = None) -> None:
        self._slug = slug
        self._enforce = enforce_permissions
        self._db_target = db_target

    def _check_write(self) -> None:
        if self._enforce or permissions.current_plugin.get() is not None:
            permissions.require("files.write", self._slug)

    def get(self, key: str, default: Any = None) -> Any:
        from app.ext import store

        return store.kv_get(self._slug, key, default, db_target=self._db_target)

    def set(self, key: str, value: Any) -> None:
        self._check_write()
        from app.ext import store

        store.kv_set(self._slug, key, value, db_target=self._db_target)

    def delete(self, key: str) -> bool:
        self._check_write()
        from app.ext import store

        return store.kv_delete(self._slug, key, db_target=self._db_target)

    def list_keys(self, prefix: str = "") -> list[str]:
        from app.ext import store

        return store.kv_list_keys(self._slug, prefix, db_target=self._db_target)


class PluginHTTP:
    """Audited outbound HTTP wrapper enforcing ``http.outbound`` and ``allowed_hosts``."""

    def __init__(self, slug: str, allowed_hosts: tuple[str, ...] = ()) -> None:
        self._slug = slug
        self._allowed_hosts = tuple(h.strip().lower() for h in allowed_hosts if h and h.strip())

    def _check(self, url: str) -> None:
        permissions.require("http.outbound", self._slug)
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise permissions.PermissionDenied(self._slug, f"http.outbound:{parsed.scheme or 'invalid'}")
        host = (parsed.hostname or "").lower()
        if not host:
            raise permissions.PermissionDenied(self._slug, "http.outbound:empty-host")
        if self._allowed_hosts and host not in self._allowed_hosts:
            raise permissions.PermissionDenied(self._slug, f"http.outbound:{host}")
        if not self._allowed_hosts:
            raise permissions.PermissionDenied(self._slug, f"http.outbound:{host}")

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        self._check(url)
        from app.data import http_client

        method_u = method.upper()
        kwargs.setdefault("timeout", 30)
        if method_u == "GET":
            return http_client.get(url, **kwargs)
        if method_u == "POST":
            return http_client.post(url, **kwargs)
        session = http_client.get_session() if hasattr(http_client, "get_session") else None
        if session is not None:
            return session.request(method_u, url, **kwargs)
        raise ValueError(f"unsupported HTTP method {method_u!r}")

    def get(self, url: str, **kwargs: Any) -> Any:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> Any:
        return self.request("POST", url, **kwargs)


class PluginContext:
    """Per-plugin view of Axiom: bus, logger, config, data dir, KV, HTTP, bars, auth, evidence."""

    def __init__(
        self,
        slug: str,
        *,
        config: dict[str, Any] | None = None,
        data_dir: Path | str | None = None,
        event_bus: EventBus | None = None,
        allowed_hosts: tuple[str, ...] | list[str] = (),
        enforce_permissions: bool = False,
        db_target: Any = None,
    ) -> None:
        self.slug = slug
        self.event_bus = event_bus or bus
        self.log = logging.getLogger(f"axiom.ext.plugins.{slug}")
        self.config = dict(config or {})
        self.data_dir = Path(data_dir) if data_dir else DEFAULT_DATA_ROOT / slug
        self.allowed_hosts = tuple(str(h).strip().lower() for h in (allowed_hosts or ()) if str(h).strip())
        self._enforce_permissions = enforce_permissions
        self._db_target = db_target
        self.kv = PluginKV(slug, enforce_permissions=enforce_permissions, db_target=db_target)
        self.http = PluginHTTP(slug, self.allowed_hosts)

    def _maybe_require(self, permission: str) -> None:
        if self._enforce_permissions or permissions.current_plugin.get() is not None:
            permissions.require(permission, self.slug)

    def subscribe(self, event_type: str, handler: Handler) -> Unsubscribe:
        """Register ``handler`` for ``event_type``; returns an unsubscribe callable."""
        return self.event_bus.subscribe(event_type, handler)

    def emit(self, event_type: str, payload: dict[str, Any]) -> list[Any]:
        """Publish ``payload`` on the bus; returns handler results (see EventBus.publish)."""
        if self._enforce_permissions:
            permissions.require("events.publish", self.slug)
        return self.event_bus.publish(event_type, payload)

    def ensure_data_dir(self) -> Path:
        """Create the plugin's data directory if needed; returns it."""
        if self._enforce_permissions:
            permissions.require("files.write", self.slug)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir

    def read_bars(
        self,
        symbol: str,
        *,
        start: str | None = None,
        end: str | None = None,
        interval: str = "1d",
    ) -> Any:
        """Read cached OHLCV bars for ``symbol`` (gated by ``market_data.read``)."""
        self._maybe_require("market_data.read")
        from app.data.local_cache import LocalCache

        cache = LocalCache()
        if interval == "1d":
            return cache.load(symbol, start=start, end=end)
        return cache.load_intraday(symbol, interval=interval)

    def record_evidence(self, packet: Any) -> dict[str, Any]:
        """Persist a typed evidence packet (gated by ``agent.tools``)."""
        self._maybe_require("agent.tools")
        from app.ext import evidence

        return evidence.store_packet(packet, db_target=self._db_target)

    def current_user(self, request: Any) -> dict[str, Any] | None:
        """Return the authenticated user dict for ``request``, or None."""
        from app.main import _current_user

        return _current_user(request)

    def require_admin(self, request: Any) -> Any:
        """Return a 403 JSONResponse if ``request`` is not an admin, else None."""
        from app.main import _admin_gate

        return _admin_gate(request)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"PluginContext(slug={self.slug!r}, data_dir={str(self.data_dir)!r})"


CommandFn = Callable[["PluginContext", dict[str, Any]], dict[str, Any]]


class Plugin:
    """Base class for axiom.ext plugins."""

    slug: str = ""
    version: str = "0.0.0"
    description: str = ""
    permissions: list[str] = []

    def setup(self, ctx: PluginContext) -> None:
        """Called once after instantiation, before hooks/routes/commands are registered."""

    def teardown(self) -> None:
        """Called once on unload; release resources, close files, etc."""

    def routes(self, ctx: PluginContext) -> Any | None:
        """Optional: return a FastAPI ``APIRouter`` mounted dynamically at ``/api/ext/{slug}/*``."""
        return None

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any] | None:
        """Optional: return a declarative UI dict rendered by Core's ``/ext/[slug]`` host."""
        return None

    def on_settings_changed(self, ctx: PluginContext) -> None:
        """Optional callback invoked after an admin updates plugin settings."""

    def collect_hooks(self) -> dict[str, list[Handler]]:
        """Gather @hook-decorated methods as ``{event_type: [bound handlers]}``."""
        out: dict[str, list[Handler]] = {}
        for fn in self._marked_fns(HOOK_ATTR):
            out.setdefault(str(getattr(fn, HOOK_ATTR)), []).append(fn.__get__(self, type(self)))
        return out

    def collect_commands(self) -> dict[str, CommandFn]:
        """Gather @command-decorated methods as ``{name: bound callable}``."""
        out: dict[str, CommandFn] = {}
        for fn in self._marked_fns(COMMAND_ATTR):
            out[str(getattr(fn, COMMAND_ATTR))] = fn.__get__(self, type(self))
        return out

    def collect_command_permissions(self) -> dict[str, str]:
        """Gather explicit permission tokens declared on ``@command(..., permission=...)``."""
        out: dict[str, str] = {}
        for fn in self._marked_fns(COMMAND_ATTR):
            perm = getattr(fn, COMMAND_PERM_ATTR, None)
            if perm:
                out[str(getattr(fn, COMMAND_ATTR))] = str(perm)
        return out

    def collect_strategies(self) -> list[tuple[type[Any], dict[str, Any]]]:
        """Gather @strategy-decorated Strategy subclasses or zero-arg factory methods."""
        out: list[tuple[type[Any], dict[str, Any]]] = []
        seen: set[int] = set()
        for klass in reversed(type(self).__mro__):
            for attr in vars(klass).values():
                raw = getattr(attr, "__func__", attr)
                if id(raw) in seen or not hasattr(raw, STRATEGY_ATTR):
                    continue
                seen.add(id(raw))
                meta = dict(getattr(raw, STRATEGY_ATTR))
                if isinstance(raw, type):
                    out.append((raw, meta))
                elif callable(raw):
                    produced = raw.__get__(self, type(self))()
                    if isinstance(produced, type):
                        out.append((produced, meta))
        return out

    def collect_data_providers(self) -> list[dict[str, Any]]:
        """Gather @data_provider-decorated methods."""
        out: list[dict[str, Any]] = []
        for fn in self._marked_fns(DATA_PROVIDER_ATTR):
            meta = dict(getattr(fn, DATA_PROVIDER_ATTR))
            out.append({**meta, "handler": fn.__get__(self, type(self))})
        return out

    def collect_jobs(self) -> list[dict[str, Any]]:
        """Gather @job-decorated methods."""
        out: list[dict[str, Any]] = []
        for fn in self._marked_fns(JOB_ATTR):
            meta = dict(getattr(fn, JOB_ATTR))
            out.append({**meta, "handler": fn.__get__(self, type(self))})
        return out

    def _marked_fns(self, marker: str) -> list[Callable]:
        """Collect distinct functions carrying ``marker`` across the MRO (base first)."""
        found: list[Callable] = []
        seen: set[int] = set()
        for klass in reversed(type(self).__mro__):
            for attr in vars(klass).values():
                fn = getattr(attr, "__func__", attr)
                if not callable(fn) or id(fn) in seen or not hasattr(fn, marker):
                    continue
                seen.add(id(fn))
                found.append(fn)
        return found


def _validate_settings_schema(schema: Any, problems: list[str]) -> None:
    if not isinstance(schema, dict):
        problems.append(f"'settings_schema' must be an object (got {type(schema).__name__})")
        return
    for key, spec in schema.items():
        where = f"settings_schema.{key}"
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key):
            problems.append(f"{where}: key must be lower_snake_case")
        if not isinstance(spec, dict):
            problems.append(f"{where} must be an object")
            continue
        stype = spec.get("type", "string")
        if stype not in VALID_SETTING_TYPES:
            problems.append(f"{where}.type must be one of {VALID_SETTING_TYPES} (got {stype!r})")
        if stype == "enum" and (not isinstance(spec.get("options"), list) or not spec["options"]):
            problems.append(f"{where}.options must be a non-empty list for enum settings")
        if "secret" in spec and not isinstance(spec["secret"], bool):
            problems.append(f"{where}.secret must be true or false")


def validate_manifest(manifest: Any) -> dict[str, Any]:
    """Validate a ``plugin.json`` payload (v1 or v2); returns it unchanged or raises ValueError."""
    problems: list[str] = []
    if not isinstance(manifest, dict):
        raise ValueError(f"plugin manifest must be an object/dict, got {type(manifest).__name__}")

    sv = manifest.get("schema_version")
    if sv is not None and sv not in VALID_SCHEMA_VERSIONS:
        problems.append(f"'schema_version' must be 1 or 2 when present (got {sv!r})")

    slug = manifest.get("slug")
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        problems.append(f"'slug' must be lowercase [a-z0-9_-] (got {slug!r})")

    version = manifest.get("version")
    if not isinstance(version, str) or not SEMVER_RE.match(version):
        problems.append(f"'version' must be semver MAJOR.MINOR.PATCH (got {version!r})")

    if not isinstance(manifest.get("description"), str):
        problems.append(f"'description' must be a string (got {manifest.get('description')!r})")

    entrypoint = manifest.get("entrypoint")
    if not isinstance(entrypoint, str) or not ENTRYPOINT_RE.match(entrypoint):
        problems.append(f"'entrypoint' must look like 'module:ClassName' (got {entrypoint!r})")

    perms = manifest.get("permissions")
    if not isinstance(perms, list) or not all(isinstance(p, str) and p.strip() for p in perms):
        problems.append(f"'permissions' must be a list of non-empty strings (got {perms!r})")

    min_ver = manifest.get("axiom_min_version")
    if min_ver is not None and (not isinstance(min_ver, str) or not SEMVER_RE.match(min_ver)):
        problems.append(f"'axiom_min_version' must be semver or omitted (got {min_ver!r})")

    tier = manifest.get("tier")
    if tier is not None and tier not in VALID_TIERS:
        problems.append(f"'tier' must be one of {VALID_TIERS} when present (got {tier!r})")

    allowed_hosts = manifest.get("allowed_hosts")
    if allowed_hosts is not None:
        if not isinstance(allowed_hosts, list) or not all(
            isinstance(h, str) and h.strip() and "://" not in h and "/" not in h
            for h in allowed_hosts
        ):
            problems.append("'allowed_hosts' must be a list of bare hostnames (no scheme or path)")

    for list_field in ("requires_plugins", "optional_extras"):
        val = manifest.get(list_field)
        if val is not None and (not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val)):
            problems.append(f"'{list_field}' must be a list of non-empty strings")

    if "license" in manifest and (not isinstance(manifest["license"], str) or not manifest["license"].strip()):
        problems.append("'license' must be a non-empty string when present")

    if "settings_schema" in manifest and manifest["settings_schema"] is not None:
        _validate_settings_schema(manifest["settings_schema"], problems)

    if "ui" in manifest and manifest["ui"] is not None:
        from app.ext.ui_schema import validate_ui_manifest

        problems.extend(validate_ui_manifest(manifest["ui"]))

    tools = manifest.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            problems.append(f"'tools' must be a list (got {type(tools).__name__})")
        else:
            seen: set[str] = set()
            for i, entry in enumerate(tools):
                where = f"tools[{i}]"
                if not isinstance(entry, dict):
                    problems.append(f"{where} must be an object")
                    continue
                name = entry.get("name")
                if not isinstance(name, str) or not TOOL_NAME_RE.match(name):
                    problems.append(f"{where}.name must be lower_snake_case (got {name!r})")
                elif name in seen:
                    problems.append(f"{where}.name {name!r} is declared twice")
                else:
                    seen.add(name)
                if not isinstance(entry.get("description"), str) or not entry.get("description"):
                    problems.append(f"{where}.description must be a non-empty string")
                cmd = entry.get("command")
                if not isinstance(cmd, str) or not cmd.strip():
                    problems.append(f"{where}.command must name one of the plugin's commands")
                params = entry.get("parameters")
                if params is not None and not isinstance(params, dict):
                    problems.append(f"{where}.parameters must be an object when present")
                mutates = entry.get("mutates")
                if mutates is not None and not isinstance(mutates, bool):
                    problems.append(f"{where}.mutates must be true or false when present")
                mcp_export = entry.get("mcp_export")
                if mcp_export is not None and not isinstance(mcp_export, bool):
                    problems.append(f"{where}.mcp_export must be true or false when present")
                timeout_s = entry.get("timeout_s")
                if timeout_s is not None and (
                    isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0
                ):
                    problems.append(f"{where}.timeout_s must be a positive number when present")
                ev = entry.get("evidence")
                if ev is not None:
                    if not isinstance(ev, dict):
                        problems.append(f"{where}.evidence must be an object when present")
                    elif ev.get("kind") not in VALID_EVIDENCE_KINDS:
                        problems.append(
                            f"{where}.evidence.kind must be one of {VALID_EVIDENCE_KINDS} (got {ev.get('kind')!r})"
                        )

    if problems:
        raise ValueError("invalid plugin manifest: " + "; ".join(problems))
    return manifest
