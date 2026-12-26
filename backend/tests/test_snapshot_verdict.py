"""W6-B: verified snapshot + 5-tier rating tests."""

from __future__ import annotations

import pandas as pd


def _make_df(closes: list[float], start: str = "2026-01-01") -> pd.DataFrame:
    idx = pd.date_range(start, periods=len(closes), freq="B")
    df = pd.DataFrame(
        {
            "Open": closes,
            "High": [c + 1 for c in closes],
            "Low": [c - 1 for c in closes],
            "Close": closes,
            "Volume": [1000000] * len(closes),
        },
        index=idx,
    )
    df.index.name = "date"
    return df


def test_verified_snapshot_deterministic(monkeypatch):
    # monkeypatch LocalCache used inside snapshot.py
    closes = [100 + i for i in range(30)]  # 100..129
    df = _make_df(closes)

    class FakeCache:
        def load(self, symbol, *a, **kw):
            if symbol == "FAKE":
                return df
            return None

    monkeypatch.setattr("app.data.local_cache.LocalCache", FakeCache)
    # also patch snapshot module alias for robustness
    try:
        monkeypatch.setattr("app.agent.snapshot.LocalCache", FakeCache)
    except Exception:
        pass

    from app.agent.snapshot import verified_snapshot

    snap = verified_snapshot("FAKE")
    assert snap["symbol"] == "FAKE"
    assert snap["price"] == round(129.0, 4)
    # change 1d = 129/128 -1
    exp_chg = round(129.0 / 128.0 - 1.0, 4)
    assert snap["change_1d_pct"] == exp_chg
    # sma20: avg last 20 = 110..129
    exp_sma20 = round(sum(closes[-20:]) / 20, 4)
    assert snap["sma_20"] == exp_sma20
    # sma50 insufficient -> None
    assert snap["sma_50"] is None
    assert snap["sma_200"] is None
    # rsi14 via indicators or fallback; compute similarly to snapshot
    # For rising series RSI should be high ( near 100 )
    # Ensure not None and >70
    assert snap["rsi_14"] is not None
    assert snap["rsi_14"] > 70
    # compare RSI vs direct call using same logic snapshot uses (snapshot's _rsi handles zero-loss -> 100)
    from app.agent.snapshot import _rsi as snap_rsi

    expected_rsi = round(float(snap_rsi(pd.Series(closes, index=df.index), 14).iloc[-1]), 4)
    assert snap["rsi_14"] == expected_rsi
    # high/low
    assert snap["high_52w"] == round(float(df["High"].max()), 4)
    assert snap["low_52w"] == round(float(df["Low"].min()), 4)
    # vol exists
    assert snap["vol_20d_pct"] is not None

    # missing data -> {}
    assert verified_snapshot("UNKNOWN") == {}
    assert verified_snapshot("") == {}
    # None symbol
    assert verified_snapshot(None) == {}  # type: ignore[arg-type]


def test_verified_snapshot_missing_data(monkeypatch):
    class FakeCacheEmpty:
        def load(self, *a, **kw):
            return None

    monkeypatch.setattr("app.data.local_cache.LocalCache", FakeCacheEmpty)
    try:
        monkeypatch.setattr("app.agent.snapshot.LocalCache", FakeCacheEmpty)
    except Exception:
        pass
    from app.agent.snapshot import verified_snapshot

    assert verified_snapshot("MISSING") == {}

    class FakeCacheRaises:
        def load(self, *a, **kw):
            raise RuntimeError("boom")

    monkeypatch.setattr("app.data.local_cache.LocalCache", FakeCacheRaises)
    try:
        monkeypatch.setattr("app.agent.snapshot.LocalCache", FakeCacheRaises)
    except Exception:
        pass
    assert verified_snapshot("ANY") == {}


def test_verified_snapshot_block_one_good_one_failing(monkeypatch):
    from app.agent.snapshot import verified_snapshot_block

    def fake_snap(sym, lookback_bars=250):
        if sym == "GOOD":
            return {
                "symbol": "GOOD",
                "as_of": "2026-08-20",
                "price": 100.0,
                "change_1d_pct": 0.01,
                "sma_20": 99.0,
                "sma_50": None,
                "sma_200": None,
                "rsi_14": 60.0,
                "vol_20d_pct": 15.0,
                "high_52w": 120.0,
                "low_52w": 80.0,
            }
        return {}

    monkeypatch.setattr("app.agent.snapshot.verified_snapshot", fake_snap)
    block = verified_snapshot_block(["GOOD", "BAD"])
    assert "## VERIFIED SNAPSHOT" in block
    assert "Ground every price/indicator claim" in block
    assert "| symbol | price | chg1d | sma20 | sma50 | sma200 | rsi14 | vol20d | 52wH | 52wL |" in block
    # only one data row (GOOD) plus header rows
    assert block.count("GOOD") == 1
    assert "BAD" not in block
    # all-fail returns ""
    assert verified_snapshot_block(["BAD"]) == ""
    assert verified_snapshot_block([]) == ""


