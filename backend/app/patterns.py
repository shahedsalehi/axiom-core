"""Pattern recognition over OHLCV bars (feature #12).

Pure functions over a list of bars ``[{date, open, high, low, close, volume}]``.
Deterministic, defensive and JSON-safe: no network, no randomness, every public
function returns plain native types and never raises.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

# Below this many bars we do not trust structural analysis.
MIN_BARS = 60

# Swing pivot lookback used by default in detect_swings().
DEFAULT_ORDER = 2

# H&S confirmation is only trusted within this many bars after the right
# shoulder; anything later is treated as a new pattern, not a confirmation.
CONFIRM_WINDOW = 24


def _f(x: Any, nd: int = 4) -> float | None:
    """Safe float coercion rounded to `nd` decimals.

    Returns ``None`` for non-numeric or non-finite (NaN/Inf) input so no
    NaN/Inf ever reaches an output value (JSON-safe contract).
    """
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return round(v, nd)


def _clean_bars(bars) -> list[dict]:
    """Normalize bars to ``{date, open, high, low, close, volume}`` dicts.

    Accepts compact records too (``t``/``o``/``h``/``l``/``c``/``v`` from
    ``to_records``). Drops rows missing any OHLC value or with non-finite
    (NaN/±Inf) prices.
    """
    out: list[dict] = []
    for b in bars or []:
        if not isinstance(b, dict):
            continue

        def _val(*keys):
            for k in keys:
                if k in b and b[k] is not None:
                    try:
                        return float(b[k])
                    except (TypeError, ValueError):
                        return None
            return None

        o, h, low, c = _val("open", "o"), _val("high", "h"), _val("low", "l"), _val("close", "c")
        if None in (o, h, low, c) or not all(math.isfinite(v) for v in (o, h, low, c)):
            continue
        v = _val("volume", "v")
        date = b.get("date", b.get("t", ""))
        out.append(
            {
                "date": str(date),
                "open": o,
                "high": h,
                "low": low,
                "close": c,
                "volume": v if v is None or math.isfinite(v) else None,
            }
        )
    return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# Swings
# --------------------------------------------------------------------------- #
def detect_swings(bars, order: int = DEFAULT_ORDER) -> list[dict]:
    """Pivot highs/lows (zigzag). A pivot at index ``i`` needs `order` strict
    bars higher/lower on each side. Returns ``{index, date, price, type}``."""
    try:
        bars = _clean_bars(bars)
        order = max(1, int(order or DEFAULT_ORDER))
        if len(bars) < 2 * order + 1:
            return []
        out: list[dict] = []
        for i in range(order, len(bars) - order):
            hi, lo = bars[i]["high"], bars[i]["low"]
            if all(hi > bars[j]["high"] for j in range(i - order, i)) and all(
                hi > bars[j]["high"] for j in range(i + 1, i + order + 1)
            ):
                out.append({"index": i, "date": bars[i]["date"], "price": _f(hi), "type": "high"})
            if all(lo < bars[j]["low"] for j in range(i - order, i)) and all(
                lo < bars[j]["low"] for j in range(i + 1, i + order + 1)
            ):
                out.append({"index": i, "date": bars[i]["date"], "price": _f(lo), "type": "low"})
        return out
    except Exception:  # noqa: BLE001  (defensive: never raise)
        return []


# --------------------------------------------------------------------------- #
# Trendlines
# --------------------------------------------------------------------------- #
def _line_touch(bars, a_idx, a_price, b_idx, b_price, kind, tol) -> int:
    """Count bars strictly between the anchor pivots that touch the segment."""
    n = 0
    for i in range(a_idx + 1, b_idx):
        frac = (i - a_idx) / (b_idx - a_idx)
        line = a_price + (b_price - a_price) * frac
        if kind == "support":
            if abs(bars[i]["low"] - line) <= tol:
                n += 1
        else:
            if abs(bars[i]["high"] - line) <= tol:
                n += 1
    return n


def detect_trendlines(bars, swing_points=None) -> list[dict]:
    """Connect consecutive swing highs (resistance) and lows (support).

    Returns ``{start_idx, end_idx, start_price, end_price, kind, touches,
    slope, start_date, end_date}``. A line is only reported when at least one
    interior bar retests it (touches >= 1).
    """
    try:
        bars = _clean_bars(bars)
        swings = list(swing_points) if swing_points else detect_swings(bars)
        highs = [s for s in swings if s.get("type") == "high"]
        lows = [s for s in swings if s.get("type") == "low"]
        lines: list[dict] = []
        for group, kind in ((highs, "resistance"), (lows, "support")):
            for a, b in zip(group, group[1:]):
                try:
                    ai, bi = int(a.get("index", -1)), int(b.get("index", -1))
                    if ai < 0 or bi <= ai or bi >= len(bars):
                        continue
                    pa, pb = float(a["price"]), float(b["price"])
                    if not math.isfinite(pa) or not math.isfinite(pb):
                        continue
                    slope = (pb - pa) / (bi - ai)
                    avg = (pa + pb) / 2.0
                    tol = max(abs(avg) * 0.0025, 1e-9)
                    touches = _line_touch(bars, ai, pa, bi, pb, kind, tol)
                except (TypeError, ValueError, KeyError):
                    continue
                if touches >= 1:
                    lines.append(
                        {
                            "start_idx": ai,
                            "end_idx": bi,
                            "start_price": _f(a["price"]),
                            "end_price": _f(b["price"]),
                            "kind": kind,
                            "touches": touches,
                            "slope": _f(slope, 6),
                            "start_date": a.get("date", ""),
                            "end_date": b.get("date", ""),
                        }
                    )
        return lines
    except Exception:  # noqa: BLE001
        return []


# --------------------------------------------------------------------------- #
# Head & shoulders
# --------------------------------------------------------------------------- #
def _neckline_at(n1: dict, n2: dict, i: int) -> float:
    """Neckline price at bar index ``i`` interpolated between the two reaction
    points ``n1`` (earlier) and ``n2`` (later); extrapolated beyond ``n2``."""
    p1, p2 = float(n1["price"]), float(n2["price"])
    span = int(n2["index"]) - int(n1["index"])
    if span <= 0:
        return p2
    frac = (i - int(n1["index"])) / span
    return p1 + (p2 - p1) * frac


def _hs_status(bars, right, head_price, n1, n2, inverse: bool):
    """Status after the right shoulder: forming / confirmed / failed.

    The neckline is interpolated at each bar's index (slope-aware). Confirmation
    is only considered within ``CONFIRM_WINDOW`` bars after the right shoulder;
    anything later reads as ``forming`` (not a late confirmation).
    """
    breakout = "up" if inverse else "down"
    if right["index"] >= len(bars) - 1:
        return "forming", breakout
    fail_margin = 1.01 if breakout == "down" else 0.99
    window_end = min(len(bars), right["index"] + 1 + CONFIRM_WINDOW)
    for i in range(right["index"] + 1, window_end):
        bar = bars[i]
        neckline = _neckline_at(n1, n2, i)
        if breakout == "down" and bar["close"] < neckline:
            return "confirmed", breakout
        if breakout == "up" and bar["close"] > neckline:
            return "confirmed", breakout
        if breakout == "down" and bar["close"] > head_price * fail_margin:
            return "failed", breakout
        if breakout == "up" and bar["close"] < head_price * fail_margin:
            return "failed", breakout
    return "forming", breakout


def _hs_from_peaks(bars, peaks, troughs, inverse: bool) -> list[dict]:
    """Shared H&S scanner over a sorted list of same-type pivots.

    For a regular (bearish) H&S the head is a HIGH flanked by two lower
    shoulder highs; for an inverse (bullish) H&S the head is a LOW flanked by
    two higher shoulder lows. Shoulder symmetry is normalized by shoulder
    magnitude.
    """
    out: list[dict] = []
    for left, head, right in zip(peaks, peaks[1:], peaks[2:]):
        try:
            if not (left["index"] < head["index"] < right["index"]):
                continue
            lp, hp, rp = float(left["price"]), float(head["price"]), float(right["price"])
            if not (math.isfinite(lp) and math.isfinite(hp) and math.isfinite(rp)):
                continue
            if inverse:
                # Inverse H&S: the head must be LOWER than both shoulders.
                if hp >= lp or hp >= rp:
                    continue
            else:
                # Regular H&S: the head must clearly exceed both shoulders.
                if hp <= lp or hp <= rp or hp <= 0:
                    continue
            # Shoulders roughly symmetric in height, normalized by shoulder size.
            shoulder_avg = (abs(lp) + abs(rp)) / 2.0
            if shoulder_avg <= 0:
                continue
            if abs(lp - rp) / shoulder_avg > 0.2:
                continue
            # At least two reaction troughs between the shoulders feed the neckline.
            troughs_between = [t for t in troughs if left["index"] < t["index"] < right["index"]]
            if len(troughs_between) < 2:
                continue
            n1, n2 = troughs_between[0], troughs_between[-1]
            status, breakout = _hs_status(bars, right, hp, n1, n2, inverse)
            out.append(
                {
                    "kind": "head_and_shoulders",
                    "inverse": bool(inverse),
                    "left_shoulder": {
                        "index": left["index"],
                        "date": left["date"],
                        "price": _f(lp),
                    },
                    "head": {
                        "index": head["index"],
                        "date": head["date"],
                        "price": _f(hp),
                    },
                    "right_shoulder": {
                        "index": right["index"],
                        "date": right["date"],
                        "price": _f(rp),
                    },
                    "neckline_price": _f(_neckline_at(n1, n2, n2["index"])),
                    "neckline_idx": n2["index"],
                    "breakout_direction": breakout,
                    "status": status,
                    "indices": [left["index"], head["index"], right["index"]],
                }
            )
        except (TypeError, ValueError, KeyError):
            continue
    return out


def detect_head_and_shoulders(bars, swing_points=None) -> list[dict]:
    """Head & shoulders (regular, bearish) and inverse H&S (bullish).

    Returns one dict per detection with the shoulder/head coordinates, the
    neckline price, a breakout direction and a status.
    """
    try:
        bars = _clean_bars(bars)
        swings = list(swing_points) if swing_points else detect_swings(bars)
        highs = [s for s in swings if s.get("type") == "high"]
        lows = [s for s in swings if s.get("type") == "low"]
        return _hs_from_peaks(bars, highs, lows, inverse=False) + _hs_from_peaks(bars, lows, highs, inverse=True)
    except Exception:  # noqa: BLE001
        return []


# --------------------------------------------------------------------------- #
# Flags / pennants
# --------------------------------------------------------------------------- #
MIN_FLAG_BARS = 4
MAX_FLAG_BARS = 60
MIN_POLE_PCT = 8.0


def _flag_after(bars, start_idx, direction, pole_move) -> dict | None:
    """Find a counter-slope consolidation channel after ``start_idx``."""
    lo = start_idx + 1 + MIN_FLAG_BARS
    hi = min(start_idx + 1 + MAX_FLAG_BARS, len(bars))
    best = None
    for e in range(lo, hi + 1):
        window = bars[start_idx + 1 : e]
        if not window:
            continue
        w_high = max(b["high"] for b in window)
        w_low = min(b["low"] for b in window)
        span = w_high - w_low
        if span <= 0 or span > max(abs(pole_move) * 0.6, 1e-9):
            continue
        # Counter-slope: for a bull flag closes drift down, for bear they drift up.
        first_c, last_c = window[0]["close"], window[-1]["close"]
        if direction == "bull" and last_c >= first_c:
            continue
        if direction == "bear" and last_c <= first_c:
            continue
        best = e
    if best is None:
        return None
    # Flag window is bars start_idx+1 .. best-1 (the pole's own bar is excluded).
    return {"start": start_idx + 1, "end": best - 1}


def detect_flags(bars, swing_points=None) -> list[dict]:
    """Sharp pole then tight counter-slope consolidation (flag/pennant).

    Returns ``{start_idx, flag_start, flag_end, direction, pole_pct,
    breakout_side, start_date, end_date}``.
    """
    try:
        bars = _clean_bars(bars)
        swings = list(swing_points) if swing_points else detect_swings(bars)
        if len(swings) < 2:
            return []
        out: list[dict] = []
        for a, b in zip(swings, swings[1:]):
            ai, bi = int(a.get("index", -1)), int(b.get("index", -1))
            if ai < 0 or bi <= ai or bi >= len(bars):
                continue
            if a["price"] <= 0:
                continue
            pole_pct = abs(float(b["price"]) - float(a["price"])) / float(a["price"]) * 100.0
            if pole_pct < MIN_POLE_PCT or (bi - ai) < 3 or (bi - ai) > 60:
                continue
            direction = "bull" if b["price"] > a["price"] else "bear"
            flag = _flag_after(bars, bi, direction, float(b["price"]) - float(a["price"]))
            if flag:
                out.append(
                    {
                        "start_idx": ai,
                        "flag_start": flag["start"],
                        "flag_end": flag["end"],
                        "direction": direction,
                        "pole_pct": _f(pole_pct, 2),
                        "breakout_side": "up" if direction == "bull" else "down",
                        "start_date": a.get("date", ""),
                        "end_date": bars[flag["end"]]["date"],
                    }
                )
        return out
    except Exception:  # noqa: BLE001
        return []


# --------------------------------------------------------------------------- #
# Multi-timeframe alignment
# --------------------------------------------------------------------------- #
def _tf_detections(by_tf, tf):
    if not isinstance(by_tf, dict):
        return {}
    return by_tf.get(tf, {}) or {}


def _has_trendline(tf, kind, min_touches=2):
    return any(
        t.get("kind") == kind and t.get("touches", 0) >= min_touches
        for t in (tf.get("trendlines") or [])
    )


def _flags_in(tf, direction):
    return [f for f in (tf.get("patterns", {}).get("flags") or []) if f.get("direction") == direction]


def _confirmed_hs(tf, inverse=None):
    out = []
    for h in tf.get("patterns", {}).get("head_shoulders") or []:
        if h.get("status") != "confirmed":
            continue
        if inverse is None or h.get("inverse") == inverse:
            out.append(h)
    return out


def multitimeframe_alignment(symbol_signal) -> list[dict]:
    """Flag bullish/bearish alignments across timeframes.

    ``symbol_signal`` is the ``analyze_symbol`` output (or a bare
    ``{by_tf: {...}}``). Deterministic rule list; returns ``{direction, label,
    tfs, strength}`` dicts.
    """
    by_tf = getattr(symbol_signal or {}, "get", lambda k, d=None: d)("by_tf") or {}
    daily = _tf_detections(by_tf, "1d")
    weekly = _tf_detections(by_tf, "1w")
    alignments: list[dict] = []

    rules: list[tuple] = [
        (
            "bull",
            "Weekly support + daily bull flag",
            ["1w", "1d"],
            "medium",
            lambda: _has_trendline(weekly, "support") and bool(_flags_in(daily, "bull")),
        ),
        (
            "bear",
            "Weekly resistance + daily bear flag",
            ["1w", "1d"],
            "medium",
            lambda: _has_trendline(weekly, "resistance") and bool(_flags_in(daily, "bear")),
        ),
        (
            "bull",
            "Weekly inverse H&S confirmed + daily bull flag",
            ["1w", "1d"],
            "high",
            lambda: bool(_confirmed_hs(weekly, inverse=True)) and bool(_flags_in(daily, "bull")),
        ),
        (
            "bear",
            "Weekly H&S confirmed + daily bear flag",
            ["1w", "1d"],
            "high",
            lambda: bool(_confirmed_hs(weekly, inverse=False)) and bool(_flags_in(daily, "bear")),
        ),
        (
            "bull",
            "Weekly inverse H&S confirmed",
            ["1w"],
            "medium",
            lambda: bool(_confirmed_hs(weekly, inverse=True)),
        ),
        (
            "bear",
            "Weekly H&S confirmed",
            ["1w"],
            "medium",
            lambda: bool(_confirmed_hs(weekly, inverse=False)),
        ),
        (
            "bull",
            "Daily inverse H&S confirmed",
            ["1d"],
            "low",
            lambda: bool(_confirmed_hs(daily, inverse=True)),
        ),
        (
            "bear",
            "Daily H&S confirmed",
            ["1d"],
            "low",
            lambda: bool(_confirmed_hs(daily, inverse=False)),
        ),
        (
            "bull",
            "Weekly support + daily support",
            ["1w", "1d"],
            "low",
            lambda: _has_trendline(weekly, "support") and _has_trendline(daily, "support"),
        ),
        (
            "bear",
            "Weekly resistance + daily resistance",
            ["1w", "1d"],
            "low",
            lambda: _has_trendline(weekly, "resistance") and _has_trendline(daily, "resistance"),
        ),
    ]
    for direction, label, tfs, strength, check in rules:
        try:
            if check():
                alignments.append(
                    {"direction": direction, "label": label, "tfs": tfs, "strength": strength}
                )
        except Exception:  # noqa: BLE001
            continue
    return alignments


# --------------------------------------------------------------------------- #
# Orchestrator
# --------------------------------------------------------------------------- #
def analyze_symbol(bars_by_tf: dict, symbol: str | None = None) -> dict:
    """Run detection per timeframe and compute cross-timeframe alignments.

    Never raises. Input is ``{tf: [bars...]}``; bars under MIN_BARS are skipped
    with a note. Returns ``{symbol?, by_tf, alignments, generated_at, note}``.
    """
    try:
        out: dict = {}
        notes: list[str] = []
        for tf, bars in (bars_by_tf or {}).items():
            cleaned = _clean_bars(bars)
            if len(cleaned) < MIN_BARS:
                notes.append(f"{tf}: only {len(cleaned)} bars (need {MIN_BARS})")
                continue
            swings = detect_swings(cleaned)
            out[tf] = {
                "swings": swings,
                "trendlines": detect_trendlines(cleaned, swings),
                "patterns": {
                    "head_shoulders": detect_head_and_shoulders(cleaned, swings),
                    "flags": detect_flags(cleaned, swings),
                },
            }
        signal = {"by_tf": out}
        return {
            "symbol": symbol,
            "by_tf": out,
            "alignments": multitimeframe_alignment(signal),
            "generated_at": _now(),
            "note": "; ".join(notes) or None,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "symbol": symbol,
            "by_tf": {},
            "alignments": [],
            "generated_at": _now(),
            "note": f"analysis error: {exc}",
        }