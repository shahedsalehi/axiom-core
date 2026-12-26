"""Tests for optional axiom_broker_desk plugin safety invariants."""

import json
from pathlib import Path

from axiom_broker_desk import AxiomBrokerDeskPlugin

from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec


def test_broker_desk_safety_invariants(tmp_path):
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    assert "broker.paper" in manifest["permissions"]
    assert "broker.live" not in manifest["permissions"]

    inst = AxiomBrokerDeskPlugin()
    ctx = PluginContext(
        "axiom_broker_desk",
        config={"mode": "paper", "risk_pct": 1.0, "max_position_pct": 10.0},
        data_dir=tmp_path,
    )
    inst.setup(ctx)

    # Short selling forbidden
    short = inst.paper_preview(ctx, {"symbol": "SPY", "side": "short", "entry": 500, "stop": 510, "household_nav": 50000})
    assert short["ok"] is False

    # Missing/inverted stop refused
    bad_stop = inst.paper_preview(ctx, {"symbol": "SPY", "side": "buy", "entry": 500, "stop": 505, "household_nav": 50000})
    assert bad_stop["ok"] is False

    # Risk-budget sizing: 1% of 50k = $500; $15/share risk -> floor(500/15) = 33; capped at 10% ($5000/500 = 10 shares)
    good = inst.paper_preview(ctx, {"symbol": "SPY", "side": "buy", "entry": 500, "stop": 485, "household_nav": 50000})
    assert good["ok"] is True
    assert good["qty"] == 10
    assert good["capped_by_position_limit"] is True
    assert good["dry_run"] is True
    validate_ui_spec(inst.ui_spec(ctx))
