"""Focused tests for pattern recognition (feature #12).

Uses fully synthetic, deterministic OHLCV fixtures - no network, no real data.
"""

from datetime import date, timedelta

from app.patterns import (
    analyze_symbol,
    detect_flags,
    detect_head_and_shoulders,
    detect_swings,
    detect_trendlines,
    multitimeframe_alignment,
)


def _bars(highs, lows, closes, opens=None):
    """Build a bar list from parallel price arrays (dates advance daily)."""
    start = date(2024, 1, 1)
    out = []
    for i, (h, lo, c) in enumerate(zip(highs, lows, closes)):
        o = opens[i] if opens else c
        out.append(
            {
                "date": (start + timedelta(days=i)).isoformat(),
                "open": round(o, 2),
                "high": round(h, 2),
                "low": round(lo, 2),
                "close": round(c, 2),
                "volume": 1000,
            }
        )
    return out


def _uptrend():
    """Rising market whose lows hug rising support lines retested in between.
    Pivot lows at indices 20, 40, 60; the connecting lines are touched by the
    interior bars."""
    valleys = {20: 95, 40: 105, 60: 115}

    def env(i):
        return 90 + 0.5 * i

    lows = []
    for i in range(80):
        low = env(i)
        if i in valleys:
            low = valleys[i]
        else:
            prev = max((v for v in valleys if v < i), default=None)
            nxt = min((v for v in valleys if v > i), default=None)
            if prev is not None and nxt is not None:
                pv, nv = valleys[prev], valleys[nxt]
                line = pv + (nv - pv) * (i - prev) / (nxt - prev)
                frac = (i - prev) / (nxt - prev)
                low = line if frac < 0.7 else line + 3 * (frac - 0.7) / 0.3
        lows.append(low)
    highs = [lo + 10 for lo in lows]
    closes = [lo + 4 for lo in lows]
    return _bars(highs, lows, closes)


def _hs_bars(tail="confirmed"):
    """Head & shoulders shape. Pivot highs at 30 (L-shoulder), 50 (head),
    68 (R-shoulder), neckline at 95. `tail` controls what happens after the
    right shoulder: decline through the neckline (confirmed), a rally back
    above the head (failed), or a benign hold (forming)."""
    start = date(2024, 3, 1)
    bars = []

    def add(i, h, lo, c):
        bars.append(
            {
                "date": (start + timedelta(days=i)).isoformat(),
                "open": round(c, 2),
                "high": round(h, 2),
                "low": round(lo, 2),
                "close": round(c, 2),
                "volume": 1000,
            }
        )

    for i in range(0, 31):  # left shoulder ramp
        h = 100 + 0.7 * i
        add(i, h, h - 12, h - 2)
    for i in range(31, 41):  # pullback to first reaction low
        h = 121 - 1.3 * (i - 30)
        lo = h - 12 if i != 40 else 95
        add(i, h, lo, h - 2)
    for i in range(41, 51):  # head ramp
        h = 108 + 3.4 * (i - 40)
        add(i, h, h - 12, h - 2)
    for i in range(51, 61):  # pullback to second reaction low
        h = 142 - 2.6 * (i - 50)
        lo = h - 12 if i != 60 else 95
        add(i, h, lo, h - 2)
    for i in range(61, 69):  # right shoulder ramp (pivot at 68)
        h = 116 + 0.4 * (i - 60)
        add(i, h, h - 12, h - 2)

    if tail == "forming":  # hold between neckline and head, no break yet
        for i in range(69, 71):
            add(i, 117, 105, 114)
        return bars
    if tail == "failed":  # rally back above the head
        for i in range(69, 90):
            h = 116.5 + 1.6 * (i - 69)
            add(i, h, h - 12, h - 3)
        return bars
    # confirmed: decline through the neckline
    for i in range(69, 90):
        h = 119.2 - 1.5 * (i - 68)
        add(i, h, h - 4, h - 2)
    return bars


