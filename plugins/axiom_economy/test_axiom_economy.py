"""Tests for optional axiom_economy plugin."""

import json
from pathlib import Path

from axiom_economy import AxiomEconomyPlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_economy_plugin_marks_uncalibrated(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = AxiomEconomyPlugin()
    ctx = PluginContext("axiom_economy", data_dir=tmp_path)
    out = inst.briefing(ctx, {})
    assert out["calibrated"] is False
    assert out["model_metadata"]["calibrated"] is False
    validate_ui_spec(inst.ui_spec(ctx))
