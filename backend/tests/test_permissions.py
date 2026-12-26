"""T2.2 permission system tests — grant/deny matrix, contextvar, manifest, bus denial."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from app.core import permissions
from app.core.events import bus
from app.core.plugin_registry import list_local_plugins
from app.ext import loader
from app.ext.sdk import PluginContext, validate_manifest


@pytest.fixture(autouse=True)
def _clean():
    loader.reset()
    bus.clear()
    permissions.revoke_all()
    yield
    loader.reset()
    bus.clear()
    permissions.revoke_all()


# --- helpers ---------------------------------------------------------------

def _manifest(slug: str, perms: list[str]) -> dict:
    return {
        "slug": slug,
        "version": "1.0.0",
        "description": f"{slug} perm test",
        "entrypoint": f"{slug}:P",
        "permissions": perms,
    }


def _write_plugin(root: Path, slug: str, perms: list[str], hook_event: str = "brief.completed") -> None:
    pkg = root / slug
    pkg.mkdir(parents=True, exist_ok=True)
    class_name = "".join(p.capitalize() for p in slug.split("_")) or "P"
    (pkg / "plugin.json").write_text(
        json.dumps(
            {
                "slug": slug,
                "version": "1.0.0",
                "description": f"{slug} fixture",
                "entrypoint": f"{slug}:{class_name}",
                "permissions": perms,
            }
        ),
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text('"""perm fixture."""\n', encoding="utf-8")
    # Minimal plugin with one hook that records invocation
    (pkg / f"{slug}.py").write_text(
        "from app.ext.sdk import Plugin, hook\n"
        "calls=[]\n"
        f"class {class_name}(Plugin):\n"
        f'    slug="{slug}"\n'
        '    version="1.0.0"\n'
        '    description="perm fixture"\n'
        f'    permissions={perms!r}\n'
        '    def setup(self, ctx):\n'
        '        self.ctx=ctx\n'
        f'    @hook("{hook_event}")\n'
        '    def on_evt(self, payload):\n'
        '        calls.append(dict(payload))\n'
        '        return {"ok": True}\n',
        encoding="utf-8",
    )


# --- grant/deny matrix -----------------------------------------------------

def test_granted_passes_and_ungranted_raises():
    permissions.revoke_all()
    permissions.grant("plug_a", "events.subscribe")
    assert permissions.is_granted("plug_a", "events.subscribe") is True
    assert permissions.granted("plug_a") == frozenset({"events.subscribe"})
    # granted requires should pass
    permissions.require("events.subscribe", "plug_a")
    # ungranted should raise
    with pytest.raises(permissions.PermissionDenied) as exc:
        permissions.require("market_data.read", "plug_a")
    assert exc.value.plugin == "plug_a"
    assert exc.value.permission == "market_data.read"
    # unknown plugin also denied
    with pytest.raises(permissions.PermissionDenied):
        permissions.require("events.subscribe", "no_such")


def test_contextvar_path_works():
    permissions.revoke_all()
    permissions.grant("ctx_plug", "events.subscribe")
    # set contextvar instead of passing slug
    tok = permissions.current_plugin.set("ctx_plug")
    try:
        permissions.require("events.subscribe")  # should succeed via contextvar
    finally:
        permissions.current_plugin.reset(tok)
    # without contextvar should deny
    with pytest.raises(permissions.PermissionDenied):
        permissions.require("events.subscribe")
    # with wrong context plugin should deny
    tok = permissions.current_plugin.set("other_plug")
    try:
        with pytest.raises(permissions.PermissionDenied):
            permissions.require("events.subscribe")
    finally:
        permissions.current_plugin.reset(tok)


def test_revoked_mid_run_denies():
    permissions.revoke_all()
    permissions.grant("rev_plug", "market_data.read")
    permissions.require("market_data.read", "rev_plug")  # passes
    permissions.revoke("rev_plug", "market_data.read")
    with pytest.raises(permissions.PermissionDenied):
        permissions.require("market_data.read", "rev_plug")
    # contextvar path also revoked
    tok = permissions.current_plugin.set("rev_plug")
    try:
        with pytest.raises(permissions.PermissionDenied):
            permissions.require("market_data.read")
    finally:
        permissions.current_plugin.reset(tok)
    # re-grant should pass again
    permissions.grant("rev_plug", "market_data.read")
    permissions.require("market_data.read", "rev_plug")


def test_permissions_registry_minimal():
    # Must contain the caps we actually use
    for perm in ["events.subscribe", "events.publish", "market_data.read", "files.write", "backtest.run"]:
        assert perm in permissions.PERMISSIONS
    # descriptions must be non-empty strings
    for k, v in permissions.PERMISSIONS.items():
        assert isinstance(v, str) and v.strip()


def test_revoke_all_clears_everything():
    permissions.grant("a", "events.subscribe")
    permissions.grant("b", "files.write")
    permissions.revoke_all()
    assert permissions.granted("a") == frozenset()
    assert permissions.granted("b") == frozenset()


# --- manifest parsing picks up permissions ---------------------------------

def test_manifest_parsing_picks_up_permissions(tmp_path):
    _write_plugin(tmp_path, "has_perms", ["events.subscribe", "files.write"])
    _write_plugin(tmp_path, "no_perms", [])
    # list_local_plugins is the registry-source layer that syncs grants
    listed = list_local_plugins(tmp_path)
    slugs = {e["slug"] for e in listed}
    assert slugs == {"has_perms", "no_perms"}
    assert permissions.granted("has_perms") == frozenset({"events.subscribe", "files.write"})
    assert permissions.granted("no_perms") == frozenset()
    # also via loader discover/load
    loader.reset()
    permissions.revoke_all()
    loader.load_all(tmp_path, lambda m: PluginContext(m["slug"], data_dir=tmp_path / "data" / m["slug"]))
    assert permissions.granted("has_perms") == frozenset({"events.subscribe", "files.write"})
    # loader plugin instances carry the same perms
    assert loader.get_plugin("has_perms").permissions == ["events.subscribe", "files.write"]


def test_manifest_permissions_validated_by_sdk():
    # validate_manifest still enforces list-of-strings
    assert validate_manifest(_manifest("ok", ["events.subscribe"]))["permissions"] == ["events.subscribe"]
    with pytest.raises(ValueError):
        validate_manifest(_manifest("bad", "not-a-list"))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        validate_manifest(_manifest("bad2", [""]))  # empty string


# --- denied hook returns denial through bus without breaking others --------

def test_denied_hook_returns_denial_without_breaking_other_subscribers(tmp_path, caplog):
    # allowed plugin has events.subscribe, denied does not
    _write_plugin(tmp_path, "allowed_plug", ["events.subscribe"])
    _write_plugin(tmp_path, "denied_plug", [])  # no permission

    def factory(m):
        return PluginContext(m["slug"], data_dir=tmp_path / "data" / m["slug"])

    loader.load_all(tmp_path, factory)

    # Add an extra non-plugin subscriber to prove isolation
    extra_calls: list[dict] = []
    bus.subscribe("brief.completed", lambda p: extra_calls.append(dict(p)))

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="axiom.ext.loader"):
        results = bus.publish("brief.completed", {"brief_id": "b-1"})

    # results should contain one denial dict, one ok dict, and one from extra subscriber
    # order: allowed_plug, denied_plug (sorted by directory name?) + extra subscriber is wildcard? Actually exact subscribers in discover order.
    denial = [r for r in results if isinstance(r, dict) and r.get("denied")]
    assert len(denial) == 1
    assert denial[0]["plugin"] == "denied_plug"
    assert denial[0]["permission"] == "events.subscribe"
    assert denial[0]["event"] == "brief.completed"
    # warning logged with plugin slug + permission
    assert any("denied_plug" in rec.getMessage() and "events.subscribe" in rec.getMessage() for rec in caplog.records)

    # other subscribers still ran
    # allowed plugin's hook should have been executed (its module-level calls list)

    # the allowed plugin is live in the loader registry (get_plugin raises KeyError if not)
    loader.get_plugin("allowed_plug")
    # The calls list is module-level; we can fetch via sys.modules search
    import sys
    # find module that contains allowed_plug calls
    calls_found = False
    for mod in sys.modules.values():
        if hasattr(mod, "calls") and isinstance(getattr(mod, "calls"), list):
            # check if this module is for allowed_plug by slug in path
            if "allowed_plug" in str(getattr(mod, "__name__", "")):
                if getattr(mod, "calls"):
                    calls_found = True
                    assert getattr(mod, "calls")[0].get("brief_id") == "b-1"
    # the allowed plugin's hook really did run, not just fail silently
    assert calls_found, "allowed_plug's hook never recorded a call"
    # also extra subscriber
    assert extra_calls == [{"brief_id": "b-1"}]


def test_denied_hook_does_not_raise_and_returns_structured_dict(tmp_path):
    _write_plugin(tmp_path, "denied_only", [])

    def factory(m):
        return PluginContext(m["slug"], data_dir=tmp_path / "data" / m["slug"])

    loader.load_all(tmp_path, factory)
    results = bus.publish("brief.completed", {"x": 1})
    assert len(results) == 1
    assert results[0]["denied"] is True
    assert results[0]["plugin"] == "denied_only"
