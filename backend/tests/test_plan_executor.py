"""Tests for the P1-1 DAG executor (plan_executor.py).

Covers ref expansion, layer-parallel execution, sibling survival
(fail -> partial, never half-lost), shared-cache dedup, SessionStore
append_step parity and hash determinism across reruns.
"""

from __future__ import annotations

import pytest

import app.agent.tools as tools_mod
from app.agent.plan_executor import DagStore, evidence_coverage, execute_plan, expand_refs
from app.agent.plan_schema import PlanSpec


@pytest.fixture
def stub_tools(monkeypatch):
    """Deterministic stub tool surface: records calls, serves canned results."""
    calls: list[tuple[str, dict]] = []

    def _fake(name, args):
        calls.append((name, dict(args or {})))
        if name == "backtest":
            return {"symbol": args.get("symbol", "SPY"), "strategy": "sma_cross",
                    "return_pct": 5.0, "sharpe": 1.2, "max_drawdown_pct": -3.0}
        if name == "parameter_sweep":
            return {"symbol": args.get("symbol", "SPY"), "best": {"fast": 10}, "return_pct": 6.0}
        if name == "walk_forward":
            return {"oos_return_pct": 4.0,
                    "rows": [{"date": "2024-01-01"}, {"date": "2024-02-01"}]}
        if name == "boom":
            raise RuntimeError("kaboom")
        raise ValueError(f"Unknown tool '{name}'.")

    monkeypatch.setattr(tools_mod, "invoke_tool", _fake)
    return calls


def _plan(tasks):
    return PlanSpec.from_dict({"title": "T", "tasks": tasks})


def test_dag_plans_and_runs_are_owner_scoped(tmp_path):
    store = DagStore(root=tmp_path / "dag", db_path=tmp_path / "dag.db")
    task = [{"id": "a", "tool": "backtest", "tool_args": {"symbol": "SPY"}}]
    alice = store.save_plan(_plan(task), owner="alice")
    store.save_plan(_plan(task), owner="bob")

    assert store.get_plan(alice["plan_id"])["owner_user"] == "alice"
    store.save_run(
        {"run_id": "r1", "plan_id": alice["plan_id"], "title": "T", "status": "done",
         "artifacts": {}, "hashes": {}, "owner_user": "alice"}
    )
    store.save_run(
        {"run_id": "r2", "plan_id": "other", "title": "T2", "status": "done",
         "artifacts": {}, "hashes": {}, "owner_user": "bob"}
    )
    assert [r["run_id"] for r in store.list_runs(scope="alice")] == ["r1"]
    assert {r["run_id"] for r in store.list_runs()} == {"r1", "r2"}


def test_expand_refs_resolves_task_outputs():
    outputs = {"a": {"return_pct": 5.0, "nested": {"x": [1, 2]}}}
    assert expand_refs({"v": "{{a.return_pct}}"}, outputs) == {"v": 5.0}
    assert expand_refs("r={{a.nested.x}}!", outputs) == "r=[1, 2]!"
    assert expand_refs({"v": "{{missing.y}}"}, outputs) == {"v": None}


def test_layers_run_in_order_with_shared_dedup(stub_tools):
    plan = _plan([
        {"id": "a", "tool": "backtest", "tool_args": {"symbol": "SPY"},
         "produces": {"kind": "json", "columns": []}, "checks": []},
        {"id": "b", "tool": "backtest", "tool_args": {"symbol": "SPY"},
         "produces": {"kind": "json", "columns": []}, "checks": []},
        {"id": "s", "tool": "parameter_sweep", "tool_args": {"symbol": "SPY", "base": "{{a.return_pct}}"},
         "consumes": ["a"], "produces": {"kind": "json", "columns": []}, "checks": []},
    ])
    out = execute_plan(plan, dagstore=DagStore())
    assert out["status"] == "done"
    assert all(v["status"] in ("ok", "cached") for v in out["artifacts"].values())
    # identical (tool, args) computed once per run (panel-style dedup)
    assert sum(1 for name, _ in stub_tools if name == "backtest") == 1
    assert any(v["status"] == "cached" for v in out["artifacts"].values())
    # downstream saw the upstream value through the ref
    sweep_args = [a for n, a in stub_tools if n == "parameter_sweep"][0]
    assert sweep_args["base"] == 5.0


