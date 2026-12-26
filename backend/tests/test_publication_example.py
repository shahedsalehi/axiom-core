"""Keep the published walkthrough's expected output tied to the real engine."""

import runpy
import sys
from pathlib import Path

import pandas as pd
import pytest

from app.agent.research_export import export_plan
from app.engine.engine import BacktestConfig, run_backtest

ROOT = Path(__file__).resolve().parents[2]


def test_synthetic_swing_walkthrough_matches_documented_result(monkeypatch, capsys):
    script = ROOT / "tools" / "reproduce-swing-example.py"
    monkeypatch.setattr(sys, "argv", [str(script)])
    runpy.run_path(str(script), run_name="__main__")
    report = capsys.readouterr().out
    assert "| 2026-01-08 | 104.00 | 2026-01-13 | 116.00 | 11.50 |" in report
    assert "Flat closes produce 0 trades." in report


def test_published_example_signals_are_causal_at_each_warm_prefix():
    bars = pd.read_csv(ROOT / "examples" / "swing-bars.csv", index_col="Date", parse_dates=True)
    config = BacktestConfig(
        symbol="SYNTH",
        strategy="sma_cross",
        strategy_params={"fast": 2, "slow": 3},
        start=str(bars.index[0].date()),
        end=str(bars.index[-1].date()),
        execution="next_open",
    )
    complete = run_backtest(bars, config)
    for count in range(5, len(bars)):
        prefix = bars.iloc[:count]
        truncated = run_backtest(prefix, config)
        pd.testing.assert_series_equal(complete.signals.loc[prefix.index], truncated.signals)


@pytest.mark.parametrize("sizing_mode", ["fixed_fraction", "volatility_target"])
def test_next_open_size_ignores_that_sessions_high_low_and_close(sizing_mode):
    dates = pd.bdate_range("2024-01-02", periods=40)
    bars = pd.DataFrame({"Open": 100.0, "High": 102.0, "Low": 98.0, "Close": 100.0, "Volume": 1_000}, index=dates)
    bars.loc[dates[-1], ["Open", "High", "Low", "Close"]] = [101, 103, 99, 102]
    changed = bars.copy()
    changed.loc[dates[-1], ["High", "Low", "Close"]] = [300, 90, 250]
    cfg = BacktestConfig(
        symbol="SYNTH", strategy="buy_and_hold", strategy_params={},
        start=str(dates[0].date()), end=str(dates[-1].date()), execution="next_open",
        sizing_mode=sizing_mode,
    )
    baseline = run_backtest(bars, cfg).equity_curve
    perturbed = run_backtest(changed, cfg).equity_curve
    assert baseline["position"].iloc[-1] > 0
    pd.testing.assert_series_equal(baseline["position"], perturbed["position"])
    assert baseline["equity"].iloc[-1] != perturbed["equity"].iloc[-1]


def test_editorial_handoff_keeps_evidence_gaps_and_unsupported_claims():
    plan = {
        "title": "Synthetic publication review",
        "symbol": "SYNTH",
        "report": "# Market evidence\nThe two inputs disagree.\n\n## TRADE PLAN\nPrivate order note.",
        "evidence_coverage": {"missing": ["SYNTH"]},
        "critique": {
            "strengths": ["The disagreement is explicit."],
            "unsupported_claims": ["The trade effect is uncertain."],
            "data_gaps": ["A provider session is missing."],
        },
    }
    handoff = export_plan("synthetic-pub", plan)
    report = handoff["body_md"]
    assert "The two inputs disagree." in report
    assert "**Evidence trail missing:** SYNTH" in report
    assert "### Strengths\n\n- The disagreement is explicit." in report
    assert "### Unsupported claims\n\n- The trade effect is uncertain." in report
    assert "### Data gaps\n\n- A provider session is missing." in report
    assert "Private order note." not in report
