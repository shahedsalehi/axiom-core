"""Tests for the reference earnings_calendar plugin."""

from __future__ import annotations

import json
from pathlib import Path

from earnings_calendar import EarningsCalendarPlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_manifest_and_etf_handling(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    inst = EarningsCalendarPlugin()
    ctx = PluginContext("earnings_calendar", data_dir=tmp_path)
    inst.setup(ctx)

    res = inst.lookup_estimates(ctx, {"symbols": ["AAPL", "SPY"], "days": 45})
    assert res["ok"] is True
    by_sym = {i["symbol"]: i for i in res["items"]}
    assert by_sym["SPY"]["source_kind"] == "inapplicable_etf"
    assert by_sym["AAPL"]["source_kind"] == "provider_estimate"
    validate_ui_spec(inst.ui_spec(ctx))
    inst.teardown()
