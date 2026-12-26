"""AI Coach (feature #18) coverage.

Tests ``coach_report`` behavioural-leak detection on synthetic journals
(revenge trading, early exits, a healthy set, empty input) plus the LLM
resilience path and the /api/coach endpoint handler (mocked journal — no
network).
"""

from __future__ import annotations

import time

import pytest

import app.main as main
from app.journal_coach import coach_report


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
        "risk": kw.pop("risk", 10.0),
        "pnl": kw.pop("pnl", 0.0),
        "r_multiple": kw.pop("r_multiple", 0.0),
        "setup": kw.pop("setup", ""),
        "notes": kw.pop("notes", ""),
    }
    t.update(kw)
    return t


def _revenge_and_early_exit_set():
    now = time.time()
    return [
        # two straight losses ...
        _trade(id="l1", ts=now - 9000, pnl=-50, r_multiple=-0.5, risk=100, qty=1),
        _trade(id="l2", ts=now - 8700, pnl=-60, r_multiple=-0.6, risk=100, qty=1),
        # ... followed by a larger revenge winner cut at <1R
        _trade(id="r1", ts=now - 8400, pnl=20, r_multiple=0.2, risk=250, qty=3),
        _trade(id="l3", ts=now - 8000, pnl=-40, r_multiple=-0.4, risk=100, qty=1),
        _trade(id="r2", ts=now - 7800, pnl=-10, r_multiple=-0.1, risk=200, qty=2),
        _trade(id="l4", ts=now - 7400, pnl=-45, r_multiple=-0.45, risk=100, qty=1),
        _trade(id="r3", ts=now - 7200, pnl=15, r_multiple=0.15, risk=220, qty=2),
        # several more winners cut below 1R (early-exit pattern)
        _trade(id="w1", ts=now - 6000, pnl=50, r_multiple=0.5, risk=100, qty=1),
        _trade(id="w2", ts=now - 5500, pnl=50, r_multiple=0.5, risk=100, qty=1),
        _trade(id="w3", ts=now - 5000, pnl=50, r_multiple=0.5, risk=100, qty=1),
        _trade(id="w4", ts=now - 4500, pnl=50, r_multiple=0.5, risk=100, qty=1),
    ]


def _healthy_set():
    now = time.time()
    out = []
    for i in range(10):
        win = i % 2 == 0
        # spread across distinct days so we don't trigger the overtrading rule
        day_ts = now - i * 100_000  # ~1.15 days apart
        out.append(
            _trade(
                id=f"h{i}",
                ts=day_ts,
                date=time.strftime("%Y-%m-%d", time.gmtime(day_ts)),
                pnl=(150 if win else -100),
                r_multiple=(1.5 if win else -1.0),
                risk=100,
                qty=1,
            )
        )
    return out


class _FakeLLM:
    def __init__(self, result=None, error=None):
        self._result = result or {"report": "Coaching note from fake LLM."}
        self._error = error

    def chat(self, messages, tools):
        if self._error:
            raise self._error
        return self._result


@pytest.fixture
def no_network(monkeypatch):
    """Never hit the real LLM provider: patch make_client with a fake."""
    import app.journal_coach as coach_mod

    monkeypatch.setattr(coach_mod, "make_client", lambda cfg: _FakeLLM())


# ---------------------------------------------------------------------------
# coach_report: detection + stats
# ---------------------------------------------------------------------------

def test_revenge_and_early_exit_detected(no_network):
    report = coach_report(_revenge_and_early_exit_set(), days=30)
    stats = report["stats"]
    assert stats["n_trades"] == 11
    assert stats["revenge_count"] >= 3
    assert stats["early_exit_count"] >= 4

    titles = {f["title"] for f in report["findings"]}
    assert any("Revenge" in t for t in titles)
    assert any("winners" in t.lower() and "early" in t.lower() for t in titles)

    revenge = next(f for f in report["findings"] if "Revenge" in f["title"])
    assert revenge["severity"] == "high"
    assert revenge["trades"]
    assert revenge["evidence"]
    assert report["generated_at"]
    assert isinstance(report, dict)


