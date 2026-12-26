"""Tests for the W3-G marketplace backend: core.plugin_registry + /api/plugins.

Covers ``resolve_source``, ``list_local_plugins`` (real hello_notifier package
plus crafted temp packages), ``sync_plugins`` against local ``file://``
registries (pull/extract, version skip, force, disabled protection, bad-URL
fail-soft), and the HTTP contract (list / sync no-op / enable / disable /
error shapes) through FastAPI's TestClient against the real app.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from app.core import plugin_registry
from app.ext import loader

REAL_PLUGINS_DIR = plugin_registry.plugins_root()
HELLO = "hello_notifier"


@pytest.fixture(autouse=True)
def _isolate_global_state():
    """Snapshot/restore the real .disabled.txt and ext loader around each test."""
    disabled_path = REAL_PLUGINS_DIR / plugin_registry.DISABLED_FILE
    original = disabled_path.read_text(encoding="utf-8") if disabled_path.is_file() else None
    plugin_registry.reset_sync_state()
    yield
    if original is None:
        disabled_path.unlink(missing_ok=True)
    else:
        disabled_path.write_text(original, encoding="utf-8")
    loader.reset()
    plugin_registry.reset_sync_state()


# --- helpers ------------------------------------------------------------------


def _plugin_source(slug: str, version: str) -> str:
    class_name = "".join(part.capitalize() for part in slug.split("_")) or "Synced"
    return (
        '"""Registry-synced test plugin."""\n'
        "from app.ext.sdk import Plugin, command\n"
        "\n"
        "\n"
        f"class {class_name}(Plugin):\n"
        f'    slug = "{slug}"\n'
        f'    version = "{version}"\n'
        '    description = "registry-synced test plugin"\n'
        "    permissions = []\n"
        "\n"
        f'    @command("ext_test_{slug}_ping")\n'
        "    def ping(self, ctx, payload):\n"
        '        return {"pong": True, "version": self.version}\n'
    )


def _make_zip(slug: str, version: str) -> bytes:
    manifest = {
        "slug": slug,
        "version": version,
        "description": "registry-synced test plugin",
        "entrypoint": f"{slug}:{''.join(p.capitalize() for p in slug.split('_'))}",
        "permissions": [],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(f"{slug}/plugin.json", json.dumps(manifest))
        archive.writestr(f"{slug}/__init__.py", '"""test plugin."""\n')
        archive.writestr(f"{slug}/{slug}.py", _plugin_source(slug, version))
    return buf.getvalue()


def _make_index(tmp_path: Path, entries: list[dict[str, str]]) -> str:
    """Write one zip per {slug, version} entry plus the JSON index; return its file:// URI."""
    zips = tmp_path / "zips"
    zips.mkdir(parents=True, exist_ok=True)
    registry_entries = []
    for entry in entries:
        zip_path = zips / f"{entry['slug']}-{entry['version']}.zip"
        zip_path.write_bytes(_make_zip(entry["slug"], entry["version"]))
        registry_entries.append({"slug": entry["slug"], "version": entry["version"], "url": zip_path.as_uri()})
    index_path = tmp_path / "index.json"
    index_path.write_text(json.dumps({"plugins": registry_entries}), encoding="utf-8")
    return index_path.as_uri()


def _client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


# --- resolve_source ------------------------------------------------------------


def test_resolve_source_unset(monkeypatch):
    monkeypatch.delenv(plugin_registry.REGISTRY_ENV_VAR, raising=False)
    assert plugin_registry.resolve_source() is None


def test_resolve_source_set_and_blank(monkeypatch):
    url = "https://registry.example/axiom/plugins.json"
    monkeypatch.setenv(plugin_registry.REGISTRY_ENV_VAR, url)
    assert plugin_registry.resolve_source() == url
    monkeypatch.setenv(plugin_registry.REGISTRY_ENV_VAR, "   ")
    assert plugin_registry.resolve_source() is None


def test_resolve_source_default_env_name():
    assert plugin_registry.REGISTRY_ENV_VAR == "AXIOM_PLUGIN_REGISTRY_URL"


# --- list_local_plugins ---------------------------------------------------------


