"""Tests for experimental surveillance plugin."""

import json
from pathlib import Path

from surveillance import SurveillancePlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_surveillance_pure_rules(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = SurveillancePlugin()
    ctx = PluginContext("surveillance", data_dir=tmp_path)
    out = inst.check_behavior(
        ctx,
        {"trades": [{"date": "2026-01-02", "r_multiple": 0.15}] * 5},
    )
    assert out["early_cut_count"] == 5
    assert out["overtrade_days"] == ["2026-01-02"]
    validate_ui_spec(inst.ui_spec(ctx))
