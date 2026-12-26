"""Plugin authoring from a conversation: list, validate, scaffold.

A plugin is Python running inside the server process, so this module is deliberately
*conservative*:

* scaffolding is a **proposal** (the code-level tier). Approving writes the package and
  lands it **disabled** — enabling is a separate, human act;
* the generated package carries a manifest that ``validate_manifest`` accepts, a test, and
  a README, because a scaffold that does not run is worse than no scaffold;
* nothing here enables, installs or executes anything.
"""

from __future__ import annotations

import json
import logging
import re
import shutil as _shutil
from pathlib import Path as _Path
from typing import Any

from ...agent import proposals
from ...ext import sdk
from ...ext.sdk import SLUG_RE

log = logging.getLogger("axiom.agent.tools.plugins")

DEFAULT_PERMISSIONS = ["events.subscribe"]


def _plugin_roots() -> Any:
    from ...core import plugin_registry

    return plugin_registry.plugins_root()


def _class_name(slug: str) -> str:
    return "".join(part.capitalize() for part in re.split(r"[^a-zA-Z0-9]+", slug) if part) + "Plugin"


def _module_name(slug: str) -> str:
    return slug.replace("-", "_")


def _commands_of(args: dict[str, Any]) -> list[dict[str, str]]:
    raw = args.get("commands") or []
    out: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            name = item.strip()
            description = f"Run {name}."
        elif isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            description = str(item.get("description") or f"Run {name}.").strip()
        else:
            continue
        if name and re.fullmatch(r"[a-z][a-z0-9_]{1,40}", name):
            out.append({"name": name, "description": description})
    return out


def _hooks_of(args: dict[str, Any]) -> list[str]:
    raw = args.get("hooks") or []
    out = []
    for item in raw:
        name = str(item or "").strip()
        if name and re.fullmatch(r"[a-z][a-z0-9_.]{1,60}", name):
            out.append(name)
    return out


def t_plugin_list(args: dict[str, Any]) -> dict[str, Any]:
    """List installed extension plugins: tier, version, live state, and what they expose.

    Read-only. A plugin tool is only callable when the plugin is enabled and its manifest
    granted the `agent.tools` permission, so "installed" is not the same as "available".
    """
    from ...core import plugin_registry

    try:
        rows = plugin_registry.list_local_plugins()
        live = plugin_registry.live_slugs()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"could not list plugins: {exc}"}
    for row in rows:
        row["loaded"] = row["slug"] in live
    return {"ok": True, "count": len(rows), "plugins": rows}


def t_plugin_validate(args: dict[str, Any]) -> dict[str, Any]:
    """Validate a plugin manifest before creating one (or validate an installed package).

    Pass `manifest` (a JSON object) or `slug` (an installed package). Returns
    ``{ok, errors, manifest}`` — every problem at once, like the installer does.
    """
    manifest = args.get("manifest")
    if manifest is None:
        slug = str(args.get("slug") or "").strip()
        if not slug:
            return {"ok": False, "errors": ["pass `manifest` or `slug`"]}
        path = _plugin_roots() / slug / "plugin.json"
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "errors": [f"could not read {path}: {exc}"]}
    try:
        sdk.validate_manifest(manifest)
    except ValueError as exc:
        return {"ok": False, "errors": [str(exc)], "manifest": manifest}
    return {"ok": True, "errors": [], "manifest": manifest}


