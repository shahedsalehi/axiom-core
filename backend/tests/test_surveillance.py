"""Behavioral surveillance (feature #25) coverage.

Tests the deterministic rule-based detection in ``surveillance_report`` on
synthetic journals (revenge trading, overtrading on a losing day, cutting
winners early, a healthy set, empty input) plus the /api/surveillance endpoint
handler (mocked journal — no network).
"""

from __future__ import annotations

import time

import pytest

import app.main as main
from app.surveillance import surveillance_report


def _trade(**kw):
    t = {
        "id": kw.pop("id", "x"),
        "ts": kw.pop("ts", time.time()),
        "date": kw.pop("date", time.strftime("%Y-%m-%d")),
        "symbol": kw.pop("symbol", "SPY"),
        "instrument": kw.pop("instrument", "stock"),
        "side": kw.pop("side", "long"),
        "entry": kw.pop("entry", 100.0),
        "exit": kw.pop("exit", 101.0),
        "qty": kw.pop("qty", 1),
        "risk": kw.pop("risk", 100.0),
        "pnl": kw.pop("pnl", 0.0),
        "r_multiple": kw.pop("r_multiple", None),
        "setup": kw.pop("setup", ""),
        "notes": kw.pop("notes", ""),
    }
    t.update(kw)
    return t


def _revenge_set():
    now = time.time()
    return [
        _trade(id="l1", ts=now - 7200, pnl=-50, r_multiple=-0.5),
        # opened 10 minutes after the loss -> revenge
        _trade(id="r1", ts=now - 6600, pnl=20, r_multiple=0.2),
        # hours later -> outside the window, not revenge
        _trade(id="w1", ts=now - 200, pnl=150, r_multiple=1.5),
    ]


def _overtrading_set():
    base = time.time() - 86400 * 3
    heavy = [
        # 6 losing trades on one day -> over the cap AND >2x the preceding baseline
        _trade(id=f"o{i}", ts=base + i * 60, date="2026-08-10", pnl=-10, r_multiple=-0.1) for i in range(6)
    ]
    light = [
        # two light days BEFORE the heavy day -> baseline of 1 trade/day
        _trade(id="b1", ts=base - 86400 * 2, date="2026-08-08", pnl=20, r_multiple=2.0),
        _trade(id="c1", ts=base - 86400 * 4, date="2026-08-06", pnl=15, r_multiple=1.5),
    ]
    return heavy + light


def _cutting_winners_set():
    now = time.time()
    return [
        _trade(id="c1", ts=now - 2000, pnl=15, r_multiple=0.15, entry=100.0, exit=101.0),
        _trade(id="g1", ts=now - 1500, pnl=150, r_multiple=1.5, entry=100.0, exit=110.0),
    ]


def _healthy_set():
    now = time.time()
    out = []
    for i in range(10):
        win = i % 2 == 0
        day_ts = now - i * 100_000  # ~1.15 days apart -> no overtrading trigger
        out.append(
            _trade(
                id=f"h{i}",
                ts=day_ts,
                date=time.strftime("%Y-%m-%d", time.gmtime(day_ts)),
                pnl=(150 if win else -100),
                r_multiple=(1.5 if win else -1.0),
            )
        )
    return out


# ---------------------------------------------------------------------------
# surveillance_report: detection + stats
# ---------------------------------------------------------------------------

def test_empty_trades_graceful():
    report = surveillance_report(trades=[], days=30)
    assert report["stats"] == {}
    assert report["signals"] == {"revenge": [], "overtrading": [], "cutting_winners": []}
    assert report["note"] == "No trades in window."
    assert report["generated_at"]
    assert report["window_days"] == 30


def test_revenge_detected():
    report = surveillance_report(trades=_revenge_set(), days=30)
    revenge = report["signals"]["revenge"]
    assert len(revenge) == 1
    ev = revenge[0]
    assert ev["trigger_trade"]["id"] == "l1"
    assert ev["revenge_trade"]["id"] == "r1"
    assert ev["minutes_after"] == pytest.approx(10.0, abs=0.1)
    assert ev["trigger_trade"]["pnl"] == -50