def test_healthy_set_no_leaks(no_network):
    report = coach_report(_healthy_set(), days=30)
    stats = report["stats"]
    assert stats["n_trades"] == 10
    assert stats["revenge_count"] == 0
    assert stats["early_exit_count"] == 0
    assert stats["overall_win_rate"] == pytest.approx(0.5)
    assert report["findings"] == []


def test_empty_input_no_crash():
    report = coach_report([], [], days=30)
    assert report["stats"]["n_trades"] == 0
    assert report["stats"]["overall_win_rate"] is None
    assert report["findings"] == []
    assert report["coach_note"] is None
    assert report["note"] is not None
    assert report["generated_at"]


def test_malformed_input_no_crash():
    assert coach_report("not a list", days=30)["stats"]["n_trades"] == 0
    assert coach_report([None, 123, {"id": "ok"}], days=30)["stats"]["n_trades"] == 1


# ---------------------------------------------------------------------------
# LLM resilience
# ---------------------------------------------------------------------------

def test_coach_note_included_when_llm_ok(monkeypatch):
    import app.journal_coach as coach_mod

    monkeypatch.setattr(coach_mod, "_llm_coach_note", lambda stats, findings: "Great job holding winners — try a trailing stop.")
    report = coach_report(_revenge_and_early_exit_set(), days=30)
    assert report["coach_note"]
    assert "trailing" in report["coach_note"]


def test_llm_failure_falls_back(monkeypatch):
    import app.journal_coach as coach_mod

    def _boom(*a, **k):
        raise RuntimeError("LLM down")

    monkeypatch.setattr(coach_mod, "_llm_coach_note", _boom)
    report = coach_report(_revenge_and_early_exit_set(), days=30)
    # Never raises; falls back to rule-based with the fallback note.
    assert report["coach_note"] is None
    assert "unavailable" in (report["note"] or "")
    assert report["findings"]  # rule-based findings still present


def test_llm_timeout_falls_back_no_hang(monkeypatch):
    import time as _time

    import app.journal_coach as coach_mod

    class _SlowLLM:
        def chat(self, messages, tools):
            _time.sleep(5)  # longer than the (reduced) hard timeout
            return {"report": "too late"}

    monkeypatch.setattr(coach_mod, "make_client", lambda cfg: _SlowLLM())
    monkeypatch.setattr(coach_mod, "COACH_TIMEOUT_S", 1.0)
    t0 = _time.time()
    report = coach_report(_revenge_and_early_exit_set(), days=30)
    elapsed = _time.time() - t0
    assert elapsed < 4  # hard timeout fired well before the sleep finished
    assert report["coach_note"] is None
    assert "unavailable" in (report["note"] or "")


# ---------------------------------------------------------------------------
# /api/coach endpoint (handler called directly, mocked journal)
# ---------------------------------------------------------------------------

class _FakeJournal:
    def __init__(self, trades):
        self._trades = trades

    def list(self):
        return self._trades


def test_endpoint_returns_report(no_network, monkeypatch):
    import app.agent.journal as journal_mod

    monkeypatch.setattr(journal_mod, "trade_journal", lambda: _FakeJournal(_healthy_set()))
    body = main.api_coach_report(days=30)
    assert "generated_at" in body
    assert body["stats"]["n_trades"] == 10


def test_endpoint_empty_no_500(no_network, monkeypatch):
    import app.agent.journal as journal_mod

    monkeypatch.setattr(journal_mod, "trade_journal", lambda: _FakeJournal([]))
    body = main.api_coach_report(days=30)
    assert body["stats"]["n_trades"] == 0
    assert body["findings"] == []
    assert "generated_at" in body


def test_endpoint_journal_failure_still_200(no_network, monkeypatch):
    import app.agent.journal as journal_mod

    def _boom():
        raise RuntimeError("journal file corrupt")

    monkeypatch.setattr(journal_mod, "trade_journal", _boom)
    body = main.api_coach_report(days=30)
    assert body["findings"] == []
    assert "generated_at" in body
