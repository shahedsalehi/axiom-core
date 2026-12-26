"""Unit tests for feature #24: claim provenance — "no number without a tool call".

Covers (a) number extraction from a report, (b) sourced/unsourced
classification against fake tool results, (c) PROVENANCE block generation,
plus a runner-level end-to-end check that tool calls are captured and the
summary persisted on the run record.
"""

from __future__ import annotations

from app.agent.config import AgentConfig
from app.agent.provenance import analyze_provenance, extract_numbers, provenance_block
from app.agent.store import SessionStore


REPORT = """\
# Morning Brief

SPY broke out to $401.5 with Sharpe 1.84. Max drawdown was 12.3%,
win rate 55.0%. Walk-forward out-of-sample Sharpe 1.72; regimes
bull 22.0%, bear -4.0%.

Thesis: buy SPY at $401.5, target $412. Volatility will be roughly
7.7% next year.
"""

TOOL_CALLS = [
    {
        "tool_name": "backtest",
        "arguments": {"symbol": "SPY", "strategy": "sma_cross"},
        "result_summary": '{"metrics": {"last_price": 401.5, "sharpe": 1.84, '
        '"win_rate": 0.55, "max_drawdown": 0.123, "total_return": 0.4015}}',
        "timestamp": 100.0,
    },
    {
        "tool_name": "walk_forward",
        "arguments": {"symbol": "SPY"},
        "result_summary": '{"oos_sharpe": 1.72, "regimes": {"bull": 0.22, "bear": -0.04}}',
        "timestamp": 200.0,
    },
]


# ---------- (a) number extraction ----------


def test_extract_numbers_finds_currencies_percents_decimals():
    nums = extract_numbers(REPORT)
    tokens = [n["token"] for n in nums]
    assert "$401.5" in tokens  # currency price
    assert "12.3%" in tokens  # percentage
    assert "1.84" in tokens  # plain decimal
    assert "-4.0%" in tokens  # negative percentage
    assert all("value" in n and "line" in n and "trivial" in n for n in nums)


def test_extract_numbers_marks_dates_and_years_trivial():
    nums = extract_numbers("From 2020 to 2026 on 2024-03-01 we ran 3 trades.")
    checked = [n for n in nums]
    assert checked
    assert all(n["trivial"] for n in checked)  # years, date parts, small count


# ---------- (b) sourced / unsourced classification ----------


def test_classification_sourced_vs_unsourced():
    prov = analyze_provenance(REPORT, TOOL_CALLS, model="qwen3-20b")
    # 401.5 (verbatim), 1.84, 12.3%, 55.0%, 1.72, 22.0%, -4.0% all trace
    assert prov["sourced"] >= 7
    # 7.7% and $412 are invented — not in any tool result
    assert prov["unsourced"] >= 2
    joined = "; ".join(prov["unsourced_examples"])
    assert "7.7%" in joined
    assert "412" in joined
    assert prov["model"] == "qwen3-20b"
    assert prov["report_ts"]
    assert prov["total_numbers"] == prov["sourced"] + prov["unsourced"]


def test_classification_percentage_fraction_crosscheck():
    # report says 31.78%, tool result carried 0.3178
    calls = [{"tool_name": "backtest", "arguments": {}, "result_summary": '{"return": 0.3178}'}]
    prov = analyze_provenance("Total return was 31.78% and that's all.", calls, model="m")
    assert prov["total_numbers"] == 1
    assert prov["sourced"] == 1
    assert prov["unsourced"] == 0


def test_classification_within_one_percent_counts_as_sourced():
    # 401.9 is within ±1% of the tool price 401.5 -> sourced (fuzzy match)
    calls = [{"tool_name": "backtest", "arguments": {}, "result_summary": '{"last_price": 401.5}'}]
    prov = analyze_provenance("SPY last closed near $401.9.", calls, model="m")
    assert prov["sourced"] == 1
    assert prov["unsourced"] == 0


def test_classification_exempts_dates_and_small_counts():
    calls = [{"tool_name": "backtest", "arguments": {}, "result_summary": '{"sharpe": 0.5}'}]
    prov = analyze_provenance(
        "From 2020 to 2026 the strategy traded 3 times; sharpe 0.50.", calls, model="m"
    )
    assert prov["total_numbers"] == 1  # only the sharpe is a real claim
    assert prov["sourced"] == 1
    assert prov["unsourced"] == 0


def test_empty_report_skips_gracefully():
    prov = analyze_provenance("", [], model="m")
    assert prov["total_numbers"] == 0
    assert prov["sourced"] == 0
    assert provenance_block(prov) == ""


# ---------- (c) provenance block generation ----------


def test_provenance_block_text():
    prov = analyze_provenance(REPORT, TOOL_CALLS, model="qwen3-20b")
    block = provenance_block(prov)
    assert block.startswith("Provenance:")
    assert "numbers" in block
    assert "sourced" in block
    assert "unsourced" in block
    assert "Model: qwen3-20b" in block
    assert block.count("numbers") == 1  # single one-line block


def test_provenance_block_all_sourced():
    calls = [{"tool_name": "backtest", "arguments": {}, "result_summary": '{"sharpe": 0.5}'}]
    prov = analyze_provenance("Sharpe 0.50.", calls, model="m")
    block = provenance_block(prov)
    assert block == "Provenance: 1 numbers, all sourced. Model: m."


# ---------- runner end-to-end (capture + persist) ----------


def test_runner_captures_tool_calls_and_provenance(monkeypatch, tmp_path):
    """End-to-end: a run that makes a tool call then writes a report must
    persist tool_calls + provenance on the session and append the block to the
    stored report."""
    from app.agent.experiments import ExperimentStore
    from app.agent.knowledge import KnowledgeStore
    from app.agent.plan import PlanStore
    import app.agent.runner as runner_mod

    class FakeChat:
        api = "mock"

        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                return {
                    "tool_calls": [
                        {"name": "backtest", "args": {"symbol": "SPY", "strategy": "sma_cross"}}
                    ]
                }
            return {
                "report": "SPY returned $401.5 with Sharpe 1.84. Invented volatility 7.7%."
            }

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: FakeChat())
    monkeypatch.setattr(
        runner_mod,
        "invoke_tool",
        lambda name, args: {"metrics": {"sharpe": 1.84, "total_return": 0.4015}},
    )
    monkeypatch.setattr(
        "app.agent.experiments.experiment_store",
        lambda: ExperimentStore(path=tmp_path / "experiments.json"),
    )
    monkeypatch.setattr("app.agent.plan.plan_store", lambda: PlanStore(root=tmp_path / "plans"))
    monkeypatch.setattr(
        "app.agent.knowledge.knowledge_store",
        lambda: KnowledgeStore(path=tmp_path / "learnings.json"),
    )

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Morning Brief", "objective": "o", "kind": "morning"})
    res = runner_mod.run_agent(cfg, store, sid)
    assert res["status"] == "done"

    d = store.get(sid)
    calls = d.get("tool_calls")
    assert calls and len(calls) == 1
    assert calls[0]["tool_name"] == "backtest"
    assert calls[0]["result_summary"]
    assert calls[0]["timestamp"]

    prov = d.get("provenance")
    assert prov and prov["total_numbers"] == 3  # 401.5, 1.84, 7.7%
    assert prov["sourced"] == 1  # only sharpe traces to the tool result
    assert prov["unsourced"] == 2
    # the PROVENANCE block is appended to the stored/published report
    assert "Provenance:" in d["report"]
    assert "Model:" in d["report"]