def test_overtrading_flags_heavy_losing_day():
    report = surveillance_report(trades=_overtrading_set(), days=30)
    ot = report["signals"]["overtrading"]
    assert len(ot) == 1
    ev = ot[0]
    assert ev["date"] == "2026-08-10"
    assert ev["trades"] == 6
    assert ev["pnl"] == -60
    # D13: baseline = average over the days strictly BEFORE the losing day
    # (2 light days, 1 trade each -> baseline 1.0), never including the day itself
    assert ev["baseline"] == pytest.approx(1.0)
    assert "cap 5" in ev["flag"]
    assert "baseline" in ev["flag"]


def test_cutting_winners_flags_small_r():
    report = surveillance_report(trades=_cutting_winners_set(), days=30)
    cutting = report["signals"]["cutting_winners"]
    assert len(cutting) == 1
    ev = cutting[0]
    assert ev["symbol"] == "SPY"
    assert ev["r_multiple"] == pytest.approx(0.15)
    assert "0.30" in ev["flag"]


def test_healthy_set_no_leaks():
    report = surveillance_report(trades=_healthy_set(), days=30)
    assert report["stats"]["trades"] == 10
    assert report["stats"]["win_rate"] == pytest.approx(0.5)
    assert all(not report["signals"][k] for k in report["signals"])
    assert "no behavioral leaks" in report["summary"]


def test_malformed_input_no_crash():
    assert surveillance_report(trades="not a list", days=30)["stats"] == {}
    # D7: undated/unparseable trades are OUTSIDE any window; a dated one counts
    report = surveillance_report(
        trades=[None, 123, {"id": "ok"}, {"id": "ok2", "ts": time.time(), "pnl": 10}],
        days=30,
    )
    assert report["stats"]["trades"] == 1


# ---------------------------------------------------------------------------
# D7: window filtering (unparseable dates excluded; date-only = UTC midnight)
# ---------------------------------------------------------------------------


def test_window_excludes_undated_trades():
    report = surveillance_report(trades=[{"id": "u1", "pnl": 10}], days=30)
    assert report["stats"] == {}
    assert report["note"] == "No trades in window."


def test_window_drops_trades_older_than_days():
    report = surveillance_report(trades=[_trade(id="old", ts=time.time() - 86400 * 90, pnl=10)], days=30)
    assert report["stats"] == {}


def test_window_keeps_date_only_trades_at_utc_midnight():
    # a trade with only a date (no epoch ts) is anchored at UTC midnight —
    # it must land inside a 30-day window
    yesterday = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 86400))
    report = surveillance_report(trades=[_trade(id="d1", ts=None, date=yesterday, pnl=10)], days=30)
    assert report["stats"]["trades"] == 1


# ---------------------------------------------------------------------------
# D12 / D15: revenge detection — consecutive losses collapse, dedupe by
# trigger, identical-timestamp batch trades still flag.
# ---------------------------------------------------------------------------


def test_revenge_consecutive_losses_collapse_to_first():
    now = time.time()
    trades = [
        _trade(id="l1", ts=now - 3600, pnl=-50, r_multiple=-1.0),
        _trade(id="l2", ts=now - 3000, pnl=-20, r_multiple=-0.4),
        _trade(id="l3", ts=now - 2400, pnl=-30, r_multiple=-0.6),
        _trade(id="r1", ts=now - 1800, pnl=40, r_multiple=0.8),
    ]
    revenge = surveillance_report(trades=trades, days=30)["signals"]["revenge"]
    # exactly one flag, triggered by the FIRST loss of the streak
    assert len(revenge) == 1
    assert revenge[0]["trigger_trade"]["id"] == "l1"
    assert revenge[0]["revenge_trade"]["id"] == "r1"


