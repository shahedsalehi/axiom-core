"""Tests for the P1-1 Plan-as-Contract schema (plan_schema.py).

Covers contract parsing, ref/edge consistency and content-addressed hashing.
"""

from __future__ import annotations

import pytest

from app.agent.plan_schema import PlanSchemaError, PlanSpec, hash_plan, hash_task, topo_layers


def _task(tid, tool="backtest", **kw):
    d = {"id": tid, "tool": tool, "tool_args": {"symbol": "SPY"}}
    d.update(kw)
    return d


def _plan(tasks, title="T"):
    return PlanSpec.from_dict({"title": title, "tasks": tasks})


def test_valid_chain_parses_with_refs():
    plan = _plan([
        _task("load", produces={"kind": "json", "columns": [{"name": "return_pct"}]}),
        _task("sweep", consumes=["load"], tool_args={"base": "{{load.return_pct}}"},
              produces={"kind": "json", "columns": [{"name": "sharpe"}]}, checks=["columns"]),
    ])
    assert [t.id for t in plan.tasks] == ["load", "sweep"]
    assert plan.task("sweep").refs() == [("load", "return_pct")]
    assert [[t.id for t in layer] for layer in topo_layers(plan)] == [["load"], ["sweep"]]


def test_ref_without_consumes_edge_rejected():
    with pytest.raises(PlanSchemaError, match="consumes"):
        _plan([
            _task("load"),
            _task("sweep", tool_args={"base": "{{load.return_pct}}"}),
        ])


def test_unknown_ref_and_cycle_rejected():
    with pytest.raises(PlanSchemaError, match="[Uu]nknown task"):
        _plan([
            _task("a"),
            _task("b", consumes=["a"], tool_args={"x": "{{ghost.y}}"}),
        ])
    cyclic = _plan([
        _task("a", consumes=["b"]),
        _task("b", consumes=["a"]),
    ])
    with pytest.raises(PlanSchemaError, match="[Cc]ycle"):
        topo_layers(cyclic)
    with pytest.raises(PlanSchemaError):
        _plan([_task("a"), _task("a")])


def test_hash_stable_and_upstream_sensitive():
    plan = _plan([_task("load"), _task("sweep", consumes=["load"])])
    h1 = hash_plan(plan)
    h2 = hash_plan(plan)
    assert h1 == h2  # deterministic across reruns
    assert len(set(h1.values())) == 2
    # changing an upstream task's args changes the downstream hash too
    plan2 = _plan([
        _task("load", tool_args={"symbol": "QQQ"}),
        _task("sweep", consumes=["load"]),
    ])
    h3 = hash_plan(plan2)
    assert h3["load"] != h1["load"]
    assert h3["sweep"] != h1["sweep"]
    # explicit upstream_hashes override feeds the same path
    assert hash_task(plan.task("sweep"), {"load": "abc"}) != hash_task(plan.task("sweep"), {"load": "def"})
