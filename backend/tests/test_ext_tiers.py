"""W5-A tests: plugin tiers + lifecycle event publishing.

Covers ``validate_manifest`` tier validation ("core"/"optional", absent =
optional), ``loader.plugin_report`` over a temp plugins dir, the ``tiers``
block + ``plugin.loaded``/``plugin.unloaded`` events from the loader, the
``brief.completed`` event emitted by ``SessionStore.set_status`` at terminal
statuses, and the additive ``tier`` field on GET /api/plugins.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.agent import store as agent_store
from app.ext import loader
from app.ext.sdk import DEFAULT_TIER, VALID_TIERS, validate_manifest


class _RecordingBus:
    """Stand-in for the shared bus that records every publish call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def publish(self, event_type: str, payload: dict) -> list:
        self.calls.append((event_type, dict(payload)))
        return []

    def events(self, event_type: str) -> list[dict]:
        return [payload for etype, payload in self.calls if etype == event_type]


@pytest.fixture(autouse=True)
def _clean_loader():
    loader.reset()
    yield
    loader.reset()


# --- helpers ------------------------------------------------------------------


def _manifest(slug: str, **extra) -> dict:
    base = {
        "slug": slug,
        "version": "1.0.0",
        "description": f"{slug} fixture",
        "entrypoint": f"{slug}:P",
        "permissions": [],
    }
    base.update(extra)
    return base


def _write_plugin(root: Path, slug: str, **extra) -> None:
    pkg = root / slug
    pkg.mkdir(parents=True, exist_ok=True)
    class_name = "".join(part.capitalize() for part in slug.split("_")) or "P"
    (pkg / "plugin.json").write_text(
        json.dumps(_manifest(slug, entrypoint=f"{slug}:{class_name}", **extra)), encoding="utf-8"
    )
    (pkg / "__init__.py").write_text('"""W5-A fixture plugin."""\n', encoding="utf-8")
    (pkg / f"{slug}.py").write_text(
        "from app.ext.sdk import Plugin\n"
        "\n"
        "\n"
        f"class {class_name}(Plugin):\n"
        f'    slug = "{slug}"\n'
        '    version = "1.0.0"\n'
        f'    description = "{slug} fixture"\n'
        "    permissions = []\n",
        encoding="utf-8",
    )


# --- manifest tier validation ---------------------------------------------------


def test_manifest_accepts_tier_core():
    assert validate_manifest(_manifest("core_ok", tier="core"))["tier"] == "core"


def test_manifest_accepts_tier_optional():
    assert validate_manifest(_manifest("opt_ok", tier="optional"))["tier"] == "optional"


def test_manifest_missing_tier_is_valid():
    assert "tier" not in validate_manifest(_manifest("no_tier"))


def test_manifest_rejects_unknown_tier():
    with pytest.raises(ValueError, match="tier"):
        validate_manifest(_manifest("bad_tier", tier="banana"))


def test_default_tier_constant_matches_valid_set():
    assert DEFAULT_TIER == "optional" and set(VALID_TIERS) == {
        "core",
        "optional",
        "reference",
        "experimental",
    }


# --- loader: tiers in report + plugin_report -------------------------------------


def test_load_all_report_carries_tiers(tmp_path):
    _write_plugin(tmp_path, "alpha_core", tier="core")
    _write_plugin(tmp_path, "beta_opt")  # no tier -> optional
    _, report = loader.load_all(tmp_path)
    assert sorted(report["ok"]) == ["alpha_core", "beta_opt"]
    assert report["tiers"] == {"alpha_core": "core", "beta_opt": "optional"}


def test_plugin_report_reflects_core_and_optional(tmp_path):
    _write_plugin(tmp_path, "alpha_core", tier="core")
    _write_plugin(tmp_path, "beta_opt", tier="optional")
    rep = loader.plugin_report(tmp_path)
    assert set(rep) == {"alpha_core", "beta_opt"}
    assert rep["alpha_core"]["tier"] == "core"
    assert rep["beta_opt"]["tier"] == "optional"
    for info in rep.values():  # nothing disabled, loader never ran here
        assert info["enabled"] is True
        assert set(info) == {"version", "description", "tier", "enabled"}


