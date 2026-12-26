"""Tests for the risk_guard dogfood ext plugin (task W5-B).

Proves the post-fill risk guard enforces limits via ``trade.recorded``,
persists state, handles daily loss, reports/resets, and recovers from
corrupt state — using isolated tmp plugin dirs so hello_notifier and
strategy_momentum stay out.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from app.core.events import bus
from app.ext import loader
from app.ext.sdk import PluginContext, validate_manifest

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_SRC = REPO_ROOT / "plugins" / "risk_guard"

SLUG = "risk_guard"


def _copy_plugins(tmp_path: Path) -> Path:
    """Build a tmp plugins/ dir containing only risk_guard (isolated)."""
    root = tmp_path / "plugins"
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(PLUGIN_SRC, root / SLUG)
    # ensure disabled file exists but does not block risk_guard
    # (empty file is fine; loader creates template if missing)
    return root


def _factory_for(root: Path):
    return lambda manifest: PluginContext(manifest["slug"], data_dir=root / "data" / manifest["slug"])


@pytest.fixture(autouse=True)
def _clean_state():
    loader.reset()
    bus.clear()
    yield
    loader.reset()
    bus.clear()


# --- manifest ----------------------------------------------------------------


def test_manifest_validates_and_tier_core():
    raw = json.loads((PLUGIN_SRC / "plugin.json").read_text(encoding="utf-8"))
    manifest = validate_manifest(raw)
    assert manifest["slug"] == SLUG
    assert manifest["version"] == "1.0.0"
    assert manifest["entrypoint"] == "guard:RiskGuardPlugin"
    # T2.2: risk_guard now declares its actual caps
    assert "events.subscribe" in manifest["permissions"]
    assert "events.publish" in manifest["permissions"]
    assert "files.write" in manifest["permissions"]
    assert manifest["tier"] == "core"
    assert (PLUGIN_SRC / "guard.py").exists()
    assert (PLUGIN_SRC / "__init__.py").exists()


# --- loading + hook dispatch + state persistence -------------------------------


def test_load_and_no_violation_then_oversized_violation_and_state_persisted(tmp_path):
    root = _copy_plugins(tmp_path)
    registry, report = loader.load_all(root, _factory_for(root))

    assert SLUG in report["ok"]
    instance = registry[SLUG]
    assert type(instance).__name__ == "RiskGuardPlugin"
    assert instance.slug == SLUG

    violations: list[dict] = []
    off = bus.subscribe("risk.violation", lambda p: violations.append(p))
    try:
        # small fills: 10 * $10 = $100 notional each -> well under 10% of 100k
        bus.publish("trade.recorded", {"symbol": "AAPL", "side": "buy", "qty": 10, "price": 10, "ts": "2026-01-01T00:00:00Z"})
        bus.publish("trade.recorded", {"symbol": "AAPL", "side": "buy", "qty": 5, "price": 12, "ts": "2026-01-01T00:01:00Z"})
        assert violations == []

        # oversized fill: 1000 * $50 = $50k > 10% (10k) => position_limit
        bus.publish("trade.recorded", {"symbol": "TSLA", "side": "buy", "qty": 1000, "price": 50, "ts": "2026-01-01T00:02:00Z"})
        assert any(v.get("rule") == "position_limit" for v in violations), f"expected position_limit, got {violations}"

        # state.json persisted under plugin's data dir
        data_dir = root / "data" / SLUG
        state_file = data_dir / "state.json"
        assert state_file.exists(), "state.json should be persisted after trades"
        data = json.loads(state_file.read_text(encoding="utf-8"))
        # persisted positions should contain both symbols (or at least TSLA)
        assert "positions" in data
        assert "TSLA" in data["positions"] or "AAPL" in data["positions"]
    finally:
        off()


def test_daily_loss_violation(tmp_path):
    root = _copy_plugins(tmp_path)
    loader.load_all(root, _factory_for(root))

    violations: list[dict] = []
    off = bus.subscribe("risk.violation", lambda p: violations.append(p))
    try:
        # Buy 100 @100 = 10k, then sell 100 @60 = loss 4000 > 3% of 100k (3000)
        bus.publish("trade.recorded", {"symbol": "AAPL", "side": "buy", "qty": 100, "price": 100, "ts": "2026-01-01T00:00:00Z"})
        bus.publish("trade.recorded", {"symbol": "AAPL", "side": "sell", "qty": 100, "price": 60, "ts": "2026-01-01T00:01:00Z"})
        assert any(v.get("rule") == "daily_loss" and v.get("severity") == "high" for v in violations), f"expected daily_loss high, got {violations}"
    finally:
        off()


def test_risk_report_and_reset(tmp_path):
    root = _copy_plugins(tmp_path)
    loader.load_all(root, _factory_for(root))

    bus.publish("trade.recorded", {"symbol": "MSFT", "side": "buy", "qty": 20, "price": 100, "ts": "2026-01-01T00:00:00Z"})

    report = loader.invoke_command("risk.report", {})
    assert "equity_assumed" in report
    assert report["equity_assumed"] == 100_000  # conservative default when no equity config
    assert "positions" in report and "MSFT" in report["positions"]
    assert "total_exposure_pct" in report
    assert "daily_pnl_approx" in report
    assert "violations_recent" in report
    assert "config" in report
    assert report["config"]["max_position_pct"] == 0.10
    assert report["config"]["max_positions"] == 8

    # reset clears state
    reset_out = loader.invoke_command("risk.reset", {})
    assert reset_out.get("ok") is True

    report2 = loader.invoke_command("risk.report", {})
    assert report2["positions"] == {}
    assert report2["daily_pnl_approx"] == 0.0

    # state file cleared
    state_file = root / "data" / SLUG / "state.json"
    # either removed or empty dict persisted
    if state_file.exists():
        data = json.loads(state_file.read_text(encoding="utf-8"))
        assert data.get("positions") in (None, {},) or data.get("positions") == {}
        assert data.get("daily_pnl", 0.0) == 0.0


def test_corrupt_state_recovers(tmp_path):
    root = _copy_plugins(tmp_path)
    loader.load_all(root, _factory_for(root))

    # ensure data dir exists via a trade
    bus.publish("trade.recorded", {"symbol": "NVDA", "side": "buy", "qty": 1, "price": 10, "ts": "2026-01-01T00:00:00Z"})

    data_dir = root / "data" / SLUG
    state_file = data_dir / "state.json"
    assert state_file.exists()
    # corrupt it
    state_file.write_text("{{ not json", encoding="utf-8")

    # Publishing another trade should NOT raise, and should recover
    # Need to trigger _load_state on next publish? Actually load happened at setup;
    # corrupt recovery is tested by publishing trade that internally calls _save_state
    # and the next load path: we force a reload by unloading and reloading.
    loader.reset()
    bus.clear()
    # reload - setup should handle corrupt file gracefully
    registry, report = loader.load_all(root, _factory_for(root))
    assert SLUG in report["ok"]

    # after reload with garbage, publish trade should succeed without exception
    violations: list[dict] = []
    off = bus.subscribe("risk.violation", lambda p: violations.append(p))
    try:
        bus.publish("trade.recorded", {"symbol": "NVDA", "side": "buy", "qty": 2, "price": 20, "ts": "2026-01-01T00:02:00Z"})
        # no exception => pass, state file should now be valid json
        assert state_file.exists()
        data = json.loads(state_file.read_text(encoding="utf-8"))
        assert "positions" in data
    finally:
        off()
