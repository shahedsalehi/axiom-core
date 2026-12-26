"""Tests for experimental voice plugin."""

import json
from pathlib import Path

from voice import VoicePlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_voice_status_and_ui(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = VoicePlugin()
    ctx = PluginContext("voice", data_dir=tmp_path)
    inst.setup(ctx)
    inst.on_brief_completed({"session_id": "brief-42"})
    assert inst._last_brief_id == "brief-42"
    validate_ui_spec(inst.ui_spec(ctx))
