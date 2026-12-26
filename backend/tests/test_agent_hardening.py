"""Agent-subsystem hardening tests.

Covers the overnight hardening sweep:
- atomic writes in agent stores (a crash mid-write leaves the original intact),
- runner survives a provider raising a non-LLMError exception,
- runner HITL gate always releases (approve / timeout / cancel-away),
- _compact() terminates when the conversation cannot shrink below budget,
- trade-plan parsing is fully tolerant of malformed JSON,
- scheduler overlap guard + consecutive-error backoff,
- calibration/episode JSON safety (zero outcomes, NaN/Inf never leak).
"""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

import app.agent.runner as runner_mod
from app.agent import store as store_mod
from app.agent import plan as plan_mod
from app.agent.knowledge import EpisodeStore
from app.agent.morning import extract_trade_plan
from app.agent.outcomes import _parse_date, calibration_stats
from app.agent.plan import PlanStore
from app.agent.runner import AgentRunner, run_agent
from app.agent.store import SessionStore


class _FakeCfg:
    """Minimal cfg satisfying AgentRunner/_context_budget (mock provider)."""

    def provider(self):
        return "mock"

    def preset(self):
        return {"api": "mock"}

    def base_url(self):
        return ""

    def model(self):
        return ""

    def temperature(self):
        return 0.4

    def api_key(self):
        return ""

    def max_rounds(self):
        return 3

    def max_tokens(self):
        return 1024

    def hitl_gates(self):
        return False


def _store(tmp_path):
    return SessionStore(root=tmp_path / "sessions")


# ---------------------------------------------------------------------------
# Atomic writes: crash mid-save leaves the original store intact
# ---------------------------------------------------------------------------

# The files that ARE the SQLite store (the database plus its WAL sidecars).
# Anything else next to them is scratch a crashed write left behind — the failure
# mode the JSON store expressed as a half-written ``*.tmp`` beside the document.
_DB_FILES = frozenset({"axiom.db", "axiom.db-wal", "axiom.db-shm"})


def _litter(root):
    """Scratch files a crashed write left beside the database ([] when clean)."""
    return sorted(
        str(p.relative_to(root))
        for p in Path(root).rglob("*")
        if p.is_file() and p.name not in _DB_FILES
    )


def test_session_store_survives_dumps_crash_mid_save(monkeypatch, tmp_path):
    """A crash in the write path's JSON serialiser (``json.dumps``) must leave
    the stored session exactly as it was: the event written earlier in the same
    transaction is rolled back, the row is untouched, no scratch file is left
    beside the database, and the next save recovers cleanly."""
    store = _store(tmp_path)
    sid = store.create({"title": "t", "objective": "o"})
    original = store.get(sid)
    assert original is not None

    real_dumps = json.dumps
    state = {"crashed": False}

    def flaky_dumps(obj, **kw):
        if not state["crashed"]:
            state["crashed"] = True
            raise RuntimeError("simulated crash mid-write")
        return real_dumps(obj, **kw)

    # The write path still serialises the step payload with json.dumps (only the
    # document body moved into SQLite), and that happens *after* the event row of
    # the same transaction has been inserted — so the crash lands mid-write.
    monkeypatch.setattr(store_mod.json, "dumps", flaky_dumps)
    with pytest.raises(RuntimeError):
        store.append_event(
            sid,
            "tool",
            "should not persist",
            step={"tool": "backtest", "args": {"symbol": "SPY"}},
        )
    monkeypatch.undo()

    # one transaction: row untouched, the already-inserted event gone with it
    assert store.get(sid) == original
    assert store.get_events(sid) == []
    assert _litter(tmp_path) == []

    # the next save (real dumps) works and persists
    store.append_event(sid, "tool", "persisted now")
    assert any(e["message"] == "persisted now" for e in store.get_events(sid))


