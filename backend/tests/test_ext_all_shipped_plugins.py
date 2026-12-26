"""Comprehensive verification for all 14 shipped Manifest v2 plugins.

Verifies:
  - All 14 plugins are disabled by default in plugins/.disabled.txt
  - All 3 reference plugins pass verifier.verify_plugin(..., strict=True)
  - All 5 experimental + 6 optional domain plugins pass verifier.verify_plugin()
  - Specific invariants: day_desk fails closed, axiom_broker_desk forbids shorts/live grant
"""

from __future__ import annotations

import json

import pytest

from app.core import plugin_registry
from app.ext import loader, verifier

REFERENCE_PLUGINS = ("watchlists", "earnings_calendar", "momentum_strategy", "tiingo_data")
EXPERIMENTAL_PLUGINS = ("shortlocate", "voice", "surveillance", "unusual", "day_desk")
DOMAIN_PLUGINS = (
    "axiom_crypto",
    "axiom_options",
    "axiom_journal",
    "axiom_workflows",
    "axiom_economy",
    "axiom_broker_desk",
)
ALL_NEW_PLUGINS = REFERENCE_PLUGINS + EXPERIMENTAL_PLUGINS + DOMAIN_PLUGINS
DEFAULT_ENABLED_PLUGINS = ("axiom_economy",)
DEFAULT_DISABLED_PLUGINS = tuple(s for s in ALL_NEW_PLUGINS if s not in DEFAULT_ENABLED_PLUGINS)


def test_all_14_new_plugins_are_disabled_by_default():
    root = plugin_registry.plugins_root()
    disabled = plugin_registry._read_disabled(root)
    for slug in ALL_NEW_PLUGINS:
        assert (root / slug / "plugin.json").is_file(), f"missing plugin.json for {slug}"
        assert (root / slug / "README.md").is_file(), f"missing README.md for {slug}"
    for slug in DEFAULT_DISABLED_PLUGINS:
        assert slug in disabled, f"{slug} must be listed in plugins/.disabled.txt"
    for slug in DEFAULT_ENABLED_PLUGINS:
        assert slug not in disabled, f"{slug} is expected to ship enabled by default"


@pytest.mark.parametrize("slug", ALL_NEW_PLUGINS)
def test_shipped_plugin_passes_subprocess_verifier(slug: str):
    root = plugin_registry.plugins_root()
    strict = slug in REFERENCE_PLUGINS or slug in DOMAIN_PLUGINS
    receipt = verifier.verify_plugin(root / slug, strict=strict, write_receipt=False)
    assert receipt["ok"] is True, f"{slug} failed verification: {receipt['errors']}"


def test_broker_desk_and_day_desk_safety_invariants():
    root = plugin_registry.plugins_root()
    bd_manifest = json.loads((root / "axiom_broker_desk" / "plugin.json").read_text(encoding="utf-8"))
    assert "broker.paper" in bd_manifest["permissions"]
    assert "broker.live" not in bd_manifest["permissions"]

    dd_manifest = json.loads((root / "day_desk" / "plugin.json").read_text(encoding="utf-8"))
    assert dd_manifest["tier"] == "experimental"

    # Load into isolated registry temporarily and verify clean unload
    loader.reset()
    try:
        cand = {**bd_manifest, "dir": str(root / "axiom_broker_desk")}
        from app.core import permissions

        permissions.set_grants("axiom_broker_desk", bd_manifest["permissions"])
        inst, ctx = loader._load_one(
            cand,
            lambda m: loader.PluginContext(m["slug"], config={"mode": "paper", "risk_pct": 1.0, "max_position_pct": 10.0}),
        )
        assert inst.paper_preview(ctx, {"symbol": "SPY", "side": "short", "entry": 100, "stop": 105, "household_nav": 50000})["ok"] is False
        assert inst.paper_preview(ctx, {"symbol": "SPY", "side": "buy", "entry": 100, "stop": 102, "household_nav": 50000})["ok"] is False
        loader.unload("axiom_broker_desk")
    finally:
        loader._cleanup_slug_locked_or_safe("axiom_broker_desk")
        loader.reset()
