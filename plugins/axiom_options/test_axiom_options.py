"""Tests for optional axiom_options plugin."""

import json
from pathlib import Path

from axiom_options import AxiomOptionsPlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_options_bs_price_and_ui(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = AxiomOptionsPlugin()
    ctx = PluginContext("axiom_options", data_dir=tmp_path)
    call = inst.bs_price(ctx, {"spot": 100, "strike": 100, "dte": 365, "iv": 0.2, "rate": 0.05, "kind": "call"})
    assert call["ok"] is True
    assert call["calibrated"] is False
    assert 9.0 < call["value"] < 12.0
    validate_ui_spec(inst.ui_spec(ctx))