def test_session_store_survives_commit_failure_after_write(monkeypatch, tmp_path):
    """A crash after the writes but before the commit — the store's durability
    point, the SQLite form of a failed ``os.replace`` — must not leave a partial
    change behind: the committed state still reads back exactly as before."""
    from app.core import db

    store = _store(tmp_path)
    sid = store.create({"title": "t", "objective": "o"})
    original = store.get(sid)
    assert original is not None

    real_connect = db.connect

    @contextmanager
    def failing_commit(path=None):
        with real_connect(path) as conn:
            yield conn
            raise sqlite3.OperationalError("power loss before commit")

    monkeypatch.setattr(db, "connect", failing_commit)
    with pytest.raises(sqlite3.OperationalError):
        store.append_event(sid, "tool", "lost")
    monkeypatch.undo()

    # nothing from the failed transaction became durable
    assert store.get(sid) == original
    assert store.get_events(sid) == []
    assert _litter(tmp_path) == []

    # the store is usable again
    store.append_event(sid, "tool", "persisted now")
    assert any(e["message"] == "persisted now" for e in store.get_events(sid))


def test_plan_and_knowledge_stores_roundtrip_through_atomic_write(tmp_path):
    planstore = PlanStore(root=tmp_path / "plans")
    p = planstore.create(title="P", report="r", trade_plan=[{"symbol": "SPY"}])
    assert planstore.get(p["id"])["trade_plan"][0]["symbol"] == "SPY"
    eps = EpisodeStore(path=tmp_path / "episodes.json")
    rec = eps.add(ts=1_700_000_000.0, kind="debate", symbols=["SPY"])
    assert eps.for_symbols(["SPY"])[0]["id"] == rec["id"]


# ---------------------------------------------------------------------------
# Runner: unexpected provider exceptions fail the session cleanly
# ---------------------------------------------------------------------------


class _BoomClient:
    """LLM client whose chat() raises an unexpected (non-LLMError) type."""

    def __init__(self, exc_type=RuntimeError):
        self._exc_type = exc_type

    def chat(self, messages, tools):
        raise self._exc_type("provider exploded")


def test_run_agent_runtime_error_ends_session_cleanly(monkeypatch, tmp_path):
    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: _BoomClient(RuntimeError))
    store = _store(tmp_path)
    sid = store.create({"title": "t", "objective": "o"})
    res = run_agent(_FakeCfg(), store, sid)
    assert res["status"] == "error"
    doc = store.get(sid)
    assert doc["status"] == "error"
    assert any(
        e["type"] == "error" and "Provider crashed unexpectedly" in e["message"]
        for e in doc["events"]
    )
    # replay was persisted for debugging before failing
    assert isinstance(doc.get("replay"), list)


@pytest.mark.parametrize("exc_type", [KeyError, ValueError, ConnectionError])
def test_run_agent_arbitrary_exception_types_are_contained(monkeypatch, tmp_path, exc_type):
    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: _BoomClient(exc_type))
    store = _store(tmp_path)
    sid = store.create({"title": "t", "objective": "o"})
    res = run_agent(_FakeCfg(), store, sid)  # must not raise out of run()
    assert res["status"] == "error"
    assert store.get(sid)["status"] == "error"


# ---------------------------------------------------------------------------
# Runner: HITL gate always releases
# ---------------------------------------------------------------------------


class _HitlCfg(_FakeCfg):
    def hitl_gates(self):
        return True


def test_hitl_gate_approval_releases_pending_and_status(monkeypatch, tmp_path):
    store = _store(tmp_path)
    sid = store.create({"title": "t", "objective": "o"})
    r = AgentRunner(_HitlCfg(), store, sid)

    orig_get = r.store.get

    def get_with_verdict(s_id):
        store.update(s_id, pending={"_verdict": "approved"})
        return orig_get(s_id)

    monkeypatch.setattr(r.store, "get", get_with_verdict)  # first poll carries the verdict
    verdict = r._await_approval("monte_carlo", {"n_sims": 500}, "big run")
    assert verdict == "approved"
    doc = orig_get(sid)  # read via the unpatched accessor
    assert doc["pending"] is None
    assert doc["status"] == "running"  # rescued out of awaiting_approval