def test_revenge_dedupes_trigger_one_flag_per_loss():
    now = time.time()
    trades = [
        _trade(id="l1", ts=now - 3000, pnl=-50, r_multiple=-1.0),
        _trade(id="r1", ts=now - 2500, pnl=10, r_multiple=0.1),
        _trade(id="r2", ts=now - 2000, pnl=15, r_multiple=0.2),
    ]
    revenge = surveillance_report(trades=trades, days=30)["signals"]["revenge"]
    assert len(revenge) == 1
    assert revenge[0]["trigger_trade"]["id"] == "l1"
    assert revenge[0]["revenge_trade"]["id"] == "r1"


def test_revenge_identical_timestamps_flag():
    now = time.time()
    trades = [
        _trade(id="loss1", ts=now, pnl=-50, r_multiple=-1.0),
        _trade(id="win1", ts=now, pnl=30, r_multiple=1.0),
    ]
    revenge = surveillance_report(trades=trades, days=30)["signals"]["revenge"]
    assert len(revenge) == 1
    assert revenge[0]["trigger_trade"]["id"] == "loss1"
    assert revenge[0]["revenge_trade"]["id"] == "win1"
    assert revenge[0]["minutes_after"] == 0.0


# ---------------------------------------------------------------------------
# D13: overtrading baseline uses preceding days only
# ---------------------------------------------------------------------------


def test_overtrading_baseline_zero_when_no_preceding_days():
    # a heavy losing day at the START of the window has no preceding baseline —
    # it still flags on the cap alone, and never counts itself in its baseline
    trades = [
        _trade(id=f"o{i}", ts=time.time() - 86400, date="2026-08-17", pnl=-5) for i in range(6)
    ]
    ot = surveillance_report(trades=trades, days=30)["signals"]["overtrading"]
    assert len(ot) == 1
    assert ot[0]["baseline"] == 0
    assert "cap 5" in ot[0]["flag"]
    assert "baseline" not in ot[0]["flag"]


# ---------------------------------------------------------------------------
# D14: stats — None pnl counted as neither, "nan" r_multiple excluded from avg_r
# ---------------------------------------------------------------------------


def test_stats_ignore_none_pnl_and_junk_r():
    now = time.time()
    trades = [
        _trade(id="w1", ts=now - 100, pnl=100, r_multiple=2.0),
        _trade(id="l1", ts=now - 90, pnl=-50, r_multiple="nan"),
        _trade(id="z1", ts=now - 80, pnl=None, r_multiple=None),
    ]
    stats = surveillance_report(trades=trades, days=30)["stats"]
    assert stats["trades"] == 3
    assert stats["wins"] == 1
    assert stats["losses"] == 1
    # the "nan" r_multiple coerced to 0.0 must not drag the average to ~1.0
    assert stats["avg_r"] == pytest.approx(2.0)


# ---------------------------------------------------------------------------
# /api/surveillance endpoint (handler called directly, mocked journal)
# ---------------------------------------------------------------------------

class _FakeJournal:
    def __init__(self, trades):
        self._trades = trades

    def list(self):
        return self._trades


def test_endpoint_returns_report(monkeypatch):
    import app.agent.journal as journal_mod

    monkeypatch.setattr(journal_mod, "trade_journal", lambda: _FakeJournal(_healthy_set()))
    body = main.api_surveillance(days=30)
    assert "generated_at" in body
    assert body["stats"]["trades"] == 10
    assert "signals" in body


def test_endpoint_empty_no_500(monkeypatch):
    import app.agent.journal as journal_mod

    monkeypatch.setattr(journal_mod, "trade_journal", lambda: _FakeJournal([]))
    body = main.api_surveillance(days=30)
    assert body["stats"] == {}
    assert body["signals"]["revenge"] == []
    assert body["note"] == "No trades in window."


def test_endpoint_journal_failure_still_200(monkeypatch):
    import app.agent.journal as journal_mod

    def _boom():
        raise RuntimeError("journal file corrupt")

    monkeypatch.setattr(journal_mod, "trade_journal", _boom)
    body = main.api_surveillance(days=30)
    assert body["stats"] == {}
    assert body["signals"]["revenge"] == []
    assert "Could not read the journal." in body["note"]