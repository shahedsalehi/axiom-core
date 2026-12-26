"""Tests for experimental fail-closed day_desk plugin."""

import json
from pathlib import Path

from day_desk import DayDeskPlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_day_desk_fails_closed_when_unverified(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = DayDeskPlugin()
    ctx = PluginContext("day_desk", data_dir=tmp_path)
    st = inst.guard_status(None)
    assert st["status"] == "unknown"
    assert st["live_entry_allowed"] is False

    sim_block = inst.simulate_check({"day_trades_5d": 3, "intraday_pnl_pct": -2.5})
    assert sim_block["allowed_in_sim"] is False
    assert len(sim_block["reasons"]) == 2
    validate_ui_spec(inst.ui_spec(ctx))
