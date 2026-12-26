"""Tests for optional axiom_crypto plugin."""

import json
from pathlib import Path

from axiom_crypto import AxiomCryptoPlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_crypto_plugin(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = AxiomCryptoPlugin()
    ctx = PluginContext("axiom_crypto", data_dir=tmp_path)
    assert len(inst.overview(ctx, {})["pairs"]) == 3
    assert len(inst.collect_data_providers()) == 1
    validate_ui_spec(inst.ui_spec(ctx))
