"""Tests for the reference watchlists plugin."""

from __future__ import annotations

import json
from pathlib import Path

from watchlists import WatchlistsPlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_manifest_and_ui_spec(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = WatchlistsPlugin()
    ctx = PluginContext("watchlists", data_dir=tmp_path)
    inst.setup(ctx)
    spec = inst.ui_spec(ctx)
    validate_ui_spec(spec)
    assert spec["title"] == "Watchlists"
    inst.teardown()


def test_save_and_list_watchlists_with_mock_kv(tmp_path):
    mem: dict[str, object] = {}

    class _MockKV:
        def get(self, key, default=None):
            return mem.get(key, default)

        def set(self, key, value):
            mem[key] = value

    inst = WatchlistsPlugin()
    ctx = PluginContext("watchlists", data_dir=tmp_path)
    ctx.kv = _MockKV()
    inst.setup(ctx)

    saved = inst.save_watchlist(ctx, {"name": "Swing", "symbols": "msft, aapl, MSFT"})
    assert saved["ok"] is True
    assert saved["symbols"] == ["AAPL", "MSFT"]

    listed = inst.list_watchlists(ctx, {})
    assert listed["count"] == 1
    assert listed["lists"][0]["name"] == "Swing"