def t_plugin_scaffold(args: dict[str, Any]) -> dict[str, Any]:
    """PROPOSE creating a plugin package from a description (code-level; needs approval).

    The generated package is a real one: `plugin.json`, a `Plugin` subclass with the
    declared commands/hooks, a manifest test and a README. It lands **disabled**, so
    nothing runs until someone enables it on the Marketplace page.
    """
    from ...capabilities.policy import level_allows

    from ...agent.config import AgentConfig

    level = AgentConfig().self_config()
    if not level_allows(level, "code"):
        return {
            "ok": False,
            "error": (
                f"self-configuration is '{level}'; writing plugin code needs 'code'. "
                "Raise it in Settings, then ask again."
            ),
        }
    slug = str(args.get("slug") or "").strip().lower().replace(" ", "-")
    if not SLUG_RE.match(slug):
        return {
            "ok": False,
            "error": "slug must be lower-case letters, digits, '-' or '_' (e.g. 'earnings-alert')",
        }
    root = _plugin_roots()
    if (root / slug).exists():
        return {"ok": False, "error": f"plugins/{slug} already exists"}
    description = str(args.get("description") or "").strip()
    if not description:
        return {"ok": False, "error": "description is required"}
    commands = _commands_of(args)
    hooks = _hooks_of(args)
    # Declaring a command as an agent tool is opt-in and needs the `agent.tools` permission.
    expose = bool(args.get("expose_tools", True)) and bool(commands)
    permissions = list(dict.fromkeys(
        DEFAULT_PERMISSIONS + (["agent.tools"] if expose else [])
    ))
    plan = {
        "slug": slug,
        "description": description,
        "commands": commands,
        "hooks": hooks,
        "permissions": permissions,
        "expose_tools": expose,
        "tier": str(args.get("tier") or "optional"),
    }
    manifest = _manifest(plan)
    try:
        sdk.validate_manifest(manifest)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    summary = (
        f"create plugin '{slug}' with "
        + (f"{len(commands)} command(s)" if commands else "no commands")
        + (f", {len(hooks)} hook(s)" if hooks else "")
        + (", exposing them as agent tools" if expose else "")
        + " — it will land disabled"
    )
    return proposals.propose(
        _session(),
        _session_id(),
        tool="plugin_scaffold",
        args={"plan": plan},
        summary=summary,
    )


def _session() -> Any:
    from ...agent.store import session_store

    return session_store()


def _session_id() -> str:
    try:
        from ...audit.context import current_context

        return str(current_context().session_id or "")
    except Exception:  # noqa: BLE001
        return ""


def _manifest(plan: dict[str, Any]) -> dict[str, Any]:
    slug = plan["slug"]
    manifest: dict[str, Any] = {
        "slug": slug,
        "version": "0.1.0",
        "description": plan["description"],
        "entrypoint": f"{_module_name(slug)}:{_class_name(slug)}",
        "permissions": plan["permissions"],
        "tier": plan["tier"],
    }
    if plan["expose_tools"]:
        manifest["tools"] = [
            {
                "name": f"{_module_name(slug)}_{cmd['name']}",
                "description": cmd["description"],
                "command": cmd["name"],
                "parameters": {"type": "object", "properties": {}, "required": []},
                "mutates": True,
            }
            for cmd in plan["commands"]
        ]
    return manifest


def _plugin_source(plan: dict[str, Any]) -> str:
    slug = plan["slug"]
    cls = _class_name(slug)
    lines = [
        f'"""{plan["description"]}',
        "",
        f"Generated by Axiom's plugin scaffold (slug: {slug}). It lands disabled: review it,",
        "run the test, then enable it on the Marketplace page.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        "from app.ext.sdk import Plugin, PluginContext, command, hook",
        "",
        "",
        f"class {cls}(Plugin):",
        f'    slug = "{slug}"',
        '    version = "0.1.0"',
        f'    description = {plan["description"]!r}',
        f"    permissions = {plan['permissions']!r}",
        "",
        "    def setup(self, ctx: PluginContext) -> None:",
        "        self.ctx = ctx",
        "",
        "    def teardown(self) -> None:",
        '        self.ctx = None  # type: ignore[assignment]',
    ]
    for event in plan["hooks"]:
        lines += [
            "",
            f'    @hook("{event}")',
            "    def on_event(self, payload: dict[str, Any]) -> None:",
            '        self.ctx.log.info("%s: %s", "' + event + '", payload)',
        ]
    for cmd in plan["commands"]:
        lines += [
            "",
            f'    @command("{cmd["name"]}")',
            "    def " + cmd["name"] + "(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:",
            f'        """{cmd["description"]}"""',
            '        return {"ok": True, "command": "' + cmd["name"] + '", "payload": payload}',
        ]
    return "\n".join(lines) + "\n"


def _plugin_test(plan: dict[str, Any]) -> str:
    slug = plan["slug"]
    module = _module_name(slug)
    cls = _class_name(slug)
    return (
        '"""Generated smoke test: the package imports and its manifest is valid."""\n'
        "\n"
        "from __future__ import annotations\n"
        "\n"
        "import json\n"
        "from pathlib import Path\n"
        "\n"
        "from app.ext.sdk import validate_manifest\n"
        f"from plugins.{module}.{module} import {cls}\n"
        "\n"
        "\n"
        "def test_manifest_is_valid():\n"
        "    manifest = json.loads((Path(__file__).parent / 'plugin.json').read_text())\n"
        "    validate_manifest(manifest)\n"
        "\n"
        "\n"
        f"def test_the_plugin_constructs():\n"
        f"    plugin = {cls}()\n"
        f"    assert plugin.slug == '{slug}'\n"
    )


