"""Tests for experimental unusual plugin."""

import json
from pathlib import Path

from unusual import UnusualPlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_unusual_job_and_ui(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = UnusualPlugin()
    ctx = PluginContext("unusual", data_dir=tmp_path)
    inst.setup(ctx)
    assert len(inst.collect_jobs()) == 1
    assert inst.scan(ctx)["source"] == "local_ohlcv"
    validate_ui_spec(inst.ui_spec(ctx))
