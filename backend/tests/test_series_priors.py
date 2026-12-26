"""Series priors validator tests (P0-4).

No network anywhere: frames are synthetic, the priors map is injected via
``load_priors`` monkeypatching or explicit ``priors=`` arguments, and caches
live under ``tmp_path``.
"""

from __future__ import annotations

import json

import pandas as pd
import pytest

import app.data.series_priors as priors
from app.data.local_cache import LocalCache


# --- helpers ------------------------------------------------------------------


def _mk_frame(last: float, rows: int = 60, freq: str = "B") -> pd.DataFrame:
    """Synthetic daily-style OHLCV frame ending at ``last``."""
    idx = pd.date_range(end="2026-08-24", periods=rows, freq=freq)
    step = 0.5
    closes = [last - step * (rows - 1 - i) for i in range(rows)]
    close = pd.Series(closes, index=idx)
    return pd.DataFrame(
        {
            "Open": close,
            "High": close + 1.0,
            "Low": close - 1.0,
            "Close": close,
            "Volume": [1000.0] * rows,
        },
        index=idx,
    )


_PRIOR_USD = {
    "currency": "USD",
    "freq": "1D",
    "price_range": [100.0, 200.0],
    "adjusted": True,
    "notes": "test prior",
}


def _tmp_cache(tmp_path) -> LocalCache:
    return LocalCache(root=tmp_path / "raw", intraday_root=tmp_path / "intraday")


# --- 1: missing file degrades to {} -------------------------------------------


def test_load_priors_missing_file_returns_empty(tmp_path):
    assert priors.load_priors(tmp_path / "nope.json") == {}


# --- 2: cached + reload on mtime ----------------------------------------------


def test_load_priors_cached_and_reloads_on_mtime(tmp_path):
    p = tmp_path / "priors.json"
    p.write_text(json.dumps({"AAA": dict(_PRIOR_USD)}), encoding="utf-8")
    priors.reload_priors()
    try:
        first = priors.load_priors(p)
        assert first["AAA"]["price_range"] == [100.0, 200.0]
        p.write_text(json.dumps({"AAA": dict(_PRIOR_USD, notes="v2")}), encoding="utf-8")
        # Explicit-path reads always hit disk (no stale cache on direct paths).
        second = priors.load_priors(p)
        assert second["AAA"]["notes"] == "v2"
    finally:
        priors.reload_priors()


# --- 3: happy path -------------------------------------------------------------


def test_check_symbol_pass_overall_true():
    df = _mk_frame(150.0)
    res = priors.check_symbol("TST", df, {"currency": "USD"}, priors={"TST": dict(_PRIOR_USD)})
    assert res == {
        "currency_ok": True,
        "freq_ok": True,
        "in_range": True,
        "range_notes": res["range_notes"],
        "overall": True,
    }
    assert priors.prior_warnings_for("TST", df, {"currency": "USD"}, priors={"TST": dict(_PRIOR_USD)}) == []


def test_check_symbol_unknown_symbol_overall_true():
    df = _mk_frame(150.0)
    res = priors.check_symbol("NOBODY", df, None, priors={})
    assert res["overall"] is True
    assert res["currency_ok"] is None and res["freq_ok"] is None and res["in_range"] is None


# --- 4: 20% slack boundaries ----------------------------------------------------


@pytest.mark.parametrize(
    ("last", "expected"),
    [
        (200.0, True),    # top of band
        (240.0, True),    # hi * 1.20 boundary still passes
        (240.01, False),  # just outside the slack fails
        (100.0, True),    # bottom of band
        (80.0, True),     # lo * 0.80 boundary still passes
        (79.99, False),   # just below the slack fails
        (1000.0, False),  # far outside fails
    ],
)
def test_range_slack_20pct_boundaries(last, expected):
    df = _mk_frame(last)
    res = priors.check_symbol("TST", df, None, priors={"TST": dict(_PRIOR_USD)})
    assert res["in_range"] is expected
    assert res["overall"] is expected


# --- 5: currency -----------------------------------------------------------------


def test_currency_mismatch_fails_overall():
    df = _mk_frame(150.0)
    res = priors.check_symbol("TST", df, {"currency": "EUR"}, priors={"TST": dict(_PRIOR_USD)})
    assert res["currency_ok"] is False
    assert res["overall"] is False
    warns = priors.prior_warnings_for("TST", df, {"currency": "EUR"}, priors={"TST": dict(_PRIOR_USD)})
    assert warns == [{"symbol": "TST", "issue": "currency_mismatch", "severity": "warning"}]