def _inverse_hs_bars(tail="confirmed"):
    """Inverse H&S. Low pivots at 30 (L-shoulder 95), 50 (head 90),
    68 (R-shoulder 97); neckline through reaction highs 120@40 -> 122@60.
    `tail` picks the path after the right shoulder: rally through the neckline
    (confirmed), hold between head and neckline (forming), or sink below the
    head (failed)."""
    n = 90
    lows, highs = [], []

    def lo_of(i):
        if i <= 30:
            return 112 - 17.0 * i / 30.0
        if i <= 40:
            return 95 + 1.0 * (i - 30)
        if i <= 50:
            return 105 - 1.5 * (i - 40)
        if i <= 60:
            return 90 + 1.0 * (i - 50)
        if i <= 68:
            return 100 - 0.375 * (i - 60)
        if tail == "confirmed":
            return 97 + 1.5 * (i - 68)
        if tail == "forming":
            return 105.0
        return 103 - 1.5 * (i - 68)  # failed: sinks below the head

    def hi_of(i):
        if i <= 40:
            return 100 + 0.5 * i
        if i <= 46:
            return 120 - 1.0 * (i - 40)  # dip below the reaction high -> makes 40 a pivot
        if i <= 60:
            return 114 + 8.0 * (i - 46) / 14.0  # 114 -> 122 at the second reaction high
        if i <= 68:
            return 122 - 0.5 * (i - 60)
        if tail == "confirmed":
            return 118 + 2.0 * (i - 68)
        if tail == "forming":
            return 112.0
        return 112 - 1.5 * (i - 68)  # failed

    for i in range(n):
        lows.append(lo_of(i))
        highs.append(hi_of(i))
    if tail == "confirmed":
        closes = [h - 2 for h in highs]
    elif tail == "forming":
        closes = [min(h - 2, 111) for h in highs]
    else:
        closes = [h - 3 for h in highs]
    return _bars(highs, lows, closes)


def _flag_bars():
    """Bull flag: flat base, sharp pole (low@50 -> high@60), then a tight
    counter-slope consolidation 61..84."""
    start = date(2024, 5, 1)
    bars = []

    def add(i, h, lo, c):
        bars.append(
            {
                "date": (start + timedelta(days=i)).isoformat(),
                "open": round(c, 2),
                "high": round(h, 2),
                "low": round(lo, 2),
                "close": round(c, 2),
                "volume": 1000,
            }
        )

    for i in range(50):
        add(i, 105, 99, 102)
    add(50, 100, 95, 98)  # pole start (dip)
    for i in range(51, 61):  # sharp pole
        h = 100 + 4.0 * (i - 50)
        add(i, h, h - 8, h - 5)
    for i in range(61, 85):  # tight counter-slope consolidation
        h = 115 - 0.2 * (i - 60)
        add(i, h, h - 7, 113 - 0.2 * (i - 60))
    return bars


# --------------------------------------------------------------------------- #
# Swings
# --------------------------------------------------------------------------- #
def test_detect_swings_uptrend_pivot_lows():
    swings = detect_swings(_uptrend())
    lows = [s for s in swings if s["type"] == "low"]
    assert len(lows) == 3
    assert [s["index"] for s in lows] == [20, 40, 60]
    assert all(isinstance(s["price"], float) for s in lows)
    assert all(s["date"] for s in lows)


def test_detect_swings_flat_series_no_pivots():
    bars = _bars([100] * 30, [90] * 30, [95] * 30)
    assert detect_swings(bars) == []


def test_detect_swings_alternating_highs_and_lows():
    # A sine-like wave must yield both pivot types.
    import math

    bars = _bars(
        [100 + 10 * math.sin(i / 5) for i in range(80)],
        [95 + 8 * math.sin(i / 5) for i in range(80)],
        [98 + 9 * math.sin(i / 5) for i in range(80)],
    )
    swings = detect_swings(bars)
    assert {"high", "low"} == {s["type"] for s in swings}


# --------------------------------------------------------------------------- #
# Trendlines
# --------------------------------------------------------------------------- #
def test_detect_trendlines_uptrend_support_lines():
    lines = detect_trendlines(_uptrend())
    assert lines, "expected at least one trendline"
    assert all(line["kind"] == "support" for line in lines)
    assert any(line["touches"] >= 2 for line in lines)
    assert all(line["slope"] > 0 for line in lines)
    assert all(line["start_idx"] < line["end_idx"] for line in lines)


def test_detect_trendlines_flat_no_lines():
    bars = _bars([100] * 30, [90] * 30, [95] * 30)
    assert detect_trendlines(bars) == []


def test_trendlines_skip_one_bad_swing_pair():
    import math

    bars = _uptrend()
    swings = detect_swings(bars)
    swings.insert(1, {"index": 30, "price": None, "type": "low", "date": "x"})
    lines = detect_trendlines(bars, swing_points=swings)
    assert lines  # valid pairs are still detected, the bad pair is skipped
    assert all(math.isfinite(line["start_price"]) for line in lines)
    assert all(math.isfinite(line["end_price"]) for line in lines)


