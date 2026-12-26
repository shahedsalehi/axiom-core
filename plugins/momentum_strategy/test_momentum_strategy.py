"""Tests for the reference momentum_strategy plugin."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
from momentum_strategy import MomentumStrategyPlugin

from app.ext.sdk import validate_manifest


def test_manifest_and_causal_prefix_invariance():
    manifest = json.loads((Path(__file__).parent / "plugin.json").read_text(encoding="utf-8"))
    validate_manifest(manifest)
    s_cls = MomentumStrategyPlugin().collect_strategies()[0][0]
    dates = pd.bdate_range("2024-01-02", periods=90)
    df = pd.DataFrame({"Close": np.linspace(100.0, 130.0, 90) + np.sin(np.arange(90))}, index=dates)
    full = s_cls().generate_signals(df)
    for n in (89, 75, 60):
        part = s_cls().generate_signals(df.iloc[:n].copy())
        assert np.allclose(full.iloc[:n].to_numpy(float), part.to_numpy(float), atol=1e-12, equal_nan=True)
