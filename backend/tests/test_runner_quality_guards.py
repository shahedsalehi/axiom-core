"""Unit tests for AgentRunner premature-interim-reply guard and checklist gate."""

from __future__ import annotations

from app.agent.runner import (
    AgentRunner,
    _looks_like_interim_reply,
    _missing_report_checklist,
)
from app.agent.store import SessionStore


def test_looks_like_interim_reply():
    assert _looks_like_interim_reply(
        "AVGO is up 2.75% to $399.65. I'll validate sma_cross / rsi / macd with backtests next."
    ) is True
    assert _looks_like_interim_reply("") is False
    assert _looks_like_interim_reply("## Summary\nShort headed report.") is False
    assert _looks_like_interim_reply("x" * 650) is False


def test_missing_report_checklist_flags_and_passes():
    # Non-structured kinds skip the checklist
    assert _missing_report_checklist("chat", "ok", {}) == []
    assert _missing_report_checklist("stock", "short", {}, editorial=True) == []

    # Incomplete stock report without validation tools
    missing = _missing_report_checklist("stock", "AVGO looks stretched.", {})
    assert len(missing) == 4

    # Complete stock report with validation tool executed
    good_report = (
        "## Verdict\nBuy on pullback.\n\n"
        "**Evidence Trail for MU:**\n"
        + ("Observed quote, news catalyst, backtest Sharpe 1.2, walk-forward OOS 0.9. " * 20)
        + '\n\n## TRADE PLAN\n```json\n{"ideas": []}\n```\n'
    )
    assert _missing_report_checklist("stock", good_report, {'backtest:{"symbol":"MU"}': "ok"}) == []

    # Desk run does not require the single-ticker validation check
    assert _missing_report_checklist("desk", good_report, {}) == []


def test_runner_nudges_interim_reply_then_accepts_full_report(tmp_path, monkeypatch):
    class _Cfg:
        def provider(self):
            return "llamacpp"

        def model(self):
            return "muse-glimmer-1.5"

        def base_url(self):
            return "http://127.0.0.1:8082/v1"

        def context_window(self):
            return 250000

        def skills_enabled(self):
            return False

        def max_rounds(self):
            return 8

        def max_context_chars(self):
            return 200000

        def desk_run_max_seconds(self):
            return 0

        def desk_run_max_rounds(self):
            return 8

        def econ_report_max_tool_calls(self):
            return 10

        def critic_enabled(self):
            return False

        def debate_enabled(self):
            return False

        def risk_triad_enabled(self):
            return False

        def alpaca_auto_execute(self):
            return False

        def hitl_gates(self):
            return False

        def hitl(self):
            return False

    full_report = (
        "## Verdict\nNo trade today — waiting for cleaner risk/reward.\n\n"
        "**Evidence Trail for AVGO:**\n"
        + ("Observed close, ATR, earnings catalyst, backtest Sharpe 0.8, walk-forward OOS 0.6. " * 20)
        + '\n\n## TRADE PLAN\n```json\n{"ideas": []}\n```\n'
    )
    replies = [
        {"content": "AVGO is up 2.75%. I'll validate sma_cross / rsi / macd next.", "tool_calls": []},
        {
            "content": "",
            "tool_calls": [{"name": "strategy_catalog", "args": {}}],
        },
        {"content": full_report, "tool_calls": []},
    ]
    calls = {"n": 0}

    class _FakeClient:
        def chat(self, messages, tools):
            idx = min(calls["n"], len(replies) - 1)
            calls["n"] += 1
            return dict(replies[idx])

    import app.agent.runner as runner_mod

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: _FakeClient())
    monkeypatch.setattr(runner_mod, "critic_review", lambda *a, **kw: None, raising=False)

    store = SessionStore(db_path=tmp_path / "sess.db")
    sid = store.create({"kind": "stock", "title": "Stock Research — AVGO", "objective": "Is it a buy?"})
    runner = AgentRunner(_Cfg(), store, sid)
    # Pre-seed an executed validation tool so only interim guard triggers on turn 1
    monkeypatch.setattr(runner, "_invoke_research_tool", lambda name, args: {"ok": True, "strategies": []})
    res = runner.run()
    assert res["status"] == "done"
    assert calls["n"] >= 3
    sess = store.get(sid)
    assert "Evidence Trail for AVGO" in (sess.get("report") or "")
    assert "TRADE PLAN" in (sess.get("report") or "")


def test_runner_sources_prioritize_read_and_cap_unread(tmp_path):
    store = SessionStore(db_path=tmp_path / "src.db")
    sid = store.create({"kind": "stock", "title": "src test"})

    class _Cfg:
        def provider(self):
            return "mock"

        def preset(self):
            return {"api": "mock"}

        def model(self):
            return "mock-1"

        def max_rounds(self):
            return 4

    runner = AgentRunner(_Cfg(), store, sid)
    runner._record_sources(
        "market_news",
        {"headlines": [{"title": f"H{i}", "link": f"https://example.com/h{i}"} for i in range(25)]},
    )
    runner._record_sources("read_article", {"title": "Deep Read", "url": "https://example.com/read1"})
    runner._record_sources("market_sentiment", {"note": "VADER neutral"})

    read_uniq = list(dict.fromkeys(runner._read_sources))
    other_uniq = [s for s in dict.fromkeys(runner._sources) if s not in set(read_uniq)]
    chosen = read_uniq + other_uniq[: max(0, 12 - len(read_uniq))]
    assert len(chosen) == 12
    assert "Deep Read" in chosen[0]
    assert "VADER neutral" in chosen[1]
