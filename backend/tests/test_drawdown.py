"""Drawdown & daily-loss dashboard tests (Feature #8).

Covers compute_drawdown (rising, peak-then-drop, max drawdown, rediscovery,
empty -> nulls) and alerts (severity levels, thresholds respected, defaults).
"""

from __future__ import annotations

from app.drawdown import DEFAULT_THRESHOLDS, alerts, compute_drawdown


def _series(values):
    """Build [{equity, timestamp}] from a list of equity values (daily)."""
    return [{"equity": v, "timestamp": 1700000000 + i * 86400} for i, v in enumerate(values)]


def test_rising_series_zero_drawdown():
    m = compute_drawdown(_series([100, 101, 102, 103]))
    assert m["peak_equity"] == 103
    assert m["current_equity"] == 103
    assert m["drawdown_abs"] == 0
    assert m["drawdown_pct"] == 0
    assert m["max_drawdown_abs"] == 0
    assert m["max_drawdown_pct"] == 0
    assert m["time_to_recover_days"] == 0


def test_peak_then_drop_correct_drawdown():
    m = compute_drawdown(_series([100, 120, 110, 108, 114]))
    # peak 120, current 114 -> $6 / 120 = 5%
    assert m["peak_equity"] == 120
    assert m["current_equity"] == 114
    assert m["drawdown_abs"] == 6
    assert round(m["drawdown_pct"] * 100, 4) == 5.0
    # currently underwater (114 < 120) -> no recovery yet
    assert m["time_to_recover_days"] is None


def test_max_drawdown_across_series():
    # peak 120 at idx 1, trough 96 at idx 3 -> max dd $24 / 120 = 20%
    m = compute_drawdown(_series([100, 120, 110, 96, 100, 125]))
    assert m["max_drawdown_abs"] == 24
    assert round(m["max_drawdown_pct"] * 100, 4) == 20.0
    # recovered past peak (125 > 120) -> time-to-recover computed
    assert m["time_to_recover_days"] is not None
    assert m["time_to_recover_days"] >= 0


def test_time_to_recover_after_peak():
    # peak 110 at idx 1, dips, reclaims 110 at idx 5 -> 4 days
    m = compute_drawdown(_series([100, 110, 105, 100, 102, 110]))
    assert m["time_to_recover_days"] == 4
    assert m["drawdown_abs"] == 0


def test_daily_change_today():
    m = compute_drawdown(_series([100, 100, 105, 102]))
    assert m["daily_change_today"] == -3  # 102 - 105
    assert round(m["daily_change_pct"] * 100, 4) == -2.8571


def test_empty_series_returns_nulls():
    m = compute_drawdown([])
    assert m["peak_equity"] is None
    assert m["current_equity"] is None
    assert m["drawdown_abs"] is None
    assert m["drawdown_pct"] is None
    assert m["max_drawdown_abs"] is None
    assert m["max_drawdown_pct"] is None
    assert m["time_to_recover_days"] is None
    assert m["daily_change_today"] is None
    assert m["curve"] == []


def test_missing_and_malformed_records_skipped():
    m = compute_drawdown([{"equity": "bad"}, {"equity": None}, {"equity": 50, "timestamp": 1}])
    assert m["current_equity"] == 50
    assert m["peak_equity"] == 50


def test_curve_tail_shape():
    m = compute_drawdown(_series([100] * 150))
    assert len(m["curve"]) == 120
    row = m["curve"][0]
    assert "timestamp" in row and "equity" in row and "peak" in row and "drawdown_pct" in row


def test_accepts_alpaca_t_key():
    m = compute_drawdown([{"equity": 100, "t": 1700000000}, {"equity": 90, "t": 17000086400}])
    assert m["current_equity"] == 90


# ---------- alerts ----------


def test_no_alerts_when_within_thresholds():
    m = compute_drawdown(_series([100, 101, 102]))
    assert alerts(m) == []


def test_daily_loss_warn_and_block_severity():
    # -6% day -> warn (5); -9% day -> block (8)
    warn_m = compute_drawdown(_series([100, 100, 94]))
    a = alerts(warn_m)
    daily = [x for x in a if x["metric"] == "daily_loss_pct"]
    assert daily and daily[0]["severity"] == "warn"
    assert daily[0]["value"] >= 5 and daily[0]["value"] < 8

    block_m = compute_drawdown(_series([100, 100, 91]))
    a = alerts(block_m)
    daily = [x for x in a if x["metric"] == "daily_loss_pct"]
    assert daily and daily[0]["severity"] == "block"
    assert daily[0]["value"] >= 8


def test_drawdown_warn_and_block_severity():
    # -12% drawdown -> warn (10); -16% -> block (15)
    warn_m = compute_drawdown(_series([100, 112, 99]))
    a = alerts(warn_m)
    dd = [x for x in a if x["metric"] == "max_drawdown_pct"]
    assert dd and dd[0]["severity"] == "warn"
    assert dd[0]["value"] >= 10 and dd[0]["value"] < 15

    block_m = compute_drawdown(_series([100, 118, 99]))
    a = alerts(block_m)
    dd = [x for x in a if x["metric"] == "max_drawdown_pct"]
    assert dd and dd[0]["severity"] == "block"


def test_custom_thresholds_respected():
    m = compute_drawdown(_series([100, 100, 96]))  # -4% daily, 4% dd
    # custom tighter thresholds: warn at 3
    a = alerts(m, {"daily_loss_pct": {"warn": 3.0, "block": 5.0}})
    daily = [x for x in a if x["metric"] == "daily_loss_pct"]
    assert daily and daily[0]["severity"] == "warn"


def test_defaults_when_thresholds_partial():
    m = compute_drawdown(_series([100, 100, 90]))  # -10% daily
    a = alerts(m, {"daily_loss_pct": {"warn": 9.0}})  # only warn set -> block defaults to 8
    daily = [x for x in a if x["metric"] == "daily_loss_pct"]
    assert daily and daily[0]["severity"] == "block"
    assert daily[0]["threshold"] == DEFAULT_THRESHOLDS["daily_loss_pct"]["block"]


def test_alert_shape():
    m = compute_drawdown(_series([100, 100, 90]))
    a = alerts(m)
    for r in a:
        assert set(r) == {"metric", "value", "threshold", "severity", "message"}
        assert r["severity"] in ("warn", "block")