def _plugin_readme(plan: dict[str, Any]) -> str:
    commands = "\n".join(f"- `{c['name']}` — {c['description']}" for c in plan["commands"])
    hooks = "\n".join(f"- `{h}`" for h in plan["hooks"])
    slug = plan["slug"]
    return (
        f"# {slug}\n\n{plan['description']}\n\n"
        "## Commands\n\n" + (commands or "_none_") + "\n\n"
        "## Hooks\n\n" + (hooks or "_none_") + "\n\n"
        "## Install\n\nThis package was generated **disabled**. Review the code, run its test, "
        f"then enable it on the Marketplace page (`POST /api/plugins/{slug}/enable`).\n"
    )


def _apply_scaffold(args: dict[str, Any]) -> dict[str, Any]:
    """The approved form: write the package, validate it, and disable it."""
    from ...core import io_utils, plugin_registry

    plan = dict(args.get("plan") or {})
    slug = str(plan.get("slug") or "")
    if not SLUG_RE.match(slug):
        raise ValueError("invalid slug")
    root = _plugin_roots()
    if (root / slug).exists():
        raise ValueError(f"plugins/{slug} already exists")
    directory = root / slug
    directory.mkdir(parents=True, exist_ok=False)
    manifest = _manifest(plan)
    sdk.validate_manifest(manifest)
    module = _module_name(slug)
    io_utils.atomic_write_text(directory / "plugin.json", json.dumps(manifest, indent=2) + "\n")
    io_utils.atomic_write_text(directory / f"{module}.py", _plugin_source(plan))
    io_utils.atomic_write_text(directory / f"test_{module}.py", _plugin_test(plan))
    io_utils.atomic_write_text(directory / "README.md", _plugin_readme(plan))
    # Land disabled: creating code is not permission to run it.
    plugin_registry.add_disabled(root, slug)
    return {
        "slug": slug,
        "path": str(directory),
        "enabled": False,
        "files": ["plugin.json", f"{module}.py", f"test_{module}.py", "README.md"],
        "tools": [t["name"] for t in manifest.get("tools") or []],
        "next": "review the code, run its test, then enable it on the Marketplace page",
    }


proposals.register_applier("plugin_scaffold", _apply_scaffold)


# ------------------------------------------- v2 authoring & verify harness ---


def _staging_root() -> _Path:
    root = _plugin_roots().parent / "data_cache" / "ext_staging"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _safe_staging_dir(slug: str) -> _Path:
    clean = str(slug or "").strip().lower()
    if not SLUG_RE.match(clean):
        raise ValueError("slug must be lower-case letters, digits, '-' or '_'")
    root = _staging_root().resolve()
    target = (root / clean).resolve()
    if target.parent != root:
        raise ValueError("invalid staging path")
    return target


def _safe_rel_file(base: _Path, rel_path: str) -> _Path:
    rel = str(rel_path or "").strip().replace("\\", "/")
    if not rel or rel.startswith("/") or ":" in rel.split("/")[0]:
        raise ValueError(f"path must be relative inside staging dir (got {rel_path!r})")
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"path traversal is not allowed (got {rel_path!r})")
    if parts[-1].startswith(".env"):
        raise ValueError("writing .env files inside plugins is not allowed")
    base_res = base.resolve()
    dest = (base_res / rel).resolve()
    if base_res not in dest.parents:
        raise ValueError("resolved path escapes staging directory")
    if dest.is_symlink():
        raise ValueError("refusing to write through a symlink")
    return dest


def _require_code_level() -> str | None:
    from ...agent.config import AgentConfig
    from ...capabilities.policy import level_allows

    level = AgentConfig().self_config()
    if not level_allows(level, "code"):
        return (
            f"self-configuration is '{level}'; plugin authoring requires 'code'. "
            "Raise it in Settings, then ask again."
        )
    return None