def test_currency_unknown_when_no_quote():
    df = _mk_frame(150.0)
    res = priors.check_symbol("TST", df, None, priors={"TST": dict(_PRIOR_USD)})
    assert res["currency_ok"] is None
    assert res["overall"] is True


# --- flag default -----------------------------------------------------------------


def test_priors_disabled_by_default(monkeypatch):
    monkeypatch.delenv("AXIOM_PRIORS_ENABLED", raising=False)
    assert priors.priors_enabled() is False
    from app.core.config import Settings

    assert Settings.load().priors_enabled is False
    monkeypatch.setenv("AXIOM_PRIORS_ENABLED", "1")
    assert priors.priors_enabled() is True
    assert Settings.load().priors_enabled is True


# --- 6a: quality_report gains prior_checks, warnings only, never fails -----------


def test_quality_report_prior_checks_warn_never_fail(tmp_path, monkeypatch):
    cache = _tmp_cache(tmp_path)
    cache.save("TST-TST", _mk_frame(1000.0))  # far above the [100, 200] band
    monkeypatch.setattr(priors, "load_priors", lambda path=None: {"TST-TST": dict(_PRIOR_USD)})
    monkeypatch.setenv("AXIOM_PRIORS_ENABLED", "1")

    rep = cache.quality_report("TST-TST")
    assert rep["cached"] is True
    assert rep["prior_checks"]["enabled"] is True
    issues = [w["issue"] for w in rep["prior_checks"]["warnings"]]
    assert "price_out_of_range" in issues
    assert all(set(w) == {"symbol", "issue", "severity"} for w in rep["prior_checks"]["warnings"])

    # Unknown symbol: present, silent, no raise.
    cache.save("TST-OK", _mk_frame(150.0))
    rep2 = cache.quality_report("TST-OK")
    assert rep2["prior_checks"] == {"enabled": True, "warnings": []}

    # Uncached symbol: block present, silent, no raise.
    rep4 = cache.quality_report("NEVER-CACHED")
    assert rep4["cached"] is False
    assert rep4["prior_checks"] == {"enabled": True, "warnings": []}

    # Flag off (default): block present, empty, report still fine.
    monkeypatch.delenv("AXIOM_PRIORS_ENABLED", raising=False)
    rep3 = cache.quality_report("TST-TST")
    assert rep3["prior_checks"] == {"enabled": False, "warnings": []}


# --- 6b: agent tools surface warnings ----------------------------------------------


def test_tools_available_symbols_backtest_sweep_echo_warnings(tmp_path, monkeypatch):
    import app.agent.tools as tools

    cache = _tmp_cache(tmp_path)
    cache.save("TST-TST", _mk_frame(1000.0))
    cache.save("TST-OK", _mk_frame(150.0))
    monkeypatch.setattr(tools, "_cached_cache", cache)
    table = {"TST-TST": dict(_PRIOR_USD), "TST-OK": dict(_PRIOR_USD)}
    monkeypatch.setattr(priors, "load_priors", lambda path=None: dict(table))
    monkeypatch.setenv("AXIOM_PRIORS_ENABLED", "1")

    got = tools.t_available_symbols({})
    assert "symbols" in got and "warnings" in got
    by_sym = {w["symbol"]: w for w in got["warnings"]}
    assert by_sym["TST-TST"]["issue"] == "price_out_of_range"
    assert by_sym["TST-TST"]["severity"] == "warning"
    assert "TST-OK" not in by_sym

    bt = tools.t_backtest({"symbol": "TST-TST", "strategy": "buy_and_hold"})
    assert bt["prior_warnings"] != []
    assert bt["prior_warnings"][0]["issue"] == "price_out_of_range"

    sw = tools.t_sweep(
        {"symbol": "TST-OK", "strategy": "sma_cross", "param_key": "fast", "values": [5, 10]}
    )
    assert sw["prior_warnings"] == []

    # Flag off: warnings echo empty, tools otherwise unchanged.
    monkeypatch.delenv("AXIOM_PRIORS_ENABLED", raising=False)
    got2 = tools.t_available_symbols({})
    assert got2["warnings"] == []
    bt2 = tools.t_backtest({"symbol": "TST-TST", "strategy": "buy_and_hold"})
    assert bt2["prior_warnings"] == []
