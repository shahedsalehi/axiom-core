"""Tests for optional axiom_journal plugin."""

import json
from pathlib import Path

from axiom_journal import AxiomJournalPlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_journal_plugin_ui(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = AxiomJournalPlugin()
    ctx = PluginContext("axiom_journal", data_dir=tmp_path)
    inst.setup(ctx)
    validate_ui_spec(inst.ui_spec(ctx))
