"""Tests for the short-locate & borrow tracker (feature #26).

Pure-rule tests drive ``app.shortlocate`` with a fake Alpaca client injected
via ``app.shortlocate._make_client`` — no live network.
"""

from __future__ import annotations

from app import shortlocate as sl


class _FakeAsset:
    """Stand-in Alpaca client returning canned, JSON-safe data."""

    def __init__(self, *, shortable: bool = True, tradable: bool = True, status: str = "active"):
        self._shortable = shortable
        self._tradable = tradable
        self._status = status

    def asset(self, symbol: str) -> dict:
        return {
            "symbol": symbol,
            "name": symbol,
            "class": "us_equity",
            "tradable": self._tradable,
            "fractionable": True,
            "shortable": self._shortable,
            "status": self._status,
        }

    def quote(self, symbol: str) -> dict:
        return {"symbol": symbol, "last": 45.0}


class _BrokenAsset(_FakeAsset):
    def asset(self, symbol: str) -> dict:
        raise RuntimeError("broker down")


def test_empty_input_returns_graceful_empty(monkeypatch):
    monkeypatch.setattr(sl, "_make_client", lambda paper=None: _FakeAsset())
    out = sl.short_locate([])
    assert out["symbols"] == []
    assert out["summary"] == {"locatable": 0, "hard_to_borrow": 0, "not_locateable": 0}
    assert "No symbols" in out["note"]


def test_asset_lookup_failure_returns_note_without_raising(monkeypatch):
    monkeypatch.setattr(sl, "_make_client", lambda paper=None: _BrokenAsset())
    out = sl.short_locate(["AAA"])
    row = out["symbols"][0]
    assert row["symbol"] == "AAA"
    assert row["note"] == "asset lookup failed"
    assert row["shortable"] is None
    assert out["summary"]["not_locateable"] == 1


def test_short_locate_rows_have_expected_keys(monkeypatch):
    monkeypatch.setattr(sl, "_make_client", lambda paper=None: _FakeAsset())
    out = sl.short_locate(["SPY", "TSLA"])
    assert len(out["symbols"]) == 2
    for row in out["symbols"]:
        assert {"symbol", "shortable", "borrow_fee_bp", "recall_risk", "reg_sho", "note"} <= set(row)
    assert all(r["shortable"] is True for r in out["symbols"])
    assert all(r["recall_risk"] is False for r in out["symbols"])
    assert all(r["reg_sho"] is True for r in out["symbols"])
    assert out["summary"]["locatable"] == 2
    assert out["summary"]["hard_to_borrow"] == 0


def test_hard_to_borrow_and_recall_risk_when_not_shortable(monkeypatch):
    monkeypatch.setattr(sl, "_make_client", lambda paper=None: _FakeAsset(shortable=False))
    out = sl.short_locate(["GME"])
    row = out["symbols"][0]
    assert row["shortable"] is False
    assert row["recall_risk"] is True
    assert out["summary"]["hard_to_borrow"] == 1
    assert out["summary"]["locatable"] == 0


def test_borrow_fee_heuristic_buckets(monkeypatch):
    # Low-vol (flat) series lands in the lowest bucket.
    monkeypatch.setattr(sl, "_load_closes", lambda symbol: [100.0] * 25)
    fee = sl._borrow_fee("STABLE")
    assert fee is not None
    assert fee["fee_bp"] == 15
    assert fee["source"] == "heuristic: realized vol"
    assert "disclaimer" in fee

    # High-vol (alternating ±5% daily) series lands in the top bucket.
    volatile = [100.0]
    for i in range(25):
        volatile.append(volatile[-1] * (1.05 if i % 2 == 0 else 0.95))
    monkeypatch.setattr(sl, "_load_closes", lambda symbol: volatile)
    assert sl._borrow_fee("WILD")["fee_bp"] == 200

    # No cached prices -> None (no fee estimate).
    monkeypatch.setattr(sl, "_load_closes", lambda symbol: [])
    assert sl._borrow_fee("NONE") is None


