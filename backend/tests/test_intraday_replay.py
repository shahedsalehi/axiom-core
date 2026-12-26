"""Rehearse recorded day entries without a broker or forward data."""

from datetime import date

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.engine.intraday_replay import replay_session
from app.main import app, cache

DAY = date(2026, 11, 27)


def _bars() -> pd.DataFrame:
    frame = pd.DataFrame({"Open": 104.0, "High": 105.0, "Low": 103.0, "Close": 104.0, "Volume": 2000.0},
                         index=pd.date_range("2026-11-27 09:30", periods=42, freq="5min"))
    frame.iloc[:3] = [100, 101, 99, 100, 400]
    return frame


def _replay(frame, **changes):
    return replay_session(frame, **{
        "session_date": DAY, "interval": "5m", "setup": "orb", "equity": 100_000,
        "spread_bps": 4, "slippage_bps": 2, "latency_bars": 0, "participation_pct": 1, **changes,
    })


def test_early_close_with_partial_entry_and_exit():
    bars = _bars()
    bars.loc["2026-11-27 12:45", "Volume"] = 500
    replay = _replay(bars, latency_bars=1)
    signal, entry, scale, final = replay["events"]
    assert (signal["kind"], signal["time"][11:16]) == ("signal", "09:50")
    assert (entry["time"][11:16], entry["shares"], entry["requested_shares"]) == ("09:55", 20, 48)
    assert entry["price"] == pytest.approx(104.0416)
    assert (scale["time"][11:16], scale["shares"], scale["remaining_shares"]) == ("12:50", 5, 15)
    assert (final["time"][11:16], final["shares"], final["remaining_shares"]) == ("12:55", 15, 0)
    assert replay["session_close"][11:16] == "13:00" and replay["status"] == "complete"
    assert replay["realized_pnl"] == pytest.approx(-1.66)


def test_partial_stop_reconciles_and_locks_session_after_gap_loss():
    bars = _bars()
    bars.iloc[4, bars.columns.get_loc("Volume")] = 500
    bars.iloc[5] = [40.0, 45.0, 30.0, 42.0, 2000.0]
    replay = _replay(bars)
    entry, stopped, finished = [event for event in replay["events"] if event["kind"] in ("entry", "exit")]
    assert (entry["shares"], stopped["shares"], finished["shares"]) == (20, 5, 15)
    assert stopped["reason"] == finished["reason"] == "gap_stop"
    assert stopped["price"] < 40.0 and finished["price"] > 99.0
    assert replay["risk_lock"] == "daily_loss" and replay["open_shares"] == 0


def test_missing_bar_does_not_use_later_bars():
    bars = _bars()
    after_entry = bars.drop(bars.index[5])
    current = _replay(after_entry)
    earlier_only = _replay(bars.iloc[:5])
    assert current == earlier_only
    assert current["status"] == "incomplete" and current["bars_used"] == 5
    assert current["first_missing_bar"][11:16] == "09:55"
    assert current["open_shares"] == 20 and current["open_stop"] == 99
    assert not any(event["kind"] == "exit" for event in current["events"])


def test_illiquid_cutoff_keeps_remaining_shares_open():
    bars = _bars()
    bars.loc["2026-11-27 12:45":, "Volume"] = 0
    result = _replay(bars)
    assert result["status"] == "open_at_close"
    assert result["open_shares"] == 20 and result["realized_pnl"] == 0


def test_day_replay_route_uses_cache_only(monkeypatch):
    from app.modules.execution import router

    monkeypatch.setattr(router, "_require_admin", lambda request: None)

    def read_cached(symbol, interval):
        assert (symbol, interval) == ("SPY", "5m")
        return _bars()

    def forbid_broker(*args, **kwargs):
        pytest.fail("A simulated replay attempted broker access")

    monkeypatch.setattr(cache, "load_intraday", read_cached)
    monkeypatch.setattr("app.data.alpaca.make_client", forbid_broker)
    client = TestClient(app)
    req = {"symbol": "spy", "session_date": str(DAY), "equity": 100000}
    result = client.post("/api/execution/day-replay", json=req)
    assert result.status_code == 200 and result.json()["simulation"] is True
    assert client.post("/api/execution/day-replay", json={**req, "session_date": "2026-11-26"}).status_code == 400
    assert client.post("/api/execution/day-replay", json={**req, "equity": 0}).status_code == 422
