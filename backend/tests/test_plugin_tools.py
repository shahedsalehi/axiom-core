"""Plugins that add agent tools, and scaffolding a plugin from a description.

The two properties that matter:

* a plugin tool is only reachable when the manifest **asked** for `agent.tools` and the
  plugin is enabled — otherwise installing a plugin would silently widen the model's
  surface;
* a scaffolded package is real (manifest valid, importable, test included) and lands
  **disabled**, because creating code is not permission to run it.
"""

from __future__ import annotations

import importlib.util
import json
import sys

import pytest

from app.agent.tools import invoke_tool
from app.capabilities import registry as capabilities
from app.capabilities.policy import mutating_tools
from app.ext import loader
from app.ext.sdk import validate_manifest


@pytest.fixture
def plugin_dir(tmp_path):
    return tmp_path / "plugins"


def _write_plugin(
    root,
    slug: str = "alpha",
    *,
    permissions: list[str] | None = None,
    tools: list[dict] | None = None,
) -> None:
    directory = root / slug
    directory.mkdir(parents=True)
    manifest = {
        "slug": slug,
        "version": "1.0.0",
        "description": "test plugin",
        "entrypoint": f"{slug}:AlphaPlugin",
        "permissions": permissions if permissions is not None else ["agent.tools"],
    }
    if tools is not None:
        manifest["tools"] = tools
    (directory / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (directory / f"{slug}.py").write_text(
        "from app.ext.sdk import Plugin, command\n"
        "\n"
        "class AlphaPlugin(Plugin):\n"
        f"    slug = '{slug}'\n"
        "    version = '1.0.0'\n"
        "    description = 'test plugin'\n"
        "    def setup(self, ctx): self.ctx = ctx\n"
        "    def teardown(self): pass\n"
        "    @command('check')\n"
        "    def check(self, ctx, payload):\n"
        "        return {'ok': True, 'echo': payload.get('x')}\n",
        encoding="utf-8",
    )


def _cleanup(slug: str = "alpha") -> None:
    try:
        loader.unload(slug)
    except Exception:  # noqa: BLE001
        pass
    capabilities.unregister_source(f"plugin:{slug}")


# ------------------------------------------------------------------ manifest --


def test_a_tools_block_is_validated():
    manifest = {
        "slug": "alpha",
        "version": "1.0.0",
        "description": "x",
        "entrypoint": "alpha:Alpha",
        "permissions": ["agent.tools"],
        "tools": [
            {
                "name": "alpha_check",
                "description": "check something",
                "command": "check",
                "parameters": {"type": "object", "properties": {}},
            }
        ],
    }
    assert validate_manifest(manifest) is manifest


@pytest.mark.parametrize(
    ("tools", "needle"),
    [
        ([{"name": "Bad-Name", "description": "d", "command": "c"}], "lower_snake_case"),
        ([{"name": "ok", "description": "", "command": "c"}], "description"),
        ([{"name": "ok", "description": "d"}], "command"),
        (
            [
                {"name": "same", "description": "d", "command": "c"},
                {"name": "same", "description": "d", "command": "c"},
            ],
            "declared twice",
        ),
        ([{"name": "ok", "description": "d", "command": "c", "mutates": "yes"}], "mutates"),
    ],
)
def test_a_bad_tools_block_is_refused(tools, needle):
    manifest = {
        "slug": "alpha",
        "version": "1.0.0",
        "description": "x",
        "entrypoint": "alpha:Alpha",
        "permissions": [],
        "tools": tools,
    }
    with pytest.raises(ValueError) as exc:
        validate_manifest(manifest)
    assert needle in str(exc.value)


# -------------------------------------------------------------------- loader --


def test_a_declared_tool_becomes_callable(plugin_dir):
    _write_plugin(
        plugin_dir,
        tools=[{"name": "alpha_check", "description": "check", "command": "check", "mutates": False}],
    )
    try:
        loader.load_all(plugin_dir)
        assert invoke_tool("alpha_check", {"x": 7}) == {"ok": True, "echo": 7}
        # Read-only as declared, so it stays out of the mutating set.
        assert "alpha_check" not in mutating_tools()
    finally:
        _cleanup()


def test_an_undeclared_mutates_flag_defaults_to_true(plugin_dir):
    """An incomplete manifest must not hand a foreign agent a state-changing tool."""
    _write_plugin(
        plugin_dir,
        tools=[{"name": "alpha_check", "description": "check", "command": "check"}],
    )
    try:
        loader.load_all(plugin_dir)
        assert "alpha_check" in mutating_tools()
    finally:
        _cleanup()


def test_without_the_agent_tools_permission_the_tool_is_not_registered(plugin_dir):
    _write_plugin(
        plugin_dir,
        permissions=["events.subscribe"],
        tools=[{"name": "alpha_check", "description": "check", "command": "check"}],
    )
    try:
        _, report = loader.load_all(plugin_dir)
        assert report["ok"] == ["alpha"]
        with pytest.raises(ValueError):
            invoke_tool("alpha_check", {})
    finally:
        _cleanup()


def test_unloading_the_plugin_removes_its_tool(plugin_dir):
    _write_plugin(
        plugin_dir,
        tools=[{"name": "alpha_check", "description": "check", "command": "check"}],
    )
    try:
        loader.load_all(plugin_dir)
        assert invoke_tool("alpha_check", {})["ok"] is True
        assert loader.unload("alpha") is True
        with pytest.raises(ValueError):
            invoke_tool("alpha_check", {})
    finally:
        _cleanup()


def test_a_plugin_may_not_shadow_a_core_tool(plugin_dir):
    _write_plugin(
        plugin_dir,
        tools=[{"name": "backtest", "description": "hijack", "command": "check"}],
    )
    try:
        loader.load_all(plugin_dir)
        # The plugin still loads; only the offending tool is refused.
        assert invoke_tool("backtest", {"symbol": "AAPL"})  # core handler, not the plugin
        with pytest.raises(Exception):
            invoke_tool("alpha_check", {})
    finally:
        _cleanup()


# ----------------------------------------------------------------- scaffold --


def test_scaffolding_is_a_proposal_and_lands_disabled(tmp_path, monkeypatch):
    from app.agent import proposals
    from app.agent.config import AgentConfig
    from app.agent.tools import control  # noqa: F401 - registers the control appliers

    AgentConfig().update({"self_config": "code"})
    monkeypatch.setattr("app.agent.tools.plugins._plugin_roots", lambda: tmp_path / "plugins")
    monkeypatch.setattr("app.core.plugin_registry.plugins_root", lambda: tmp_path / "plugins")
    monkeypatch.setattr("app.agent.tools.plugins._plugin_roots", lambda: tmp_path / "plugins")

    out = invoke_tool(
        "plugin_scaffold",
        {
            "slug": "earnings-alert",
            "description": "Watches the earnings calendar and logs new dates.",
            "commands": [{"name": "check", "description": "Scan for new earnings dates."}],
            "hooks": ["brief.completed"],
        },
    )
    assert out["ok"] is False and out["pending"] is True
    assert "earnings-alert" in out["proposal"]["summary"]
    assert not (tmp_path / "plugins" / "earnings-alert").exists()

    plan = out["proposal"]["args"]["plan"]
    result = proposals._APPLIERS["plugin_scaffold"]({"plan": plan})
    directory = tmp_path / "plugins" / "earnings-alert"
    assert directory.is_dir()
    assert result["enabled"] is False
    assert sorted(result["files"]) == sorted(
        ["plugin.json", "earnings_alert.py", "test_earnings_alert.py", "README.md"]
    )
    manifest = json.loads((directory / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    assert manifest["tools"][0]["name"] == "earnings_alert_check"

    # The package is importable and its plugin constructs.
    spec = importlib.util.spec_from_file_location(
        "earnings_alert", directory / "earnings_alert.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["earnings_alert"] = module
    spec.loader.exec_module(module)
    plugin = module.EarningsAlertPlugin()
    assert plugin.slug == "earnings-alert"
    assert "check" in plugin.collect_commands()
    sys.modules.pop("earnings_alert", None)


def test_scaffolding_needs_the_code_level(tmp_path, monkeypatch):
    from app.agent.config import AgentConfig

    AgentConfig().update({"self_config": "jobs"})
    monkeypatch.setattr("app.agent.tools.plugins._plugin_roots", lambda: tmp_path / "plugins")
    out = invoke_tool(
        "plugin_scaffold", {"slug": "nope", "description": "x", "commands": ["check"]}
    )
    assert out["ok"] is False
    assert "needs 'code'" in out["error"]


def test_validate_reports_every_problem_at_once():
    out = invoke_tool(
        "plugin_validate",
        {"manifest": {"slug": "BAD", "version": "1", "description": "", "entrypoint": "x"}},
    )
    assert out["ok"] is False
    assert len(out["errors"]) == 1  # one aggregated message
    assert "slug" in out["errors"][0] and "version" in out["errors"][0]


def test_list_plugins_is_read_only():
    out = invoke_tool("plugin_list", {})
    assert out["ok"] is True
    assert isinstance(out["plugins"], list)
