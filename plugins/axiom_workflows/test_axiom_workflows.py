"""Tests for optional axiom_workflows plugin."""

import json
from pathlib import Path

from axiom_workflows import AxiomWorkflowsPlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_workflows_plugin(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = AxiomWorkflowsPlugin()
    ctx = PluginContext("axiom_workflows", data_dir=tmp_path)
    assert inst.summary(ctx, {})["count"] == 3
    validate_ui_spec(inst.ui_spec(ctx))
