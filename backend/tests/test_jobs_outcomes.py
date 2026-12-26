"""Scheduled outcome settlement: the loop that used to be manual.

The endpoint existed and nothing called it, so lessons were written only when someone opened
a plan. This job is the automatic half; the tests pin that it uses one settlement path and
that one bad plan does not stop the batch.
"""

from __future__ import annotations

import pytest

from app.agent import outcomes
from app.jobs import runner as job_runner


def test_settle_plan_attaches_lessons_and_persists(monkeypatch):
    monkeypatch.setattr(
        outcomes,
        "evaluate_plan_outcomes",
        lambda plan_id, min_age_days=3, **kwargs: {
            "plan_id": plan_id,
            "evaluated": 1,
            "outcomes": [{"symbol": "SPY", "side": "long", "entry": 100.0, "idea": {"symbol": "SPY"}}],
        },
    )
    monkeypatch.setattr(outcomes, "reflect_on_outcome", lambda idea, out: "stop was inside one ATR")

    saved = {}

    class _Store:
        def update(self, plan_id, **fields):
            saved.update({"plan_id": plan_id, **fields})

    monkeypatch.setattr("app.agent.plan.plan_store", lambda: _Store())
    result = outcomes.settle_plan("p1")
    assert result["lessons"] == 1
    assert result["outcomes"][0]["lesson"] == "stop was inside one ATR"
    assert saved["plan_id"] == "p1"
    assert saved["outcomes"][0]["reflection"] == "stop was inside one ATR"


def test_a_failed_reflection_keeps_the_outcome(monkeypatch):
    monkeypatch.setattr(
        outcomes,
        "evaluate_plan_outcomes",
        lambda plan_id, min_age_days=3, **kwargs: {
            "plan_id": plan_id,
            "evaluated": 1,
            "outcomes": [{"symbol": "SPY", "side": "long", "entry": 100.0}],
        },
    )

    def _boom(idea, out):
        raise RuntimeError("model down")

    monkeypatch.setattr(outcomes, "reflect_on_outcome", _boom)
    result = outcomes.settle_plan("p1")
    assert result["evaluated"] == 1
    assert result["lessons"] == 0
    assert result["outcomes"][0]["symbol"] == "SPY"


def test_the_outcomes_job_settles_recent_plans(monkeypatch):
    monkeypatch.setattr(
        "app.agent.plan.plan_store",
        lambda: type("S", (), {"list": lambda self, limit=25: [{"id": "p1"}, {"id": "p2"}]})(),
    )
    monkeypatch.setattr(
        "app.agent.outcomes.settle_plan",
        lambda plan_id, min_age_days=3, **kwargs: {"evaluated": 2},
    )
    out = job_runner.run_job(
        {"id": "j1", "job_kind": "outcomes", "payload": {"min_age_days": 3}}, "r1"
    )
    assert out["status"] == "ok"
    assert "settled 2 plan(s), 4 idea(s)" in out["note"]


def test_a_bad_plan_does_not_stop_the_batch(monkeypatch):
    monkeypatch.setattr(
        "app.agent.plan.plan_store",
        lambda: type("S", (), {"list": lambda self, limit=25: [{"id": "bad"}, {"id": "good"}]})(),
    )

    def _settle(plan_id, min_age_days=3):
        if plan_id == "bad":
            raise RuntimeError("corrupt plan")
        return {"evaluated": 1}

    monkeypatch.setattr("app.agent.outcomes.settle_plan", _settle)
    out = job_runner.run_job({"id": "j1", "job_kind": "outcomes", "payload": {}}, "r1")
    assert out["status"] == "ok"
    assert "1 failed" in out["note"]


def test_the_kind_is_accepted_by_the_job_schema():
    from app.jobs.schemas import JOB_KINDS, JobSpec

    assert "outcomes" in JOB_KINDS
    spec = JobSpec(name="settle", job_kind="outcomes", schedule_kind="cron",
                   schedule_expr="0 6 * * *", payload={"min_age_days": 3})
    assert spec.as_dict()["job_kind"] == "outcomes"


@pytest.mark.parametrize("kind", ["report", "skill", "plan", "command", "outcomes"])
def test_every_declared_kind_has_a_runner_branch(kind):
    """A kind in the schema with no branch would fail at 06:00, not at write time."""
    import inspect

    source = inspect.getsource(job_runner.run_job)
    assert f'kind == "{kind}"' in source
