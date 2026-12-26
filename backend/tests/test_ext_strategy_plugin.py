"""Tests for the strategy_momentum dogfood ext plugin (task W4-L).

Proves a real trading strategy can ship through the axiom.ext marketplace
loader: manifest validation, isolated loading (hello_notifier stays out),
engine registration via ``register_strategy``, signal generation on a
synthetic OHLCV frame (at least one entry AND one exit), and unload cleanup.
"""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.core.events import bus
from app.engine import strategies as strat_mod
from app.ext import loader
from app.ext.sdk import PluginContext, validate_manifest

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_SRC = REPO_ROOT / "plugins" / "strategy_momentum"
HELLO_SRC = REPO_ROOT / "plugins" / "hello_notifier"

SLUG = "strategy_momentum"
STRATEGY_NAME = "strategy_momentum"


def _copy_plugins(tmp_path: Path) -> Path:
    """Build a tmp plugins/ dir: strategy_momentum + hello_notifier disabled."""
    root = tmp_path / "plugins"
    shutil.copytree(PLUGIN_SRC, root / SLUG)
    shutil.copytree(
        HELLO_SRC,
        root / "hello_notifier",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (root / loader.DISABLED_FILE).write_text("# pause the demo notifier\nhello_notifier\n", encoding="utf-8")
    return root


def _factory_for(root: Path):
    return lambda manifest: PluginContext(manifest["slug"], data_dir=root / "data" / manifest["slug"])


@pytest.fixture(autouse=True)
def _clean_registry():
    """Start/end each test with the plugin unloaded and the engine registry clean."""
    loader.reset()
    strat_mod.STRATEGIES.pop(STRATEGY_NAME, None)
    yield
    loader.reset()
    strat_mod.STRATEGIES.pop(STRATEGY_NAME, None)


def _make_ohlcv(prices: np.ndarray) -> pd.DataFrame:
    idx = pd.date_range("2024-01-01", periods=len(prices), freq="D")
    close = pd.Series(prices, index=idx, dtype=float)
    return pd.DataFrame(
        {
            "Open": close.shift(1).bfill(),
            "High": close * 1.01,
            "Low": close * 0.99,
            "Close": close,
            "Volume": 1_000_000.0,
        },
        index=idx,
    )


# --- manifest ----------------------------------------------------------------


def test_manifest_validates_and_matches_entrypoint():
    raw = json.loads((PLUGIN_SRC / "plugin.json").read_text(encoding="utf-8"))
    manifest = validate_manifest(raw)
    assert manifest["slug"] == SLUG
    assert manifest["version"] == "1.0.0"
    assert manifest["entrypoint"] == "momentum:MomentumStrategyPlugin"
    # T2.2: permissions now granular (market_data.read etc.); keep backward compat check as subset
    assert "data.read" in manifest["permissions"] or "market_data.read" in manifest["permissions"]
    assert (PLUGIN_SRC / "momentum.py").exists()
    assert (PLUGIN_SRC / "__init__.py").exists()


# --- loading (isolated from hello_notifier) -----------------------------------


def test_load_all_loads_plugin_with_hello_disabled(tmp_path):
    root = _copy_plugins(tmp_path)
    registry, report = loader.load_all(root, _factory_for(root))

    assert report["ok"] == [SLUG]
    assert report["failed"] == []
    assert [entry["slug"] for entry in report["skipped"]] == ["hello_notifier"]
    instance = registry[SLUG]
    assert type(instance).__name__ == "MomentumStrategyPlugin"
    assert instance.slug == SLUG
    assert instance.version == "1.0.0"
    assert "data.read" in instance.permissions or "market_data.read" in instance.permissions
    assert loader.get_plugin(SLUG) is instance


def test_brief_completed_hook_fires_while_loaded_only(tmp_path, caplog):
    root = _copy_plugins(tmp_path)
    loader.load_all(root, _factory_for(root))
    plugin_logger = "axiom.ext.plugins." + SLUG

    caplog.clear()
    with caplog.at_level(logging.INFO, logger=plugin_logger):
        bus.publish("brief.completed", {"brief_id": "b-42"})
    assert any("b-42" in rec.getMessage() for rec in caplog.records if rec.name == plugin_logger)

    assert loader.unload(SLUG) is True
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=plugin_logger):
        bus.publish("brief.completed", {"brief_id": "b-43"})
    assert not [rec for rec in caplog.records if rec.name == plugin_logger]


# --- registration + signals ----------------------------------------------------


def test_strategy_registered_and_generates_signals(tmp_path):
    root = _copy_plugins(tmp_path)
    loader.load_all(root, _factory_for(root))

    assert STRATEGY_NAME in strat_mod.STRATEGIES
    cls = strat_mod.get_strategy(STRATEGY_NAME)
    assert cls.label == "SMA Momentum Trend (plugin)"

    # Deterministic uptrend then downtrend -> one confirmed entry, one exit.
    up = np.linspace(100.0, 200.0, 120)
    down = np.linspace(200.0, 90.0, 120)
    df = _make_ohlcv(np.concatenate([up, down]))

    sig = cls({"fast": 5, "slow": 20}).generate_signals(df)

    assert isinstance(sig, pd.Series)
    assert len(sig) == len(df) and sig.index.equals(df.index)
    assert sig.notna().all()
    assert set(sig.unique()).issubset({0.0, 1.0})
    values = sig.to_numpy()
    entries = np.flatnonzero((values[1:] == 1.0) & (values[:-1] == 0.0)) + 1
    exits = np.flatnonzero((values[1:] == 0.0) & (values[:-1] == 1.0)) + 1
    assert len(entries) >= 1, "expected at least one long entry"
    assert len(exits) >= 1, "expected at least one exit back to flat"
    assert entries[0] < exits[0], "entry should precede exit"
    assert values[-1] == 0.0, "downtrend must end flat"

    # Default params path also works end-to-end.
    default_sig = cls({}).generate_signals(_make_ohlcv(np.concatenate([up, up])))
    assert default_sig.notna().all() and float(default_sig.iloc[-1]) == 1.0


def test_strategy_param_guards_and_short_frames(tmp_path):
    root = _copy_plugins(tmp_path)
    loader.load_all(root, _factory_for(root))
    cls = strat_mod.get_strategy(STRATEGY_NAME)

    with pytest.raises(ValueError):
        cls({"fast": 50, "slow": 20})
    with pytest.raises(ValueError):
        cls({"fast": 1, "slow": 3})

    tiny = _make_ohlcv(np.linspace(100.0, 110.0, 10))  # shorter than slow window
    sig = cls({"fast": 5, "slow": 20}).generate_signals(tiny)
    assert len(sig) == len(tiny) and float(sig.abs().sum()) == 0.0

    empty = cls({}).generate_signals(_make_ohlcv(np.array([], dtype=float)))
    assert len(empty) == 0


# --- unloading -----------------------------------------------------------------


def test_unload_removes_strategy_from_registry(tmp_path):
    root = _copy_plugins(tmp_path)
    loader.load_all(root, _factory_for(root))
    assert STRATEGY_NAME in strat_mod.STRATEGIES

    assert loader.unload(SLUG) is True
    assert STRATEGY_NAME not in strat_mod.STRATEGIES
    with pytest.raises(ValueError):
        strat_mod.get_strategy(STRATEGY_NAME)
    with pytest.raises(KeyError):
        loader.get_plugin(SLUG)
    assert loader.unload(SLUG) is False
