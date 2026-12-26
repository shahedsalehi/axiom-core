"""Tests for the axiom.ext extension SDK (task W2-F).

Covers manifest validation, isolated loading (happy path + failures never
leak into neighbors), hook dispatch through the real event bus, command
invocation, the ``.disabled.txt`` skip list, and unload semantics.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.core.events import bus
from app.ext import loader
from app.ext.sdk import Plugin, PluginContext, validate_manifest

# --- plugin sources used to build temp packages -----------------------------

GOOD_PY = '''
from app.ext.sdk import Plugin, command, hook


class Greeter(Plugin):
    slug = "good_one"
    version = "1.2.3"
    description = "test greeter"
    permissions = ["events.subscribe"]

    def __init__(self):
        self.ctx = None
        self.seen = []
        self.torn_down = False

    def setup(self, ctx):
        self.ctx = ctx

    def teardown(self):
        self.torn_down = True

    @hook("ext.test.ping")
    def on_ping(self, payload):
        self.seen.append(payload)

    @command("ext_test_good_ping")
    def good_ping(self, ctx, payload):
        return {"pong": True, "plugin": self.slug, "seen": len(self.seen)}
'''

BROKEN_IMPORT_PY = "raise RuntimeError('boom at import time')\n"

SETUP_FAIL_PY = '''
from app.ext.sdk import Plugin, hook


class SetupFail(Plugin):
    slug = "setup_fail"
    version = "0.1.0"
    description = "explodes during setup"
    permissions = []

    @hook("ext.test.setup_fail")
    def on_fail(self, payload):
        return {"should": "never run"}

    def setup(self, ctx):
        raise ValueError("setup exploded")
'''

DIRECT_SUB_PY = '''
from app.ext.sdk import Plugin, command


class DirectSubscriber(Plugin):
    slug = "direct_sub"
    version = "0.1.0"
    description = "subscribes via ctx.subscribe and emits via ctx.emit"
    permissions = []

    def __init__(self):
        self.ctx = None
        self.seen = []
        self.off = None

    def setup(self, ctx):
        self.ctx = ctx
        self.off = ctx.subscribe("ext.test.direct", self._on)

    def teardown(self):
        if self.off:
            self.off()
            self.off = None

    def _on(self, payload):
        self.seen.append(payload)
        return {"received": True}

    @command("ext_test_direct_emit")
    def emit_now(self, ctx, payload):
        results = ctx.emit("ext.test.direct", payload)
        return {"delivered": sum(1 for r in results if r is not None)}
'''

BAD_RETURN_PY = '''
from app.ext.sdk import Plugin, command


class BadReturn(Plugin):
    slug = "bad_return"
    version = "0.1.0"
    description = "command returns the wrong type"
    permissions = []

    @command("ext_test_bad_return")
    def nope(self, ctx, payload):
        return "not a dict"
'''


def _manifest(**overrides: Any) -> dict[str, Any]:
    manifest = {
        "slug": "good_one",
        "version": "1.2.3",
        "description": "test plugin",
        "entrypoint": "good:Greeter",
        "permissions": ["events.subscribe"],
    }
    for key, value in overrides.items():
        if value is ...:
            manifest.pop(key, None)
        else:
            manifest[key] = value
    return manifest


def _write_plugin(
    root: Path,
    dirname: str,
    files: dict[str, str],
    manifest: dict[str, Any] | None = None,
) -> Path:
    plugin_dir = root / dirname
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest or _manifest()), encoding="utf-8")
    (plugin_dir / "__init__.py").write_text('"""temp test plugin."""\n', encoding="utf-8")
    for name, text in files.items():
        (plugin_dir / name).write_text(text, encoding="utf-8")
    return plugin_dir


def _factory_for(root: Path):
    return lambda manifest: PluginContext(manifest["slug"], data_dir=root / "data" / manifest["slug"])


@pytest.fixture(autouse=True)
def _clean_ext_state():
    """Every test starts and ends with an empty ext registry."""
    loader.reset()
    yield
    loader.reset()


# --- manifest validation -----------------------------------------------------


def test_validate_manifest_accepts_valid():
    manifest = _manifest(axiom_min_version="0.1.0")
    assert validate_manifest(manifest) == manifest


def test_validate_manifest_reports_every_problem_at_once():
    bad = _manifest(slug="Bad Slug!", version="1.0", permissions=7, entrypoint="nope")
    with pytest.raises(ValueError) as err:
        validate_manifest(bad)
    message = str(err.value)
    for fragment in ("'slug'", "'version'", "'permissions'", "'entrypoint'"):
        assert fragment in message


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m.pop("slug"),
        lambda m: m.update(slug="Bad Slug"),
        lambda m: m.update(slug=""),
        lambda m: m.pop("version"),
        lambda m: m.update(version="1.0"),
        lambda m: m.update(version="not-semver"),
        lambda m: m.pop("description"),
        lambda m: m.update(description=None),
        lambda m: m.pop("entrypoint"),
        lambda m: m.update(entrypoint="missing_colon"),
        lambda m: m.update(permissions="events.subscribe"),
        lambda m: m.update(permissions=[]),
        lambda m: m.update(permissions=["ok", 42]),
        lambda m: m.update(axiom_min_version="1.x"),
    ],
)
def test_validate_manifest_rejects_bad_shapes(mutate):
    with pytest.raises(ValueError):
        validate_manifest(mutate(_manifest()))


def test_validate_manifest_rejects_non_dict():
    with pytest.raises(ValueError):
        validate_manifest(["not", "a", "dict"])


# --- loading -----------------------------------------------------------------


def test_load_happy_path(tmp_path):
    _write_plugin(tmp_path, "good_one", {"good.py": GOOD_PY})
    registry, report = loader.load_all(tmp_path, _factory_for(tmp_path))

    assert report["ok"] == ["good_one"]
    assert report["failed"] == []
    assert report["skipped"] == []
    instance = registry["good_one"]
    assert isinstance(instance, Plugin)
    assert loader.get_plugin("good_one") is instance
    assert isinstance(instance.ctx, PluginContext)
    assert str(instance.ctx.data_dir) == str(tmp_path / "data" / "good_one")

    discovered = loader.discover(tmp_path)
    assert [entry["slug"] for entry in discovered] == ["good_one"]
    assert Path(discovered[0]["dir"]).name == "good_one"


def test_hook_dispatch_through_real_bus(tmp_path):
    _write_plugin(tmp_path, "good_one", {"good.py": GOOD_PY})
    _, _ = loader.load_all(tmp_path, _factory_for(tmp_path))

    results = bus.publish("ext.test.ping", {"n": 1})
    instance = loader.get_plugin("good_one")
    assert instance.seen == [{"n": 1}]
    assert results == [None]

    bus.publish("ext.test.ping", {"n": 2})
    assert instance.seen == [{"n": 1}, {"n": 2}]


def test_command_invocation(tmp_path):
    _write_plugin(tmp_path, "good_one", {"good.py": GOOD_PY})
    loader.load_all(tmp_path, _factory_for(tmp_path))

    assert loader.commands() == [{"name": "ext_test_good_ping", "plugin": "good_one"}]
    out = loader.invoke_command("ext_test_good_ping", {"x": 5})
    assert out == {"pong": True, "plugin": "good_one", "seen": 0}

    with pytest.raises(KeyError):
        loader.invoke_command("does_not_exist")


def test_command_must_return_dict(tmp_path):
    _write_plugin(
        tmp_path,
        "bad_return",
        {"bad.py": BAD_RETURN_PY},
        _manifest(slug="bad_return", entrypoint="bad:BadReturn"),
    )
    loader.load_all(tmp_path, _factory_for(tmp_path))
    with pytest.raises(TypeError):
        loader.invoke_command("ext_test_bad_return", {})


def test_bad_entrypoint_isolated_neighbors_still_load(tmp_path):
    _write_plugin(
        tmp_path,
        "broken_one",
        {"broken.py": BROKEN_IMPORT_PY},
        _manifest(slug="broken_one", entrypoint="broken:NeverLoaded"),
    )
    _write_plugin(
        tmp_path,
        "missing_cls",
        {"good.py": GOOD_PY},
        _manifest(slug="missing_cls", entrypoint="good:NoSuchClass"),
    )
    _write_plugin(tmp_path, "good_one", {"good.py": GOOD_PY})

    registry, report = loader.load_all(tmp_path, _factory_for(tmp_path))

    failed = {entry["slug"]: entry["error"] for entry in report["failed"]}
    assert "RuntimeError" in failed["broken_one"]
    assert "NoSuchClass" in failed["missing_cls"]
    assert report["ok"] == ["good_one"]
    assert sorted(registry) == ["good_one"]

    bus.publish("ext.test.ping", {"check": "isolation"})
    assert loader.get_plugin("good_one").seen == [{"check": "isolation"}]


def test_setup_failure_isolated_and_not_subscribed(tmp_path):
    _write_plugin(
        tmp_path,
        "setup_fail",
        {"fail.py": SETUP_FAIL_PY},
        _manifest(slug="setup_fail", entrypoint="fail:SetupFail"),
    )
    _write_plugin(tmp_path, "good_one", {"good.py": GOOD_PY})

    registry, report = loader.load_all(tmp_path, _factory_for(tmp_path))

    assert [entry["slug"] for entry in report["failed"]] == ["setup_fail"]
    assert "setup exploded" in report["failed"][0]["error"]
    assert sorted(registry) == ["good_one"]

    results = bus.publish("ext.test.setup_fail", {})
    assert results == []


def test_disable_list_skip(tmp_path):
    _write_plugin(
        tmp_path,
        "broken_one",
        {"broken.py": BROKEN_IMPORT_PY},
        _manifest(slug="broken_one", entrypoint="broken:NeverLoaded"),
    )
    _write_plugin(tmp_path, "good_one", {"good.py": GOOD_PY})
    disabled = tmp_path / loader.DISABLED_FILE
    disabled.write_text("# pause the broken one\nbroken_one\n", encoding="utf-8")

    registry, report = loader.load_all(tmp_path, _factory_for(tmp_path))

    assert report["skipped"] == [{"slug": "broken_one", "reason": f"listed in {loader.DISABLED_FILE}"}]
    assert report["ok"] == ["good_one"]
    assert sorted(registry) == ["good_one"]
    assert disabled.exists()


# --- unloading ---------------------------------------------------------------


def test_unload_removes_subscriptions_commands_and_runs_teardown(tmp_path):
    _write_plugin(tmp_path, "good_one", {"good.py": GOOD_PY})
    loader.load_all(tmp_path, _factory_for(tmp_path))
    instance = loader.get_plugin("good_one")

    assert loader.unload("good_one") is True

    bus.publish("ext.test.ping", {"late": True})
    assert instance.seen == []
    assert instance.torn_down is True

    with pytest.raises(KeyError):
        loader.invoke_command("ext_test_good_ping")
    assert loader.commands() == []
    with pytest.raises(KeyError):
        loader.get_plugin("good_one")
    assert loader.unload("good_one") is False


def test_unload_removes_direct_ctx_subscriptions_too(tmp_path):
    _write_plugin(
        tmp_path,
        "direct_sub",
        {"direct.py": DIRECT_SUB_PY},
        _manifest(slug="direct_sub", entrypoint="direct:DirectSubscriber"),
    )
    loader.load_all(tmp_path, _factory_for(tmp_path))
    instance = loader.get_plugin("direct_sub")

    bus.publish("ext.test.direct", {"n": 1})
    assert instance.seen == [{"n": 1}]

    assert loader.unload("direct_sub") is True
    bus.publish("ext.test.direct", {"n": 2})
    assert instance.seen == [{"n": 1}]


def test_reload_does_not_duplicate_handlers(tmp_path):
    _write_plugin(tmp_path, "good_one", {"good.py": GOOD_PY})
    loader.load_all(tmp_path, _factory_for(tmp_path))
    loader.load_all(tmp_path, _factory_for(tmp_path))

    bus.publish("ext.test.ping", {"n": 1})
    assert loader.get_plugin("good_one").seen == [{"n": 1}]


def test_ctx_emit_dispatches_to_own_handler(tmp_path):
    _write_plugin(
        tmp_path,
        "direct_sub",
        {"direct.py": DIRECT_SUB_PY},
        _manifest(slug="direct_sub", entrypoint="direct:DirectSubscriber"),
    )
    loader.load_all(tmp_path, _factory_for(tmp_path))

    out = loader.invoke_command("ext_test_direct_emit", {"n": 9})
    assert out == {"delivered": 1}
    assert loader.get_plugin("direct_sub").seen == [{"n": 9}]