def test_sibling_survives_and_columns_violation_gives_partial(stub_tools, tmp_path):
    plan = _plan([
        {"id": "good", "tool": "backtest", "tool_args": {"symbol": "SPY"},
         "produces": {"kind": "json", "columns": []}, "checks": []},
        {"id": "bad", "tool": "boom", "tool_args": {},
         "produces": {"kind": "json", "columns": []}, "checks": []},
        {"id": "picky", "tool": "backtest", "tool_args": {"symbol": "QQQ"},
         "consumes": ["good"],
         "produces": {"kind": "json", "columns": [{"name": "nope_missing"}]},
         "checks": ["columns"]},
        {"id": "child_of_bad", "tool": "backtest", "tool_args": {"symbol": "GLD"},
         "consumes": ["bad"], "produces": {"kind": "json", "columns": []}, "checks": []},
    ])
    out = execute_plan(plan, artifacts_root=tmp_path / "art", dagstore=DagStore())
    arts = out["artifacts"]
    assert out["status"] == "partial"  # columns-violation -> partial
    assert arts["good"]["status"] == "ok"  # sibling survives the crash
    assert arts["bad"]["status"] == "fail"
    assert arts["picky"]["status"] == "fail"  # validator rejection recorded
    assert "missing contracted" in " ".join(arts["picky"]["errors"])
    assert arts["child_of_bad"]["status"] == "fail"  # dependent skipped, tool not invoked
    assert not any(n == "backtest" and a.get("symbol") == "GLD" for n, a in stub_tools)
    # artifacts persisted for the tasks that ran
    assert (tmp_path / "art" / out["run_id"] / "good.json").exists()


def test_determinism_same_plan_same_hashes(stub_tools):
    plan = _plan([
        {"id": "a", "tool": "backtest", "tool_args": {"symbol": "SPY"},
         "produces": {"kind": "json", "columns": []}, "checks": []},
        {"id": "s", "tool": "parameter_sweep", "tool_args": {"symbol": "SPY"},
         "consumes": ["a"], "produces": {"kind": "json", "columns": []}, "checks": []},
    ])
    first = execute_plan(plan, dagstore=DagStore())
    second = execute_plan(plan, dagstore=DagStore())
    assert first["hashes"] == second["hashes"]
    assert set(first["hashes"]) == {"a", "s"}
    assert len({h for h in first["hashes"].values()}) == 2


def test_append_step_parity_and_evidence_coverage(stub_tools):
    from app.agent.store import SessionStore

    import app.agent.plan_executor as ex_mod

    plan = _plan([
        {"id": "a", "tool": "backtest", "tool_args": {"symbol": "SPY"},
         "produces": {"kind": "json", "columns": []}, "checks": []},
    ])
    store = SessionStore(root=ex_mod.DEFAULT_ARTIFACTS_ROOT.parent / "sessions-test")
    sid = store.create({"title": "dag parity"})
    out = execute_plan(plan, store=store, session_id=sid, dagstore=DagStore())
    steps = store.get(sid)["steps"]
    assert len(steps) == 1 and steps[0]["tool"] == "backtest" and steps[0]["ok"] is True
    cov = evidence_coverage(out["trade_plan"], list(out["artifacts"].values()), out["report"])
    assert cov["n_ideas"] >= 1 and cov["coverage_pct"] == 100.0
    assert "TRADE PLAN" in out["report"] and "`a`" in out["report"]
    # uncovered idea shape: symbol-less ideas are flagged, not hidden
    cov2 = evidence_coverage([{"symbol": ""}], [], "")
    assert cov2["coverage_pct"] == 0.0 and cov2["uncovered"] == ["idea-1"]
