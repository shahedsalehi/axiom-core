"""Session cadence columns (``last_run_at``), reproducibility stamps, and replay modes.

Historical note: these columns existed for the per-session scheduler, which kept "when did
this last run" in memory only — so every restart made every scheduled brief look overdue
(``now - 0`` is always greater than the interval) and re-ran it immediately. That scheduler
was replaced by the job model in P2 (see ``tests/test_jobs_scheduler.py``); the columns
remain because a job's ``skill`` run is still a session and the Research page shows when it
last ran.
"""

from __future__ import annotations

import pytest

from app.agent.store import SessionStore


@pytest.fixture
def store(tmp_path):
    return SessionStore(root=tmp_path / "sessions")


# ------------------------------------------------- the v12 session columns --


def test_last_run_at_round_trips(store):
    sid = store.create({"title": "sched", "objective": "x"})
    assert store.last_run_at(sid) == 0.0  # never run

    store.touch_run(sid, provider="mock", at=1_700_000_000.0)
    assert store.last_run_at(sid) == 1_700_000_000.0
    # ...and it survives a reload of the document, not just the column
    doc = store.get(sid)
    assert doc["last_run_at"] == 1_700_000_000.0
    assert doc["last_run_provider"] == "mock"


def test_last_run_map_bulk_reads_only_ran_sessions(store):
    a = store.create({"title": "a", "objective": "x"})
    b = store.create({"title": "b", "objective": "x"})
    store.create({"title": "never ran", "objective": "x"})
    store.touch_run(a, at=100.0)
    store.touch_run(b, at=200.0)

    mapping = store.last_run_map()
    assert mapping == {a: 100.0, b: 200.0}


def test_provenance_stamp_round_trips(store):
    sid = store.create({"title": "prov", "objective": "x"})
    store.stamp_provenance(
        sid, app_version="1.1.0", git_sha="abc1234", prompt_bundle="deadbeefcafe0001"
    )
    doc = store.get(sid)
    assert doc["app_version"] == "1.1.0"
    assert doc["git_sha"] == "abc1234"
    assert doc["prompt_bundle"] == "deadbeefcafe0001"


def test_a_blank_provenance_stamp_changes_nothing(store):
    """A caller with nothing to say must not clear a previous stamp."""
    sid = store.create({"title": "prov", "objective": "x"})
    store.stamp_provenance(sid, app_version="1.0.0", git_sha="aaa")
    store.stamp_provenance(sid)  # all blank
    doc = store.get(sid)
    assert doc["app_version"] == "1.0.0"
    assert doc["git_sha"] == "aaa"


def test_provenance_stamp_does_not_clobber_a_concurrent_report(store):
    """The stamp writes targeted columns, so it cannot race a report update."""
    sid = store.create({"title": "prov", "objective": "x"})
    store.update(sid, report="the report")
    store.stamp_provenance(sid, app_version="1.1.0")
    doc = store.get(sid)
    assert doc["report"] == "the report"
    assert doc["app_version"] == "1.1.0"


def test_touch_run_leaves_the_status_alone(store):
    """Recording that a run started is not the same as changing its state."""
    sid = store.create({"title": "s", "objective": "x"})
    store.set_status(sid, "done")
    store.touch_run(sid, provider="openai")
    assert store.get(sid)["status"] == "done"


# ------------------------------------------------------------- the scheduler --
#
# The per-session scheduler that lived here (`app/agent/scheduler.py`, re-running a
# session every `every_hours`) was **removed in P2**: it could not express "7am on
# weekdays", had no run history, and kept its error streak in memory. Its behaviour is
# now covered by `tests/test_jobs_scheduler.py` against the job model (due/not-due,
# persisted across restart, backoff, missed windows), and the legacy `every_hours`
# field is imported once by `app/jobs/legacy.py`.
#
# `touch_run`/`last_run_at` remain part of the session store because a job's `skill`
# run is still a session and the Research page reads when it last ran.


# ---------------------------------------------- the legacy replay mode switch --


def test_replay_standard_mode_truncates_long_entries(store, monkeypatch):
    """The historical behaviour: cap each entry so the document stays manageable."""
    monkeypatch.setenv("AXIOM_REPLAY_MODE", "standard")
    sid = store.create({"title": "replay", "objective": "x"})
    store.set_replay(sid, [{"role": "tool", "content": "x" * 5000}])
    replay = store.get(sid)["replay"]
    assert len(replay) == 1
    assert replay[0]["content"].endswith("...[truncated]")
    assert len(replay[0]["content"]) < 1300


def test_replay_full_mode_keeps_every_character(store, monkeypatch):
    """`full` is the opt-in for maximum fidelity in the document."""
    monkeypatch.setenv("AXIOM_REPLAY_MODE", "full")
    sid = store.create({"title": "replay", "objective": "x"})
    body = "y" * 5000
    store.set_replay(sid, [{"role": "tool", "content": body}])
    replay = store.get(sid)["replay"]
    assert replay[0]["content"] == body
    assert "truncated" not in replay[0]["content"]


def test_replay_off_mode_writes_nothing_and_keeps_the_old_copy(store, monkeypatch):
    """`off` removes the most expensive per-turn write without losing the record:
    the audit ledger holds the authoritative conversation."""
    sid = store.create({"title": "replay", "objective": "x"})
    monkeypatch.setenv("AXIOM_REPLAY_MODE", "standard")
    store.set_replay(sid, [{"role": "user", "content": "first"}])
    assert store.get(sid)["replay"][0]["content"] == "first"

    monkeypatch.setenv("AXIOM_REPLAY_MODE", "off")
    store.set_replay(sid, [{"role": "user", "content": "second"}])
    # untouched — the previous copy survives rather than being blanked
    assert store.get(sid)["replay"][0]["content"] == "first"


def test_an_unknown_replay_mode_falls_back_to_standard(store, monkeypatch):
    """A typo in an env var must not silently disable the replay entirely."""
    monkeypatch.setenv("AXIOM_REPLAY_MODE", "banana")
    sid = store.create({"title": "replay", "objective": "x"})
    store.set_replay(sid, [{"role": "tool", "content": "z" * 5000}])
    assert store.get(sid)["replay"][0]["content"].endswith("...[truncated]")


def test_set_replay_accepts_an_explicit_mode_over_the_env(store, monkeypatch):
    monkeypatch.setenv("AXIOM_REPLAY_MODE", "off")
    sid = store.create({"title": "replay", "objective": "x"})
    store.set_replay(sid, [{"role": "user", "content": "explicit"}], mode="standard")
    assert store.get(sid)["replay"][0]["content"] == "explicit"