# --------------------------------------------------------------------------- #
# Head & shoulders
# --------------------------------------------------------------------------- #
def test_hs_confirmed():
    dets = detect_head_and_shoulders(_hs_bars("confirmed"))
    assert dets
    regular = [d for d in dets if not d["inverse"]]
    assert regular
    d = regular[0]
    assert d["status"] == "confirmed"
    assert d["breakout_direction"] == "down"
    assert d["indices"] == [30, 50, 68]
    assert abs(d["neckline_price"] - 95) < 0.01
    assert d["head"]["index"] == 50


def test_hs_forming_when_no_bars_after_right_shoulder():
    dets = detect_head_and_shoulders(_hs_bars("forming"))
    regular = [d for d in dets if not d["inverse"]]
    assert regular
    assert regular[0]["status"] == "forming"


def test_hs_failed_when_price_rallies_through_head():
    dets = detect_head_and_shoulders(_hs_bars("failed"))
    regular = [d for d in dets if not d["inverse"]]
    assert regular
    assert regular[0]["status"] == "failed"


def test_hs_status_evolution_across_tails():
    statuses = [
        d["status"] for d in detect_head_and_shoulders(_hs_bars("forming")) if not d["inverse"]
    ]
    confirmed = [
        d["status"] for d in detect_head_and_shoulders(_hs_bars("confirmed")) if not d["inverse"]
    ]
    failed = [
        d["status"] for d in detect_head_and_shoulders(_hs_bars("failed")) if not d["inverse"]
    ]
    assert statuses == ["forming"]
    assert confirmed == ["confirmed"]
    assert failed == ["failed"]


def test_hs_garbage_input_no_raise():
    assert detect_head_and_shoulders([]) == []
    assert detect_head_and_shoulders(None) == []


def test_inverse_hs_confirmed():
    dets = detect_head_and_shoulders(_inverse_hs_bars("confirmed"))
    inv = [d for d in dets if d["inverse"]]
    assert len(inv) == 1
    d = inv[0]
    assert d["status"] == "confirmed"
    assert d["breakout_direction"] == "up"
    assert d["indices"] == [30, 50, 68]
    assert d["head"]["index"] == 50
    assert d["head"]["price"] == 90.0
    assert d["left_shoulder"]["price"] == 95.0
    assert d["right_shoulder"]["price"] == 97.0
    assert abs(d["neckline_price"] - 122.0) < 0.01


def test_inverse_hs_forming():
    dets = detect_head_and_shoulders(_inverse_hs_bars("forming"))
    inv = [d for d in dets if d["inverse"]]
    assert len(inv) == 1
    assert inv[0]["status"] == "forming"
    assert inv[0]["breakout_direction"] == "up"


def test_inverse_hs_failed():
    dets = detect_head_and_shoulders(_inverse_hs_bars("failed"))
    inv = [d for d in dets if d["inverse"]]
    assert len(inv) == 1
    assert inv[0]["status"] == "failed"
    assert inv[0]["breakout_direction"] == "up"


def test_inverse_hs_rejects_head_higher_than_shoulders():
    from app.patterns import _hs_from_peaks

    # Up-leg lows 109 -> 115 -> 112: head is the HIGHEST, so it is NOT an
    # inverse H&S. (Old code mislabeled these as "confirmed inverse H&S".)
    bars = _bars([120] * 30, [108] * 30, [110] * 30)
    peaks = [
        {"index": 5, "price": 109, "date": "a"},
        {"index": 12, "price": 115, "date": "b"},
        {"index": 20, "price": 112, "date": "c"},
    ]
    troughs = [
        {"index": 8, "price": 114, "date": "d"},
        {"index": 16, "price": 116, "date": "e"},
    ]
    assert _hs_from_peaks(bars, peaks, troughs, inverse=True) == []


def test_inverse_hs_detected_by_peaks_scanner():
    from app.patterns import _hs_from_peaks

    bars = _bars([120] * 30, [108] * 30, [115] * 30)
    peaks = [
        {"index": 5, "price": 108.0, "date": "a"},
        {"index": 12, "price": 100.0, "date": "b"},
        {"index": 20, "price": 106.0, "date": "c"},
    ]
    troughs = [
        {"index": 8, "price": 112.0, "date": "d"},
        {"index": 16, "price": 114.0, "date": "e"},
    ]
    out = _hs_from_peaks(bars, peaks, troughs, inverse=True)
    assert len(out) == 1
    assert out[0]["inverse"] is True
    assert out[0]["indices"] == [5, 12, 20]
    assert out[0]["head"]["price"] == 100.0
    assert out[0]["neckline_price"] == 114.0
    assert out[0]["breakout_direction"] == "up"