def test_hitl_gate_timeout_returns_to_running(monkeypatch, tmp_path):
    store = _store(tmp_path)
    sid = store.create({"title": "t", "objective": "o"})
    r = AgentRunner(_HitlCfg(), store, sid)

    clock = {"now": 1000.0}
    monkeypatch.setattr(runner_mod.time, "time", lambda: clock["now"])
    monkeypatch.setattr(
        runner_mod.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + 120)
    )

    verdict = r._await_approval("parameter_sweep", {"values": list(range(10))}, "wide sweep")
    assert verdict == "timeout"
    doc = store.get(sid)
    assert doc["pending"] is None
    assert doc["status"] == "running"  # never left hanging in awaiting_approval
    assert any("closed without a verdict" in e["message"] for e in doc["events"])


def test_hitl_gate_user_cancel_wins_over_resume(monkeypatch, tmp_path):
    store = _store(tmp_path)
    sid = store.create({"title": "t", "objective": "o"})
    r = AgentRunner(_HitlCfg(), store, sid)

    orig_get = r.store.get

    def get_after_cancel(s_id):
        doc = orig_get(s_id)
        if doc.get("status") == "awaiting_approval":
            # simulate the user cancelling via the UI while we wait
            store.set_status(s_id, "cancelled")
            doc = orig_get(s_id)
        return doc

    monkeypatch.setattr(r.store, "get", get_after_cancel)
    verdict = r._await_approval("screen", {"universe": ["A", "B"]}, "scan")
    assert verdict == "timeout"
    doc = store.get(sid)
    assert doc["status"] == "cancelled"  # user's cancellation is respected
    assert doc["pending"] is None


def test_hitl_gate_release_never_raises(monkeypatch, tmp_path):
    store = _store(tmp_path)
    sid = store.create({"title": "t", "objective": "o"})
    r = AgentRunner(_HitlCfg(), store, sid)

    orig_update = r.store.update

    def broken_on_release(s_id, **fields):
        if "pending" in fields and fields["pending"] is None:
            raise OSError("disk gone")  # only the gate-RELEASE write fails
        return orig_update(s_id, **fields)

    monkeypatch.setattr(r.store, "update", broken_on_release)
    clock = {"now": 1000.0}
    monkeypatch.setattr(runner_mod.time, "time", lambda: clock["now"])
    monkeypatch.setattr(
        runner_mod.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + 120)
    )
    # even with the release write failing, _await_approval returns normally
    assert r._await_approval("basket", {"symbols": ["A"]}, "x") == "timeout"


# ---------------------------------------------------------------------------
# Runner: compaction always terminates
# ---------------------------------------------------------------------------


def test_compact_terminates_when_budget_cannot_be_met(monkeypatch, tmp_path):
    monkeypatch.setattr(runner_mod, "_context_budget", lambda cfg: 50)
    store = _store(tmp_path)
    sid = store.create({"title": "t", "objective": "o"})
    r = AgentRunner(_FakeCfg(), store, sid)
    huge = "x" * 4000
    r.messages = [
        {"role": "system", "content": huge},  # index 0 kept
        {"role": "user", "content": huge},  # index 1 kept
    ]
    for _ in range(5):  # droppable pairs
        r.messages.append({"role": "assistant", "content": huge})
        r.messages.append({"role": "result", "content": huge})
    r._compact()  # must terminate even though the budget stays unreachable
    assert len(r.messages) == 2  # everything droppable went; loop stopped