def _template_files(slug: str, description: str, template: str) -> dict[str, str]:
    mod = _module_name(slug)
    cls = _class_name(slug)
    perms = ["events.subscribe"]
    manifest: dict[str, Any] = {
        "schema_version": 2,
        "slug": slug,
        "version": "0.1.0",
        "description": description,
        "entrypoint": f"{mod}:{cls}",
        "permissions": perms,
        "tier": "optional",
    }
    if template == "strategy":
        perms.append("strategy.register")
        source = (
            f'"""Causal strategy plugin: {slug}."""\n\n'
            "import pandas as pd\n"
            "from app.engine.strategies import Strategy\n"
            "from app.ext.sdk import Plugin, PluginContext, strategy\n\n\n"
            f"class {cls}(Plugin):\n"
            f'    slug = "{slug}"\n'
            '    version = "0.1.0"\n'
            f'    description = {description!r}\n'
            f"    permissions = {perms!r}\n\n"
            "    def setup(self, ctx: PluginContext) -> None:\n"
            "        self.ctx = ctx\n\n"
            f'    @strategy(name="{mod}_signal", label="{slug}")\n'
            "    def make_strategy(self):\n"
            "        class _SignalStrategy(Strategy):\n"
            f'            name = "{mod}_signal"\n'
            f'            label = "{slug}"\n'
            '            params_schema = [{"key": "window", "type": "int", "default": 10, "min": 2}]\n\n'
            "            def generate_signals(self, df: pd.DataFrame) -> pd.Series:\n"
            '                w = int(self.params.get("window", 10))\n'
            '                ma = df["Close"].rolling(w).mean()\n'
            '                sig = (df["Close"] > ma).astype(float).where(ma.notna(), 0.0)\n'
            "                return sig\n\n"
            "        return _SignalStrategy\n"
        )
        test = (
            "import json\n"
            "from pathlib import Path\n"
            "import numpy as np\n"
            "import pandas as pd\n"
            "from app.ext.sdk import validate_manifest\n"
            f"from {mod} import {cls}\n\n\n"
            "def test_manifest_and_causal_strategy():\n"
            "    manifest = json.loads((Path(__file__).parent / 'plugin.json').read_text(encoding='utf-8'))\n"
            "    validate_manifest(manifest)\n"
            f"    s_cls = {cls}().collect_strategies()[0][0]\n"
            "    df = pd.DataFrame({'Close': np.linspace(100, 120, 60)})\n"
            "    full = s_cls().generate_signals(df)\n"
            "    part = s_cls().generate_signals(df.iloc[:40].copy())\n"
            "    assert np.allclose(full.iloc[:40], part, equal_nan=True)\n"
        )
    elif template == "ui":
        perms.extend(["routes.mount", "ui.panel"])
        manifest["ui"] = {
            "label": slug.replace("_", " ").replace("-", " ").title(),
            "icon": "puzzle",
            "views": [{"id": "main", "title": "Overview", "data_endpoint": "GET /status"}],
        }
        source = (
            f'"""Declarative UI plugin: {slug}."""\n\n'
            "from fastapi import APIRouter\n"
            "from app.ext.sdk import Plugin, PluginContext\n\n\n"
            f"class {cls}(Plugin):\n"
            f'    slug = "{slug}"\n'
            '    version = "0.1.0"\n'
            f'    description = {description!r}\n'
            f"    permissions = {perms!r}\n\n"
            "    def setup(self, ctx: PluginContext) -> None:\n"
            "        self.ctx = ctx\n\n"
            "    def routes(self, ctx: PluginContext) -> APIRouter:\n"
            "        r = APIRouter()\n\n"
            '        @r.get("/status")\n'
            "        def status():\n"
            f'            return {{"ok": True, "slug": "{slug}"}}\n\n'
            "        return r\n\n"
            "    def ui_spec(self, ctx: PluginContext) -> dict:\n"
            "        return {\n"
            f'            "title": {slug!r},\n'
            f'            "subtitle": {description!r},\n'
            '            "views": [\n'
            "                {\n"
            '                    "id": "main",\n'
            '                    "title": "Overview",\n'
            '                    "data_endpoint": "GET /status",\n'
            '                    "blocks": [\n'
            '                        {"type": "stat_grid", "items": [{"label": "Status", "value": "OK", "status": "gain"}]}\n'
            "                    ],\n"
            "                }\n"
            "            ],\n"
            "        }\n"
        )
        test = (
            "import json\n"
            "from pathlib import Path\n"
            "from app.ext.sdk import PluginContext, validate_manifest\n"
            "from app.ext.ui_schema import validate_ui_spec\n"
            f"from {mod} import {cls}\n\n\n"
            "def test_manifest_and_ui_spec(tmp_path):\n"
            "    manifest = json.loads((Path(__file__).parent / 'plugin.json').read_text(encoding='utf-8'))\n"
            "    validate_manifest(manifest)\n"
            f"    inst = {cls}()\n"
            f"    ctx = PluginContext('{slug}', data_dir=tmp_path)\n"
            "    validate_ui_spec(inst.ui_spec(ctx))\n"
        )
    elif template == "provider":
        perms.extend(["data.provider", "agent.tools"])
        manifest["tools"] = [
            {
                "name": f"{mod}_lookup",
                "description": f"Lookup data from {slug}.",
                "command": "lookup",
                "parameters": {"type": "object", "properties": {"symbol": {"type": "string"}}},
                "mutates": False,
                "mcp_export": False,
                "evidence": {
                    "kind": "metric",
                    "symbol_field": "symbol",
                    "metric_field": "metric",
                    "value_field": "value",
                    "unit": "unitless",
                    "calibrated": True,
                },
            }
        ]
        source = (
            f'"""Data provider plugin: {slug}."""\n\n'
            "from app.ext.sdk import Plugin, PluginContext, command, data_provider\n\n\n"
            f"class {cls}(Plugin):\n"
            f'    slug = "{slug}"\n'
            '    version = "0.1.0"\n'
            f'    description = {description!r}\n'
            f"    permissions = {perms!r}\n\n"
            "    def setup(self, ctx: PluginContext) -> None:\n"
            "        self.ctx = ctx\n\n"
            f'    @data_provider("{mod}", kind="events")\n'
            "    def fetch(self, symbol: str) -> list[dict]:\n"
            "        return []\n\n"
            '    @command("lookup", permission="agent.tools")\n'
            "    def lookup(self, ctx: PluginContext, payload: dict) -> dict:\n"
            '        sym = str(payload.get("symbol") or "SPY").upper()\n'
            '        return {"ok": True, "symbol": sym, "metric": "sample", "value": 0.0, "unit": "unitless"}\n'
        )
        test = (
            "import json\n"
            "from pathlib import Path\n"
            "from app.ext.sdk import PluginContext, validate_manifest\n"
            f"from {mod} import {cls}\n\n\n"
            "def test_manifest_and_lookup(tmp_path):\n"
            "    manifest = json.loads((Path(__file__).parent / 'plugin.json').read_text(encoding='utf-8'))\n"
            "    validate_manifest(manifest)\n"
            f"    inst = {cls}()\n"
            f"    ctx = PluginContext('{slug}', data_dir=tmp_path)\n"
            "    res = inst.lookup(ctx, {'symbol': 'AAPL'})\n"
            "    assert res['symbol'] == 'AAPL'\n"
        )
    else:
        perms.append("agent.tools")
        manifest["tools"] = [
            {
                "name": f"{mod}_run",
                "description": description,
                "command": "run",
                "parameters": {"type": "object", "properties": {}},
                "mutates": False,
                "mcp_export": False,
            }
        ]
        source = (
            f'"""Tool plugin: {slug}."""\n\n'
            "from app.ext.sdk import Plugin, PluginContext, command\n\n\n"
            f"class {cls}(Plugin):\n"
            f'    slug = "{slug}"\n'
            '    version = "0.1.0"\n'
            f'    description = {description!r}\n'
            f"    permissions = {perms!r}\n\n"
            "    def setup(self, ctx: PluginContext) -> None:\n"
            "        self.ctx = ctx\n\n"
            '    @command("run", permission="agent.tools")\n'
            "    def run(self, ctx: PluginContext, payload: dict) -> dict:\n"
            '        return {"ok": True, "slug": self.slug, "echo": payload}\n'
        )
        test = (
            "import json\n"
            "from pathlib import Path\n"
            "from app.ext.sdk import PluginContext, validate_manifest\n"
            f"from {mod} import {cls}\n\n\n"
            "def test_manifest_and_run(tmp_path):\n"
            "    manifest = json.loads((Path(__file__).parent / 'plugin.json').read_text(encoding='utf-8'))\n"
            "    validate_manifest(manifest)\n"
            f"    inst = {cls}()\n"
            f"    ctx = PluginContext('{slug}', data_dir=tmp_path)\n"
            "    assert inst.run(ctx, {'x': 1})['ok'] is True\n"
        )

    readme = (
        f"# {slug}\n\n{description}\n\n"
        f"Template: `{template}`\n\n"
        "## Verify\n\n```bash\n"
        f"axiom plugin verify data_cache/ext_staging/{slug} --strict\n```\n"
    )
    return {
        "__init__.py": f'"""Axiom plugin package: {slug}."""\n\nfrom .{mod} import {cls}\n\n__all__ = ["{cls}"]\n',
        "plugin.json": json.dumps(manifest, indent=2) + "\n",
        f"{mod}.py": source,
        f"test_{mod}.py": test,
        "README.md": readme,
    }