def test_hs_status_uses_interpolated_sloped_neckline():
    from app.patterns import _hs_status

    # Neckline rises 95@40 -> 100@60; a close of 102 at i=71 sits BELOW the
    # interpolated line (~102.75) but ABOVE the flat max (100). It must confirm.
    bars = _bars([110] * 80, [95] * 80, [102] * 80)
    n1 = {"index": 40, "price": 95.0, "date": "a"}
    n2 = {"index": 60, "price": 100.0, "date": "b"}
    right = {"index": 70, "price": 108.0, "date": "c"}
    status, breakout = _hs_status(bars, right, 112.0, n1, n2, inverse=False)
    assert status == "confirmed"
    assert breakout == "down"


def test_hs_confirmation_bounded_lookahead_window():
    from app.patterns import CONFIRM_WINDOW, _hs_status

    n = 80 + CONFIRM_WINDOW + 10
    bars = _bars([110] * n, [95] * n, [100] * n)
    n1 = {"index": 40, "price": 95.0, "date": "a"}
    n2 = {"index": 60, "price": 95.0, "date": "b"}
    right = {"index": 70, "price": 105.0, "date": "c"}
    break_idx = right["index"] + 1 + CONFIRM_WINDOW
    for i in range(break_idx, n):
        bars[i]["close"] = 80.0
        bars[i]["low"] = 78.0
        bars[i]["high"] = 82.0
    status, _ = _hs_status(bars, right, 110.0, n1, n2, inverse=False)
    assert status == "forming"


def test_hs_confirmed_when_break_within_window():
    from app.patterns import _hs_status

    bars = _bars([110] * 80, [95] * 80, [100] * 80)
    n1 = {"index": 40, "price": 95.0, "date": "a"}
    n2 = {"index": 60, "price": 95.0, "date": "b"}
    right = {"index": 70, "price": 105.0, "date": "c"}
    bars[73]["close"] = 90.0
    bars[73]["low"] = 88.0
    status, _ = _hs_status(bars, right, 110.0, n1, n2, inverse=False)
    assert status == "confirmed"


def test_clean_bars_rejects_non_finite_prices():
    from app.patterns import _clean_bars

    inf = float("inf")
    bars = [
        {"date": "2024-01-01", "open": 100, "high": inf, "low": 90, "close": 95, "volume": 1},
        {"date": "2024-01-02", "open": 100, "high": 110, "low": float("-inf"), "close": 95, "volume": 1},
        {"date": "2024-01-03", "open": 100, "high": 110, "low": 90, "close": float("nan"), "volume": 1},
        {"date": "2024-01-04", "open": 100, "high": 110, "low": 90, "close": 95, "volume": float("inf")},
        {"date": "2024-01-05", "open": 100, "high": 110, "low": 90, "close": 95, "volume": 1000},
    ]
    out = _clean_bars(bars)
    assert [b["date"] for b in out] == ["2024-01-04", "2024-01-05"]
    assert out[0]["volume"] is None


def test_f_sanitizes_non_finite():
    from app.patterns import _f

    assert _f(float("inf")) is None
    assert _f(float("-inf")) is None
    assert _f(float("nan")) is None
    assert _f("junk") is None
    assert _f(None) is None
    assert _f(12.34567) == 12.3457


def test_inf_bars_sanitized_no_crash_no_leak():
    import json

    inf = float("inf")
    bars = _bars(
        [100 + i * 0.5 for i in range(80)],
        [90 + i * 0.5 for i in range(80)],
        [95 + i * 0.5 for i in range(80)],
    )
    bars[40]["high"] = inf
    bars[40]["low"] = float("-inf")
    bars[41]["close"] = float("nan")
    for fn in (detect_swings, detect_trendlines, detect_head_and_shoulders, detect_flags):
        json.dumps(fn(bars), allow_nan=False)  # raises if NaN/Inf leaks


def test_analyze_symbol_inf_bars_sanitized():
    import json

    inf = float("inf")
    bars = _bars(
        [100 + i * 0.5 for i in range(80)],
        [90 + i * 0.5 for i in range(80)],
        [95 + i * 0.5 for i in range(80)],
    )
    bars[40]["high"] = inf
    bars[40]["low"] = float("-inf")
    json.dumps(analyze_symbol({"1d": bars}, symbol="INF"), allow_nan=False)


# --------------------------------------------------------------------------- #
# Flags
# --------------------------------------------------------------------------- #
def test_flag_bull_detected():
    flags = detect_flags(_flag_bars())
    assert flags, "expected a flag detection"
    f = flags[0]
    assert f["direction"] == "bull"
    assert f["breakout_side"] == "up"
    assert f["pole_pct"] > 30
    assert f["flag_start"] > f["start_idx"]
    assert f["flag_end"] >= f["flag_start"]