def test_compact_noop_when_nothing_droppable(monkeypatch, tmp_path):
    monkeypatch.setattr(runner_mod, "_context_budget", lambda cfg: 100)
    store = _store(tmp_path)
    sid = store.create({"title": "t", "objective": "o"})
    r = AgentRunner(_FakeCfg(), store, sid)
    r.messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u" * 50000},
    ]
    r._compact()  # over budget but nothing to drop -> immediate return
    assert len(r.messages) == 2


# ---------------------------------------------------------------------------
# Trade-plan parsing tolerance
# ---------------------------------------------------------------------------


def test_extract_trade_plan_malformed_json_never_raises():
    for bad in (
        "",
        None,
        "no plan here",
        "## TRADE PLAN",
        '## TRADE PLAN\n{"ideas": [',
        '## TRADE PLAN\n{"ideas": [{"symbol": "SPY"',
        "## TRADE PLAN\n{not json at all}",
        "## TRADE PLAN\n[]{}random((( ",
    ):
        out = extract_trade_plan(bad)  # must not raise
        assert isinstance(out, list)


def test_extract_trade_plan_salvage_still_works():
    report = (
        "## TRADE PLAN\n"
        '{"ideas": [{"symbol": "SPY", "side": "long", "entry": 500},'
        ' {"symbol": "QQQ", "side": "short"'
    )
    ideas = extract_trade_plan(report)
    assert len(ideas) == 1
    assert ideas[0]["symbol"] == "SPY"


# ---------------------------------------------------------------------------
# Scheduler guards
# ---------------------------------------------------------------------------


class _FakeStore:
    def __init__(self, sessions):
        self.sessions = sessions
        self.updates = []
        self.events = []

    def list(self):
        return [dict(s) for s in self.sessions]

    def update(self, sid, **fields):
        self.updates.append((sid, dict(fields)))

    def append_event(self, sid, etype, message):
        self.events.append((sid, etype, message))


# ---------------------------------------------------------------- scheduler --
#
# The per-session scheduler was removed in P2 and replaced by the job model
# (`app/jobs/`). Its overlap guard, backoff and spawn behaviour are now covered by
# `tests/test_jobs_scheduler.py`; keeping a second implementation here would test
# code that no longer runs.

_SCHED = {"enabled": True, "every_hours": 24}


# ---------------------------------------------------------------------------
# Outcomes / calibration edge cases
# ---------------------------------------------------------------------------


def test_parse_date_garbage_never_raises():
    assert _parse_date(None) is None
    assert _parse_date("") is None
    assert _parse_date("   ") is None
    assert _parse_date("garbage") is None
    assert _parse_date("2026-13-45") is None
    assert _parse_date(float("nan")) is None
    assert _parse_date(float("inf")) is None
    assert _parse_date(float("-inf")) is None
    assert _parse_date(10**30) is None  # absurd epoch
    assert _parse_date({}) is None


def test_parse_date_valid_inputs():
    import datetime as dt

    assert _parse_date("2026-08-25T14:30:00Z") == dt.date(2026, 8, 25)
    assert _parse_date("2026-08-25") == dt.date(2026, 8, 25)
    assert _parse_date(dt.date(2026, 8, 25)) == dt.date(2026, 8, 25)
    epoch_day = dt.datetime.fromtimestamp(0).date()
    assert _parse_date(0) == epoch_day
    assert _parse_date(1756080000.0) is not None


class _EmptyPlanStore:
    def list(self, limit=100):
        return []

    def get(self, pid):
        return None


class _NoOutcomesPlanStore:
    def list(self, limit=100):
        return [{"id": "p1", "date": "2026-08-01"}]

    def get(self, pid):
        return {"id": "p1", "date": "2026-08-01", "outcomes": [{"symbol": "SPY"}]}


class _NanPlanStore:
    def list(self, limit=100):
        return [{"id": "p1", "date": "2026-08-01"}]

    def get(self, pid):
        return {
            "id": "p1",
            "date": "2026-08-01",
            "outcomes": [
                {"symbol": "SPY", "side": "long", "realized_return_pct": float("nan")},
                {"symbol": "SPY", "side": "long", "realized_return_pct": float("inf")},
                {"symbol": "QQQ", "side": "short", "realized_return_pct": -3.0},
                {"symbol": "SPY", "side": "long", "realized_return_pct": 5.0},
            ],
        }