def t_plugin_draft_init(args: dict[str, Any]) -> dict[str, Any]:
    """Create a staged plugin draft under ``data_cache/ext_staging/<slug>/``."""
    denied = _require_code_level()
    if denied:
        return {"ok": False, "error": denied}
    slug = str(args.get("slug") or "").strip().lower().replace(" ", "-")
    description = str(args.get("description") or "").strip() or f"Draft plugin {slug}"
    template = str(args.get("template") or "tool").strip().lower()
    if template not in ("tool", "strategy", "provider", "ui"):
        return {"ok": False, "error": "template must be one of: tool, strategy, provider, ui"}
    try:
        staging = _safe_staging_dir(slug)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if staging.exists() and not args.get("overwrite"):
        return {"ok": False, "error": f"staging draft '{slug}' already exists (pass overwrite=true)"}
    staging.mkdir(parents=True, exist_ok=True)
    files = _template_files(slug, description, template)
    for rel, content in files.items():
        dest = _safe_rel_file(staging, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    return {
        "ok": True,
        "slug": slug,
        "template": template,
        "staging_dir": str(staging),
        "files": sorted(files.keys()),
    }


def t_plugin_draft_write(args: dict[str, Any]) -> dict[str, Any]:
    """Write or update one file inside ``data_cache/ext_staging/<slug>/`` (invalidates receipt)."""
    denied = _require_code_level()
    if denied:
        return {"ok": False, "error": denied}
    try:
        staging = _safe_staging_dir(str(args.get("slug") or ""))
        if not staging.is_dir():
            return {"ok": False, "error": "staging draft does not exist; call plugin_draft_init first"}
        dest = _safe_rel_file(staging, str(args.get("path") or ""))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    content = args.get("content")
    if not isinstance(content, str):
        return {"ok": False, "error": "content must be a UTF-8 string"}
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    # Modifying any file invalidates a previously issued verification receipt.
    receipt = staging / "verification_receipt.json"
    if receipt.exists():
        receipt.unlink(missing_ok=True)
    return {"ok": True, "slug": staging.name, "path": str(dest.relative_to(staging).as_posix()), "bytes": len(content)}


def t_plugin_draft_read(args: dict[str, Any]) -> dict[str, Any]:
    """List files in a staging draft, or read one file's text content."""
    try:
        staging = _safe_staging_dir(str(args.get("slug") or ""))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not staging.is_dir():
        return {"ok": False, "error": f"staging draft '{staging.name}' not found"}
    rel = str(args.get("path") or "").strip()
    if not rel:
        files = sorted(
            p.relative_to(staging).as_posix()
            for p in staging.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        )
        return {"ok": True, "slug": staging.name, "files": files}
    try:
        target = _safe_rel_file(staging, rel)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not target.is_file():
        return {"ok": False, "error": f"file '{rel}' not found in draft '{staging.name}'"}
    return {"ok": True, "slug": staging.name, "path": rel, "content": target.read_text(encoding="utf-8")}


def t_plugin_verify(args: dict[str, Any]) -> dict[str, Any]:
    """Run ``app.ext.verifier`` in an isolated subprocess on a staged draft."""
    denied = _require_code_level()
    if denied:
        return {"ok": False, "error": denied}
    from ...ext import verifier

    slug = str(args.get("slug") or "").strip()
    try:
        staging = _safe_staging_dir(slug)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not staging.is_dir():
        return {"ok": False, "error": f"staging draft '{staging.name}' not found"}
    strict = bool(args.get("strict", True))
    return verifier.verify_plugin(staging, strict=strict, write_receipt=True)


def t_plugin_dry_run(args: dict[str, Any]) -> dict[str, Any]:
    """Run a staged plugin's ``@command`` inside an isolated subprocess against mock context."""
    denied = _require_code_level()
    if denied:
        return {"ok": False, "error": denied}
    from ...ext import verifier

    try:
        staging = _safe_staging_dir(str(args.get("slug") or ""))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not staging.is_dir():
        return {"ok": False, "error": f"staging draft '{staging.name}' not found"}
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        return {"ok": False, "error": "command name is required"}
    payload = args.get("payload") if isinstance(args.get("payload"), dict) else {}
    return verifier.dry_run_plugin_command(staging, cmd, payload)


def t_plugin_propose_install(args: dict[str, Any]) -> dict[str, Any]:
    """Propose copying a VERIFIED staging draft into ``plugins/<slug>/`` disabled.

    Refuses unless ``verification_receipt.json`` exists, passed, and matches
    the live SHA-256 tree digest of the staging directory.
    """
    denied = _require_code_level()
    if denied:
        return {"ok": False, "error": denied}
    from ...ext import verifier

    try:
        staging = _safe_staging_dir(str(args.get("slug") or ""))
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if not staging.is_dir():
        return {"ok": False, "error": f"staging draft '{staging.name}' not found"}
    receipt_path = staging / verifier.RECEIPT_FILE
    if not receipt_path.is_file():
        return {"ok": False, "error": "no verification_receipt.json — run plugin_verify first"}
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"unreadable verification receipt: {exc}"}
    if not receipt.get("ok"):
        return {"ok": False, "error": "verification failed — fix errors and re-run plugin_verify"}
    current_digest = verifier.compute_tree_digest(staging)
    if receipt.get("sha256_tree") != current_digest:
        return {
            "ok": False,
            "error": "staging files changed since verification receipt was issued — re-run plugin_verify",
        }
    root = _plugin_roots()
    if (root / staging.name).exists() and not args.get("overwrite"):
        return {"ok": False, "error": f"plugins/{staging.name} already exists"}

    files = sorted(
        p.relative_to(staging).as_posix()
        for p in staging.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    )
    summary = (
        f"install verified plugin '{staging.name}' v{receipt.get('version')} "
        f"(sha256 {current_digest[:12]}, {len(files)} files) — lands disabled"
    )
    return proposals.propose(
        _session(),
        _session_id(),
        tool="plugin_propose_install",
        args={
            "slug": staging.name,
            "sha256_tree": current_digest,
            "overwrite": bool(args.get("overwrite", False)),
        },
        summary=summary,
    )


