"""Tests for the market_snapshot dogfood ext plugin (task W5-C).

Proves a marketplace "data provider / dashboard widget" plugin ships end to
end: manifest validation (tier optional), isolated loading through
``load_all``, journaling of ``brief.completed`` / ``trade.recorded`` events
with max_journal trimming, resilient reads of a corrupt journal, and the
read-only ``snapshot.capture`` command against a monkeypatched DataFetcher
(no real network anywhere).
"""

from __future__ import annotations

import json
import logging
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from app.core.events import bus
from app.ext import loader
from app.ext.sdk import PluginContext, validate_manifest

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_SRC = REPO_ROOT / "plugins" / "market_snapshot"

SLUG = "market_snapshot"


def _copy_plugin(tmp_path: Path) -> Path:
    """Build a tmp plugins/ dir containing only market_snapshot."""
    root = tmp_path / "plugins"
    shutil.copytree(PLUGIN_SRC, root / SLUG, ignore=shutil.ignore_patterns("__pycache__"))
    return root


def _factory_for(root: Path, config: dict | None = None):
    return lambda manifest: PluginContext(
        manifest["slug"], config=dict(config or {}), data_dir=root / "data" / manifest["slug"]
    )


@pytest.fixture(autouse=True)
def _clean_bus_and_loader():
    """Start/end each test with no live plugins and an empty bus."""
    loader.reset()
    bus.clear()
    yield
    loader.reset()
    bus.clear()


def _journal_file(root: Path) -> Path:
    return root / "data" / SLUG / "journal.jsonl"


# --- manifest ----------------------------------------------------------------


def test_manifest_validates_optional_tier():
    raw = json.loads((PLUGIN_SRC / "plugin.json").read_text(encoding="utf-8"))
    manifest = validate_manifest(raw)
    assert manifest["slug"] == SLUG
    assert manifest["version"] == "1.0.0"
    assert manifest["description"] == (
        "Market journal + on-demand quote snapshots for configured symbols"
    )
    assert manifest["entrypoint"] == "snapshot:MarketSnapshotPlugin"
    # T2.2: granular permissions — accept new set as long as required caps present
    assert "market_data.read" in manifest["permissions"] or "data.read" in manifest["permissions"]
    assert "events.subscribe" in manifest["permissions"]
    assert "files.write" in manifest["permissions"]
    assert manifest["tier"] == "optional"
    assert (PLUGIN_SRC / "snapshot.py").exists()
    assert (PLUGIN_SRC / "__init__.py").exists()


# --- loading + journal hooks ---------------------------------------------------


def test_load_all_and_event_hooks_write_journal(tmp_path, caplog):
    root = _copy_plugin(tmp_path)
    registry, report = loader.load_all(root, _factory_for(root))

    assert report["ok"] == [SLUG]
    assert report["failed"] == []
    instance = registry[SLUG]
    assert type(instance).__name__ == "MarketSnapshotPlugin"
    assert instance.slug == SLUG
    assert instance.version == "1.0.0"
    assert "market_data.read" in instance.permissions or "data.read" in instance.permissions
    assert instance.tier == "optional"

    plugin_logger = "axiom.ext.plugins." + SLUG
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=plugin_logger):
        bus.publish(
            "brief.completed",
            {"session_id": "s-1", "kind": "morning", "title": "Morning brief", "status": "done"},
        )
        bus.publish(
        "trade.recorded",
        {"symbol": "MSFT", "side": "buy", "qty": 10, "price": 512.25, "ts": "2026-08-23T14:00:00Z"},
    )

    lines = _journal_file(root).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2

    out = loader.invoke_command("market.journal", {"limit": 10})
    assert out["total"] == 2
    assert [e["event"] for e in out["entries"]] == ["trade.recorded", "brief.completed"]
    assert out["entries"][0]["payload"]["symbol"] == "MSFT"
    assert out["entries"][1]["payload"]["session_id"] == "s-1"
    datetime.fromisoformat(out["entries"][0]["ts"])  # iso8601 parseable


