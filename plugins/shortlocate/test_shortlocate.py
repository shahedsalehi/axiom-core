"""Tests for experimental shortlocate plugin."""

import json
from pathlib import Path

from shortlocate import ShortLocatePlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_shortlocate_labels_heuristic_and_validates_ui(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = ShortLocatePlugin()
    ctx = PluginContext("shortlocate", data_dir=tmp_path)
    res = inst.estimate_fee(ctx, {"symbol": "QQQ", "annualized_vol_pct": 28.0})
    assert res["source"] == "heuristic_realized_vol"
    assert res["calibrated"] is False
    assert res["borrow_fee_bp"] == 25
    validate_ui_spec(inst.ui_spec(ctx))