def test_plugin_report_marks_disabled_plugins(tmp_path):
    _write_plugin(tmp_path, "alpha_core", tier="core")
    _write_plugin(tmp_path, "beta_opt")
    (tmp_path / ".disabled.txt").write_text("alpha_core\n", encoding="utf-8")
    rep = loader.plugin_report(tmp_path)
    assert rep["alpha_core"]["enabled"] is False
    assert rep["beta_opt"]["enabled"] is True
    assert rep["alpha_core"]["tier"] == "core"


def test_loaded_and_unloaded_events_published(monkeypatch, tmp_path):
    fake = _RecordingBus()
    monkeypatch.setattr(loader, "bus", fake)
    _write_plugin(tmp_path, "alpha_core", tier="core")
    _write_plugin(tmp_path, "beta_opt")
    loader.load_all(tmp_path)
    loaded = [e for e in fake.events("plugin.loaded") if set(e["loaded"]) == {"alpha_core", "beta_opt"}]
    assert len(loaded) == 1
    assert loaded[0]["failed"] == []
    assert loader.unload("alpha_core") is True
    assert fake.events("plugin.unloaded") == [{"slug": "alpha_core"}]
    with pytest.raises(KeyError):
        loader.get_plugin("alpha_core")  # gone from the live registry


def test_unload_of_unknown_slug_publishes_nothing(monkeypatch):
    fake = _RecordingBus()
    monkeypatch.setattr(loader, "bus", fake)
    assert loader.unload("never_loaded") is False
    assert fake.events("plugin.unloaded") == []


# --- brief.completed on terminal session status ----------------------------------


def test_brief_completed_published_on_done(monkeypatch, tmp_path):
    fake = _RecordingBus()
    monkeypatch.setattr(agent_store, "bus", fake)
    st = agent_store.SessionStore(root=tmp_path / "sessions")
    sid = st.create({"title": "Test brief", "objective": "check events"})
    st.set_status(sid, "running")
    assert fake.events("brief.completed") == []
    st.set_status(sid, "done")
    fired = fake.events("brief.completed")
    assert len(fired) == 1
    assert fired[0] == {
        "session_id": sid,
        "kind": "research",
        "title": "Test brief",
        "status": "done",
    }


def test_brief_completed_published_on_error_status(monkeypatch, tmp_path):
    fake = _RecordingBus()
    monkeypatch.setattr(agent_store, "bus", fake)
    st = agent_store.SessionStore(root=tmp_path / "sessions")
    sid = st.create({"title": "Failing brief", "kind": "panel"})
    st.set_status(sid, "error")
    assert fake.events("brief.completed") == [
        {"session_id": sid, "kind": "panel", "title": "Failing brief", "status": "error"}
    ]


def test_brief_completed_never_breaks_the_brief(monkeypatch, tmp_path):
    class _Boom:
        @staticmethod
        def publish(*_a, **_k):
            raise RuntimeError("bus down")

    monkeypatch.setattr(agent_store, "bus", _Boom())
    st = agent_store.SessionStore(root=tmp_path / "sessions")
    sid = st.create({"title": "Resilient"})
    st.set_status(sid, "done")  # must not raise
    assert st.get(sid)["status"] == "done"


# --- HTTP contract: tier on the list endpoint ------------------------------------


def test_list_endpoint_includes_tier():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        res = client.get("/api/plugins")
    assert res.status_code == 200
    body = res.json()
    assert isinstance(body.get("plugins"), list)
    assert body["plugins"], "expected at least the bundled hello_notifier plugin"
    for entry in body["plugins"]:
        assert entry["tier"] in {"core", "optional", "reference", "experimental"}