def test_hard_to_borrow_fee_floor(monkeypatch):
    # Flat series implies the lowest vol bucket (15 bp), but a name the broker
    # marks non-shortable is floored at the hard-to-borrow fee.
    monkeypatch.setattr(sl, "_make_client", lambda paper=None: _FakeAsset(shortable=False))
    monkeypatch.setattr(sl, "_load_closes", lambda symbol: [100.0] * 25)
    out = sl.short_locate(["GME"])
    row = out["symbols"][0]
    assert row["borrow_fee_bp"] == 500
    assert row["recall_risk"] is True


def test_reg_sho_below_dollar_threshold_warns(monkeypatch):
    class _PennyStock(_FakeAsset):
        def quote(self, symbol: str) -> dict:
            return {"symbol": symbol, "last": 0.40}

    monkeypatch.setattr(sl, "_make_client", lambda paper=None: _PennyStock())
    out = sl.short_locate(["SNDL"])
    row = out["symbols"][0]
    assert row["reg_sho"] is False


# ---------- E6: cached price data without a Close column ----------


def test_load_closes_guards_few_columns(monkeypatch):
    import pandas as pd

    import app.data.local_cache as lc_mod

    class _NarrowCache:
        def load(self, symbol: str):
            return pd.DataFrame({"Date": ["2026-01-01"]})  # 1 column, no Close

    monkeypatch.setattr(lc_mod, "LocalCache", _NarrowCache)
    assert sl._load_closes("XYZ") == []

    class _ThreeColCache:
        def load(self, symbol: str):
            return pd.DataFrame({"Date": ["2026-01-01"], "Open": [1.0], "High": [1.1]})  # 3 columns

    monkeypatch.setattr(lc_mod, "LocalCache", _ThreeColCache)
    assert sl._load_closes("XYZ") == []


def test_load_closes_uses_named_close_column(monkeypatch):
    import pandas as pd

    import app.data.local_cache as lc_mod

    class _FullCache:
        def load(self, symbol: str):
            return pd.DataFrame({"Date": ["2026-01-01"], "Open": [1.0], "High": [1.1], "Low": [0.9], "Close": [1.05]})

    monkeypatch.setattr(lc_mod, "LocalCache", _FullCache)
    assert sl._load_closes("XYZ") == [1.05]


# ---------- E15: duplicate symbols are deduped (order preserved) ----------


def test_duplicate_symbols_deduped(monkeypatch):
    calls = []

    class _Counting(_FakeAsset):
        def asset(self, symbol: str) -> dict:
            calls.append(symbol)
            return super().asset(symbol)

    monkeypatch.setattr(sl, "_make_client", lambda paper=None: _Counting())
    out = sl.short_locate(["SPY", "spy", "SPY"])
    assert len(out["symbols"]) == 1
    assert out["symbols"][0]["symbol"] == "SPY"
    assert out["summary"]["locatable"] == 1
    assert calls == ["SPY"]


# ---------- E16: hard-to-borrow floor applies even without price data ----------


def test_hard_to_borrow_floor_without_price_data(monkeypatch):
    monkeypatch.setattr(sl, "_make_client", lambda paper=None: _FakeAsset(shortable=False))
    monkeypatch.setattr(sl, "_load_closes", lambda symbol: [])
    out = sl.short_locate(["GME"])
    row = out["symbols"][0]
    assert row["shortable"] is False
    assert row["borrow_fee_bp"] == 500
    assert row["fee_source"] == "hard-to-borrow floor"


# ---------- E17: Reg SHO sub-$1 names are not counted as locatable ----------


def test_reg_sho_false_counts_not_locateable(monkeypatch):
    class _PennyStock(_FakeAsset):
        def quote(self, symbol: str) -> dict:
            return {"symbol": symbol, "last": 0.40}

    monkeypatch.setattr(sl, "_make_client", lambda paper=None: _PennyStock())
    monkeypatch.setattr(sl, "_load_closes", lambda symbol: [])
    out = sl.short_locate(["SNDL"])
    row = out["symbols"][0]
    assert row["reg_sho"] is False
    assert "Reg SHO" in row["note"]
    assert out["summary"]["locatable"] == 0
    assert out["summary"]["hard_to_borrow"] == 0
    assert out["summary"]["not_locateable"] == 1