def _apply_staged_install(args: dict[str, Any]) -> dict[str, Any]:
    """Copy a verified staging draft into ``plugins/<slug>/`` disabled."""
    from ...core import plugin_registry
    from ...ext import store, verifier

    slug = str(args.get("slug") or "")
    expected_digest = str(args.get("sha256_tree") or "")
    staging = _safe_staging_dir(slug)
    if not staging.is_dir():
        raise ValueError(f"staging draft '{slug}' no longer exists")
    actual_digest = verifier.compute_tree_digest(staging)
    if expected_digest and actual_digest != expected_digest:
        raise ValueError("staging draft changed after proposal approval — refused")
    root = _plugin_roots()
    dest = root / slug
    if dest.exists():
        if not args.get("overwrite"):
            raise ValueError(f"plugins/{slug} already exists")
        _shutil.rmtree(dest)
    _shutil.copytree(staging, dest, ignore=_shutil.ignore_patterns("__pycache__", ".pytest_cache", ".ruff_cache"))
    manifest = json.loads((dest / "plugin.json").read_text(encoding="utf-8"))
    sdk.validate_manifest(manifest)
    plugin_registry.add_disabled(root, slug)
    try:
        store.upsert_plugin(
            slug,
            version=str(manifest.get("version") or "0.1.0"),
            tier=str(manifest.get("tier") or "optional"),
            enabled=False,
            source="staged",
            install_path=str(dest),
            sha256_tree=actual_digest,
            verify_status="pass",
        )
    except Exception:  # noqa: BLE001
        pass
    return {"slug": slug, "path": str(dest), "enabled": False, "sha256_tree": actual_digest}


proposals.register_applier("plugin_propose_install", _apply_staged_install)


__all__ = [
    "t_plugin_draft_init",
    "t_plugin_draft_read",
    "t_plugin_draft_write",
    "t_plugin_dry_run",
    "t_plugin_list",
    "t_plugin_propose_install",
    "t_plugin_scaffold",
    "t_plugin_validate",
    "t_plugin_verify",
]