def test_list_local_reads_real_hello_notifier():
    entries = {e["slug"]: e for e in plugin_registry.list_local_plugins(REAL_PLUGINS_DIR)}
    assert HELLO in entries
    hello = entries[HELLO]
    assert hello["version"] == "0.1.0"
    assert hello["entrypoint"] == "hello:HelloNotifier"
    assert hello["permissions"] == ["events.subscribe"]
    assert hello["source"] == "local"
    assert hello["enabled"] is True


def test_list_local_honors_disabled_txt_and_marker(tmp_path):
    slug = "fake_one"
    pkg = tmp_path / slug
    pkg.mkdir()
    (pkg / "plugin.json").write_text(
        json.dumps(
            {
                "slug": slug,
                "version": "1.0.0",
                "description": "crafted",
                "entrypoint": f"{slug}:FakeOne",
                "permissions": ["x"],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / plugin_registry.DISABLED_FILE).write_text(f"# paused\n{slug}\n", encoding="utf-8")

    entries = plugin_registry.list_local_plugins(tmp_path)
    assert len(entries) == 1
    assert entries[0]["enabled"] is False
    assert entries[0]["source"] == "local"

    assert plugin_registry.remove_disabled(tmp_path, slug) is True
    assert plugin_registry.list_local_plugins(tmp_path)[0]["enabled"] is True

    (pkg / plugin_registry.REGISTRY_MARKER).write_text("{}\n", encoding="utf-8")
    assert plugin_registry.list_local_plugins(tmp_path)[0]["source"] == "registry"


def test_list_local_missing_dir_is_empty(tmp_path):
    assert plugin_registry.list_local_plugins(tmp_path / "nope") == []


# --- sync_plugins ---------------------------------------------------------------


def test_sync_pulls_extracts_and_marks_registry(tmp_path):
    uri = _make_index(tmp_path, [{"slug": "synced_one", "version": "1.0.0"}])
    dest = tmp_path / "plugins"

    result = plugin_registry.sync_plugins(uri, dest)

    assert result == {"pulled": ["synced_one"], "failed": []}
    manifest = json.loads((dest / "synced_one" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.0.0"
    assert (dest / "synced_one" / "synced_one.py").is_file()
    assert (dest / "synced_one" / plugin_registry.REGISTRY_MARKER).is_file()
    listed = plugin_registry.list_local_plugins(dest)
    assert listed[0]["source"] == "registry"
    assert listed[0]["enabled"] is True
    assert plugin_registry.last_sync_status() == "ok"


def test_sync_skips_same_version_unless_force(tmp_path):
    uri = _make_index(tmp_path, [{"slug": "synced_one", "version": "1.0.0"}])
    dest = tmp_path / "plugins"

    assert plugin_registry.sync_plugins(uri, dest)["pulled"] == ["synced_one"]
    # same version again -> silent skip
    again = plugin_registry.sync_plugins(uri, dest)
    assert again == {"pulled": [], "failed": []}
    # force re-pulls over the top
    forced = plugin_registry.sync_plugins(uri, dest, force=True)
    assert forced == {"pulled": ["synced_one"], "failed": []}


def test_sync_never_overwrites_disabled_without_force(tmp_path):
    dest = tmp_path / "plugins"
    uri_v1 = _make_index(tmp_path, [{"slug": "synced_one", "version": "1.0.0"}])
    assert plugin_registry.sync_plugins(uri_v1, dest)["pulled"] == ["synced_one"]
    plugin_registry.add_disabled(dest, "synced_one")

    uri_v2 = _make_index(tmp_path, [{"slug": "synced_one", "version": "2.0.0"}])
    blocked = plugin_registry.sync_plugins(uri_v2, dest)
    assert blocked == {"pulled": [], "failed": []}
    manifest = json.loads((dest / "synced_one" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "1.0.0"  # untouched

    forced = plugin_registry.sync_plugins(uri_v2, dest, force=True)
    assert forced == {"pulled": ["synced_one"], "failed": []}
    manifest = json.loads((dest / "synced_one" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "2.0.0"


def test_sync_bad_url_fails_soft(tmp_path):
    dest = tmp_path / "plugins"
    result = plugin_registry.sync_plugins("http://127.0.0.1:9/index.json", dest, timeout=3)
    assert result["pulled"] == []
    assert len(result["failed"]) == 1
    assert "slug" in result["failed"][0] and "error" in result["failed"][0]
    assert plugin_registry.last_sync_status() == "unavailable"


def test_registry_status_transitions(monkeypatch, tmp_path):
    monkeypatch.delenv(plugin_registry.REGISTRY_ENV_VAR, raising=False)
    assert plugin_registry.registry_status() == "not-configured"

    good_uri = _make_index(tmp_path, [{"slug": "synced_one", "version": "1.0.0"}])
    monkeypatch.setenv(plugin_registry.REGISTRY_ENV_VAR, good_uri)
    assert plugin_registry.registry_status() == "ok"  # cheap probe on a local file

    monkeypatch.setenv(plugin_registry.REGISTRY_ENV_VAR, "http://127.0.0.1:9/index.json")
    assert plugin_registry.registry_status() == "unavailable"


# --- HTTP contract (TestClient against the real app) -----------------------------


def test_api_list_plugins_contract(monkeypatch):
    monkeypatch.delenv(plugin_registry.REGISTRY_ENV_VAR, raising=False)
    loader.load_all(REAL_PLUGINS_DIR)  # mirror the startup wiring deterministically
    client = _client()

    resp = client.get("/api/plugins")
    assert resp.status_code == 200
    body = resp.json()
    slugs = {p["slug"]: p for p in body["plugins"]}
    assert HELLO in slugs
    hello = slugs[HELLO]
    assert {
        "slug",
        "version",
        "description",
        "permissions",
        "enabled",
        "source",
        "entrypoint",
        "tier",
        "tools",
        "has_ui",
        "ui_label",
        "ui_links",
        "has_settings",
        "settings_schema",
        "verify_status",
        "routes_count",
    } == set(hello)
    assert hello["tier"] == "optional"
    assert hello["enabled"] is True
    assert hello["source"] == "local"
    assert body["registry"] == {"source": None, "status": "not-configured"}


def test_api_sync_noop_when_unconfigured(monkeypatch):
    monkeypatch.delenv(plugin_registry.REGISTRY_ENV_VAR, raising=False)
    client = _client()

    resp = client.post("/api/plugins/sync")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "pulled": [], "failed": []}


def test_api_disable_enable_toggle_file_and_loader():
    loader.load_all(REAL_PLUGINS_DIR)
    disabled_path = REAL_PLUGINS_DIR / plugin_registry.DISABLED_FILE
    client = _client()

    resp = client.post(f"/api/plugins/{HELLO}/disable")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "slug": HELLO}
    assert HELLO in disabled_path.read_text(encoding="utf-8")
    with pytest.raises(KeyError):
        loader.get_plugin(HELLO)
    listed = {p["slug"]: p for p in client.get("/api/plugins").json()["plugins"]}
    assert listed[HELLO]["enabled"] is False

    resp = client.post(f"/api/plugins/{HELLO}/enable")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "slug": HELLO}
    assert HELLO not in disabled_path.read_text(encoding="utf-8")
    assert loader.get_plugin(HELLO).slug == HELLO
    listed = {p["slug"]: p for p in client.get("/api/plugins").json()["plugins"]}
    assert listed[HELLO]["enabled"] is True


def test_api_reload_contract():
    loader.load_all(REAL_PLUGINS_DIR)
    client = _client()

    resp = client.post("/api/plugins/reload")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert HELLO in body["reloaded"]
    assert isinstance(body["failed"], list)


def test_api_unknown_slug_returns_ok_false_error():
    client = _client()

    resp = client.post("/api/plugins/does_not_exist/enable")
    assert resp.status_code == 400
    body = resp.json()
    assert body["ok"] is False
    assert "does_not_exist" in body["error"]

    resp = client.post("/api/plugins/does_not_exist/disable")
    assert resp.status_code == 400
    assert resp.json()["ok"] is False


def test_api_verify_plugin_endpoint():
    client = _client()
    resp = client.post(f"/api/plugins/{HELLO}/verify?strict=false")
    assert resp.status_code == 200
    body = resp.json()
    assert body["slug"] == HELLO
    assert "checks" in body
    assert "sha256_tree" in body

    missing = client.post("/api/plugins/does_not_exist/verify")
    assert missing.status_code == 404
