"""Marketplace index v2: integrity and compatibility, not just a URL.

The index is a list of packages a user is asked to run. Three checks make that reviewable:
a **sha256** so the bytes are the reviewed bytes, a **minimum Axiom version** so a package
cannot install onto a build that lacks what it needs, and a **kind** so a skill zip is not
extracted into the plugin root.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile

import pytest

from app.core import plugin_registry


def _package(slug: str = "alpha", version: str = "1.0.0") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            f"{slug}/plugin.json",
            json.dumps(
                {
                    "slug": slug,
                    "version": version,
                    "description": "a test package",
                    "entrypoint": f"{slug}:Plugin",
                    "permissions": [],
                }
            ),
        )
        archive.writestr(f"{slug}/__init__.py", "")
        archive.writestr(
            f"{slug}/{slug}.py",
            "from app.ext.sdk import Plugin\n\nclass Plugin(Plugin):\n    pass\n",
        )
    return buffer.getvalue()


@pytest.fixture
def registry(tmp_path):
    """A local file:// index plus one package, so no network is involved."""
    def _make(entry_overrides: dict | None = None, payload: bytes | None = None):
        payload = payload or _package()
        package_path = tmp_path / "alpha.zip"
        package_path.write_bytes(payload)
        entry = {
            "slug": "alpha",
            "version": "1.0.0",
            "url": package_path.as_uri(),
            "sha256": hashlib.sha256(payload).hexdigest(),
            "kind": "plugin",
        }
        entry.update(entry_overrides or {})
        index = tmp_path / "index.json"
        index.write_text(json.dumps({"plugins": [entry]}), encoding="utf-8")
        return index.as_uri(), tmp_path / "installed"

    return _make


def test_a_matching_sha_installs(registry):
    url, dest = registry()
    result = plugin_registry.sync_plugins(url, dest)
    assert result["pulled"] == ["alpha"]
    assert result["failed"] == []
    assert (dest / "alpha" / "plugin.json").is_file()
    marker = json.loads((dest / "alpha" / ".registry").read_text(encoding="utf-8"))
    assert marker["version"] == "1.0.0"
    assert len(marker["sha256"]) == 64


def test_a_sha_mismatch_is_refused(registry):
    url, dest = registry({"sha256": "0" * 64})
    result = plugin_registry.sync_plugins(url, dest)
    assert result["pulled"] == []
    assert "sha256 mismatch" in result["failed"][0]["error"]
    assert not (dest / "alpha").exists()


def test_a_newer_minimum_version_is_refused(registry):
    url, dest = registry({"min_axiom": "999.0.0"})
    result = plugin_registry.sync_plugins(url, dest)
    assert result["pulled"] == []
    assert "needs Axiom" in result["failed"][0]["error"]
    assert not (dest / "alpha").exists()


def test_an_older_minimum_version_is_accepted(registry):
    url, dest = registry({"min_axiom": "0.0.1"})
    assert plugin_registry.sync_plugins(url, dest)["pulled"] == ["alpha"]


def test_a_skill_entry_is_refused_here_not_extracted(registry):
    url, dest = registry({"kind": "skill"})
    result = plugin_registry.sync_plugins(url, dest)
    assert result["pulled"] == []
    assert "unsupported entry kind" in result["failed"][0]["error"]


def test_the_same_version_is_not_reinstalled(registry):
    url, dest = registry()
    assert plugin_registry.sync_plugins(url, dest)["pulled"] == ["alpha"]
    assert plugin_registry.sync_plugins(url, dest)["pulled"] == []


def test_a_disabled_plugin_is_not_overwritten(registry):
    url, dest = registry()
    dest.mkdir(parents=True, exist_ok=True)
    plugin_registry.add_disabled(dest, "alpha")
    assert plugin_registry.sync_plugins(url, dest)["pulled"] == []
    # force is the explicit override
    assert plugin_registry.sync_plugins(url, dest, force=True)["pulled"] == ["alpha"]


def test_an_unreachable_index_fails_soft(tmp_path):
    result = plugin_registry.sync_plugins(
        (tmp_path / "missing.json").as_uri(), tmp_path / "dest"
    )
    assert result["pulled"] == []
    assert "unreachable" in result["failed"][0]["error"]


def test_a_malformed_index_fails_soft(tmp_path):
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"nope": []}), encoding="utf-8")
    result = plugin_registry.sync_plugins(index.as_uri(), tmp_path / "dest")
    assert "malformed" in result["failed"][0]["error"]


def test_version_comparison_is_numeric():
    assert plugin_registry._version_at_least("0.0.1") is True
    assert plugin_registry._version_at_least("999.1") is False
    # An unparseable minimum is treated as satisfied rather than blocking every install.
    assert plugin_registry._version_at_least("banana") is True


def test_the_repository_plugins_still_enumerate():
    """The install path must keep seeing the sample packages in `plugins/`."""
    rows = plugin_registry.list_local_plugins()
    slugs = {row["slug"] for row in rows}
    assert {"hello_notifier", "market_snapshot", "risk_guard"} <= slugs