def test_flag_flat_no_detection():
    bars = _bars([100] * 80, [90] * 80, [95] * 80)
    assert detect_flags(bars) == []


def test_flag_range_excludes_pole_bar():
    bars = _flag_bars()
    swings = detect_swings(bars)
    flags = detect_flags(bars, swing_points=swings)
    assert flags
    f = flags[0]
    pole_end = max(s["index"] for s in swings)
    # The flag consolidation starts the bar AFTER the pole's last bar and ends
    # on the last consolidation bar (best-1).
    assert f["flag_start"] == pole_end + 1
    assert f["flag_end"] >= f["flag_start"]
    assert f["end_date"] == bars[f["flag_end"]]["date"]


# --------------------------------------------------------------------------- #
# Multi-timeframe alignment
# --------------------------------------------------------------------------- #
def _signal(by_tf):
    return {"by_tf": by_tf}


def _tf(trendlines=None, flags=None, hs=None):
    return {
        "swings": [],
        "trendlines": trendlines or [],
        "patterns": {
            "head_shoulders": hs or [],
            "flags": flags or [],
        },
    }


def test_alignment_weekly_support_plus_daily_bull_flag():
    sig = _signal(
        {
            "1w": _tf(trendlines=[{"kind": "support", "touches": 3}]),
            "1d": _tf(flags=[{"direction": "bull"}]),
        }
    )
    alignments = multitimeframe_alignment(sig)
    assert any(a["direction"] == "bull" and "1w" in a["tfs"] for a in alignments)


def test_alignment_weekly_confirmed_hs_bearish():
    sig = _signal(
        {
            "1w": _tf(hs=[{"status": "confirmed", "inverse": False}]),
            "1d": _tf(flags=[{"direction": "bear"}]),
        }
    )
    alignments = multitimeframe_alignment(sig)
    assert any(a["direction"] == "bear" for a in alignments)


def test_alignment_empty_when_nothing_found():
    assert multitimeframe_alignment({}) == []
    assert multitimeframe_alignment(_signal({})) == []


def test_alignment_non_dict_input_no_raise():
    for bad in ([], ["x"], "nope", 42, None, True, {"by_tf": "junk"}, {"by_tf": [1, 2]}):
        assert multitimeframe_alignment(bad) == []


# --------------------------------------------------------------------------- #
# Orchestrator
# --------------------------------------------------------------------------- #
def test_analyze_symbol_aggregate_keys():
    res = analyze_symbol({"1d": _uptrend()}, symbol="TEST")
    assert res["symbol"] == "TEST"
    assert "1d" in res["by_tf"]
    det = res["by_tf"]["1d"]
    assert {"swings", "trendlines", "patterns"} <= set(det)
    assert {"head_shoulders", "flags"} <= set(det["patterns"])
    assert isinstance(res["alignments"], list)
    assert isinstance(res["generated_at"], str)
    assert res["note"] is None


def test_analyze_symbol_weekly_alignment_bullish():
    res = analyze_symbol(
        {
            "1d": _flag_bars(),
            "1w": _uptrend(),
        }
    )
    assert "1d" in res["by_tf"] and "1w" in res["by_tf"]
    assert isinstance(res["alignments"], list)


def test_analyze_symbol_min_bars_note_and_empty():
    tiny = _bars([100] * 10, [90] * 10, [95] * 10)
    res = analyze_symbol({"1d": tiny}, symbol="TINY")
    assert res["by_tf"] == {}
    assert res["note"] and "only 10 bars" in res["note"]


def test_analyze_symbol_never_raises_on_garbage():
    assert analyze_symbol({"1d": []})["by_tf"] == {}
    assert analyze_symbol({"1d": [{"date": 1, "close": "x"}]})["by_tf"] == {}
    assert analyze_symbol({"1d": "not a list"})["by_tf"] == {}
    assert analyze_symbol(None)["by_tf"] == {}
    assert analyze_symbol({"1d": _uptrend(), "2d": []}, symbol="X")["by_tf"]  # 2d skipped, 1d kept


def test_detections_deterministic():
    bars = _uptrend()
    assert detect_swings(bars) == detect_swings(bars)
    assert detect_trendlines(bars) == detect_trendlines(bars)
    assert detect_head_and_shoulders(_hs_bars("confirmed")) == detect_head_and_shoulders(
        _hs_bars("confirmed")
    )
    assert detect_flags(_flag_bars()) == detect_flags(_flag_bars())