def _use_plan_store(monkeypatch, impl):
    monkeypatch.setattr(plan_mod, "plan_store", lambda: impl())


def test_calibration_stats_empty_store_safe_zeros(monkeypatch):
    _use_plan_store(monkeypatch, _EmptyPlanStore)
    stats = calibration_stats(symbol=None, days=120)
    assert stats["n"] == 0 and stats["hits"] == 0 and stats["misses"] == 0
    assert stats["hit_rate"] is None and stats["avg_return_pct"] is None
    assert stats["by_side"] == {}


def test_calibration_stats_zero_evaluated_outcomes(monkeypatch):
    _use_plan_store(monkeypatch, _NoOutcomesPlanStore)
    stats = calibration_stats(days=365)
    assert stats["n"] == 0 and stats["hit_rate"] is None
    assert stats["avg_return_pct"] is None and stats["by_side"] == {}


def test_calibration_stats_nan_inf_days_do_not_raise(monkeypatch):
    _use_plan_store(monkeypatch, _EmptyPlanStore)
    for bad_days in (float("nan"), float("inf"), float("-inf"), "bogus", None, [], {}):
        stats = calibration_stats(days=bad_days)  # must not raise
        assert isinstance(stats["window_days"], int)


def test_calibration_filters_nonfinite_returns(monkeypatch):
    _use_plan_store(monkeypatch, _NanPlanStore)
    stats = calibration_stats(days=365)
    # NaN/Inf returns dropped; only the finite long (+5) and short (-3) remain
    assert stats["n"] == 2
    assert stats["hits"] == 1 and stats["misses"] == 1
    assert math.isfinite(stats["avg_return_pct"])
    assert set(stats["by_side"]) == {"long", "short"}
    assert all(math.isfinite(v["avg_return_pct"]) for v in stats["by_side"].values())


def test_calibration_block_empty_is_empty_string(monkeypatch):
    from app.agent.outcomes import calibration_block

    _use_plan_store(monkeypatch, _EmptyPlanStore)
    assert calibration_block(symbols=["SPY"], days=30) == ""


# ---------------------------------------------------------------------------
# Episode JSON safety: NaN/Inf can never leak into persisted episodes
# ---------------------------------------------------------------------------


def test_episode_store_never_persists_nan_or_inf(tmp_path):
    eps = EpisodeStore(path=tmp_path / "episodes.json")
    eps.add(
        ts=1700000000.0,
        kind="debate",
        symbols=["SPY"],
        roles=[
            {"role": "bull", "claim": "c", "confidence": float("nan")},
            {"role": "bear", "claim": "d", "confidence": 7.5},
            {"role": "nerd", "claim": "e", "confidence": "high"},
        ],
        ideas=[
            {"symbol": "SPY", "side": "long", "risk_score": float("inf"), "sizing": "1%"},
        ],
    )
    # Episodes live in SQLite now: the persisted document is the ``doc`` column
    # (the ideas/roles/outcomes arrays), so that is what must be strict JSON.
    with sqlite3.connect(eps.db_path) as conn:
        raw = conn.execute("SELECT doc FROM episodes").fetchone()[0]
    assert "NaN" not in raw and "Infinity" not in raw
    data = json.loads(raw)  # strict round-trip
    by_role = {r["role"]: r for r in data["roles"]}
    assert "confidence" not in by_role["bull"]  # NaN confidence dropped entirely
    assert by_role["bear"]["confidence"] == 7.5
    assert by_role["nerd"]["confidence"] == "high"  # non-numeric kept verbatim
    idea = data["ideas"][0]
    assert "risk_score" not in idea or math.isfinite(idea["risk_score"])