def test_journal_trims_to_max_journal(tmp_path):
    root = _copy_plugin(tmp_path)
    loader.load_all(root, _factory_for(root, config={"max_journal": 3}))

    for i in range(1, 6):
        bus.publish("brief.completed", {"session_id": f"s-{i}", "kind": "x", "title": "t", "status": "ok"})

    lines = [ln for ln in _journal_file(root).read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 3, "oldest journal lines must be trimmed"

    out = loader.invoke_command("market.journal", {})
    assert out["total"] == 3
    sessions = [e["payload"]["session_id"] for e in out["entries"]]
    assert sessions == ["s-5", "s-4", "s-3"], "newest-first with oldest dropped"
    assert out["entries"][0]["ts"] >= out["entries"][-1]["ts"]


# --- snapshot.capture ------------------------------------------------------------


def test_capture_without_symbols_returns_error_shape(tmp_path):
    root = _copy_plugin(tmp_path)
    loader.load_all(root, _factory_for(root))  # default config: symbols []

    out = loader.invoke_command("snapshot.capture", {})
    assert out == {"error": "no symbols configured"}

    out = loader.invoke_command("snapshot.capture", {"symbols": ["   "]})
    assert out == {"error": "no symbols configured"}


def test_capture_with_monkeypatched_fetcher(tmp_path, monkeypatch):
    from app.data import fetcher as fetcher_mod

    class FakeFetcher:
        def __init__(self, cache=None):
            self.cache = cache

        def get_quotes(self, symbols):
            self.last_symbols = list(symbols)
            # The fake knows every symbol except NOPE (a deliberate error row).
            return [
                {"symbol": s, "price": 101.5} if s != "NOPE" else {"symbol": s, "error": "no data for NOPE"}
                for s in symbols
            ]

    fake = FakeFetcher()
    monkeypatch.setattr(fetcher_mod, "DataFetcher", lambda cache=None: fake)

    root = _copy_plugin(tmp_path)
    loader.load_all(root, _factory_for(root, config={"symbols": ["cfg_only"]}))

    out = loader.invoke_command("snapshot.capture", {"symbols": [" aapl ", "NOPE"]})

    assert fake.last_symbols == ["AAPL", "NOPE"], "symbols normalized upper/dedupe"
    assert datetime.fromisoformat(out["captured_at"])
    assert out["quotes"]["AAPL"]["price"] == pytest.approx(101.5)
    assert datetime.fromisoformat(out["quotes"]["AAPL"]["ts"])
    assert "NOPE" not in out["quotes"] or "error" in out["quotes"]["NOPE"]
    assert isinstance(out["quotes"]["NOPE"].get("error"), str)
    assert out["errors_count"] == 1

    # Payload omitted -> falls back to configured symbols.
    out_cfg = loader.invoke_command("snapshot.capture", {})
    assert out_cfg["quotes"]["CFG_ONLY"]["price"] == pytest.approx(101.5)


# --- corrupt journal -------------------------------------------------------------


def test_corrupt_journal_skips_bad_lines_and_keeps_working(tmp_path):
    root = _copy_plugin(tmp_path)
    loader.load_all(root, _factory_for(root))

    bus.publish("brief.completed", {"session_id": "s-ok", "kind": "x", "title": "t", "status": "ok"})
    journal = _journal_file(root)
    journal.write_text(
        journal.read_text(encoding="utf-8") + "<<<garbage not json>>>\n", encoding="utf-8"
    )

    out = loader.invoke_command("market.journal", {"limit": 50})
    assert out["total"] == 1, "bad line must not be counted as an entry"
    assert out["skipped"] == 1
    assert out["entries"][0]["payload"]["session_id"] == "s-ok"

    # Appending after corruption still works and the bad line stays skipped.
    bus.publish("trade.recorded", {"symbol": "TSLA", "side": "sell", "qty": 2, "price": 300.0, "ts": "z"})
    out = loader.invoke_command("market.journal", {})
    assert out["total"] == 2
    assert out["skipped"] == 1
    assert out["entries"][0]["payload"]["symbol"] == "TSLA"


# --- disk-error resilience ---------------------------------------------------------


def test_hook_disk_error_never_breaks_publishing(tmp_path, caplog):
    root = _copy_plugin(tmp_path)
    blocker = tmp_path / "blocker.txt"
    blocker.write_text("a file where the data dir should be", encoding="utf-8")

    def factory(manifest):
        return PluginContext(manifest["slug"], data_dir=blocker)

    loader.load_all(root, factory)
    # A hook that returns None on success is indistinguishable from a failed
    # handler in the result list (the bus yields None for both) — so prove
    # resilience via the plugin's own error log: the disk failure was caught,
    # logged, and never propagated.
    plugin_logger = "axiom.ext.plugins." + SLUG
    with caplog.at_level(logging.ERROR, logger=plugin_logger):
        results = bus.publish(
            "brief.completed", {"session_id": "s-disk", "kind": "x", "title": "t", "status": "ok"}
        )
    assert len(results) == 1
    assert any("journal append failed" in r.message for r in caplog.records), (
        "disk failure must be caught and logged inside the hook, not raised"
    )

    out = loader.invoke_command("market.journal", {})
    assert out["entries"] == [] and out["total"] == 0, "unreadable journal degrades to empty"