def test_verified_snapshot_block_never_raises(monkeypatch):
    from app.agent.snapshot import verified_snapshot_block

    def raising(sym, lookback_bars=250):
        raise RuntimeError("unexpected")

    monkeypatch.setattr("app.agent.snapshot.verified_snapshot", raising)
    # should not raise, returns ""
    assert verified_snapshot_block(["X"]) == ""


def test_extract_verdict_old_style():
    from app.agent.panel import extract_verdict

    v = extract_verdict("## VERDICT\nbias: bull\nconviction: 0.7")
    assert v["bias"] == "bull"
    assert v["conviction"] == 0.7
    # old-style has no rating -> None or missing both acceptable, but .get should be None
    assert v.get("rating") is None
    # byte-compatible with old test: == {"bias":"bull","conviction":0.7} should still pass via _VerdictDict
    assert v == {"bias": "bull", "conviction": 0.7}

    v2 = extract_verdict("bias= bear")
    assert v2["bias"] == "bear"
    assert v2["conviction"] is None

    v3 = extract_verdict("no verdict here")
    assert v3["bias"] is None

    v4 = extract_verdict("")
    assert v4["bias"] is None and v4["conviction"] is None and v4.get("rating") is None


def test_extract_verdict_new_style_with_rating():
    from app.agent.panel import extract_verdict

    v = extract_verdict("## VERDICT\nbias: bull\nconviction: 0.85\nrating: Buy")
    assert v["bias"] == "bull"
    assert v["conviction"] == 0.85
    assert v["rating"] == "Buy"

    v2 = extract_verdict("## VERDICT bias: bear conviction: 0.4 rating: Sell")
    assert v2["bias"] == "bear"
    assert v2["rating"] == "Sell"

    # case-insensitive
    v3 = extract_verdict("## VERDICT\nbias: neutral\nconviction: 0.5\nrating: overweight")
    assert v3["rating"] == "Overweight"

    v4 = extract_verdict("## VERDICT\nbias: bull\nconviction: 0.9\nrating: HOLD")
    assert v4["rating"] == "Hold"

    v5 = extract_verdict("## VERDICT\nbias: bear\nconviction: 0.6\nrating: underweight")
    assert v5["rating"] == "Underweight"


def test_extract_verdict_garbage_rating_ignored():
    from app.agent.panel import extract_verdict

    v = extract_verdict("## VERDICT\nbias: bull\nconviction: 0.7\nrating: garbage")
    assert v.get("rating") is None

    v2 = extract_verdict("## VERDICT\nbias: bull\nconviction: 0.7\nrating: StrongBuy")
    assert v2.get("rating") is None

    # rating absent entirely
    v3 = extract_verdict("## VERDICT\nbias: bear\nconviction: 0.3")
    assert v3.get("rating") is None


def test_verdict_instruction_contains_rating():
    from app.agent.panel import _verdict_instruction

    txt = _verdict_instruction()
    assert "rating" in txt.lower()
    assert "Buy" in txt
    assert "Sell" in txt


def test_synthesize_consensus_rating_mode():
    from app.agent.panel import synthesize

    def _m(label, rating):
        return {
            "label": label,
            "report": "## VERDICT bias: bull conviction: 0.5 rating: {}".format(rating) if rating else "report",
            "verdict": {"bias": "bull", "conviction": 0.5, "rating": rating},
            "trade_plan": [],
        }

    # mixed ratings -> mode is Buy (2 vs 1)
    members = [_m("A", "Buy"), _m("B", "Buy"), _m("C", "Hold")]
    s = synthesize(members)
    assert s["consensus_rating"] == "Buy"

    # another mix Overweight vs Hold -> Overweight majority
    members2 = [_m("A", "Overweight"), _m("B", "Overweight"), _m("C", "Overweight"), _m("D", "Hold")]
    s2 = synthesize(members2)
    assert s2["consensus_rating"] == "Overweight"


def test_synthesize_consensus_rating_half_threshold():
    from app.agent.panel import synthesize

    def _m(label, rating):
        return {
            "label": label,
            "report": "r",
            "verdict": {"bias": "bull", "conviction": 0.5, "rating": rating},
            "trade_plan": [],
        }

    # 3 members, only 1 rated -> < half (need >=2) => key absent
    members = [_m("A", "Buy"), _m("B", None), _m("C", None)]
    s = synthesize(members)
    assert "consensus_rating" not in s

    # 4 members, 2 rated -> exactly half => present
    members2 = [_m("A", "Sell"), _m("B", "Sell"), _m("C", None), _m("D", None)]
    s2 = synthesize(members2)
    assert s2["consensus_rating"] == "Sell"

    # 2 members, 1 rated -> half => present
    members3 = [_m("A", "Hold"), _m("B", None)]
    s3 = synthesize(members3)
    assert s3["consensus_rating"] == "Hold"

    # 0 ratings -> absent
    members4 = [_m("A", None), _m("B", None), _m("C", None)]
    s4 = synthesize(members4)
    assert "consensus_rating" not in s4
