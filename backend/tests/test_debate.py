"""Unit tests for the TradingAgents-style bull/bear debate module."""

from __future__ import annotations

import json

from app.agent.debate import _digest_steps, _parse_json_object, run_debate


class _MockLike:
    api = "mock"


class _ScriptedClient:
    """Fake LLM client: routes by system prompt text, records every call."""

    api = "gemini"

    def __init__(self, manager_continue: bool = True):
        self.manager_continue = manager_continue
        self.calls: list[list[dict]] = []

    def chat(self, messages, tools):
        self.calls.append(messages)
        system = messages[0]["content"].lower()
        if "research manager" in system:
            raw = json.dumps(
                {
                    "summary": "Bull cites the 0.88 backtest Sharpe; bear flags walk-forward decay.",
                    "stance": "bullish",
                    "strongest_bull": "GLD sma_cross Sharpe 0.88 with a 61% win rate.",
                    "strongest_bear": "OOS Sharpe collapses to 0.12.",
                    "confidence_delta": 0.35,
                    "continue": self.manager_continue,
                }
            )
        elif "bull researcher" in system:
            raw = '{"arguments": ["momentum intact"], "key_evidence": ["backtest sharpe 0.88"], "confidence": 8}'
        else:
            raw = '{"arguments": ["overfit risk"], "key_evidence": ["oos sharpe 0.12"], "confidence": 6}'
        return {"raw": raw}


# ---------- documented shape ----------


def test_mock_debate_documented_shape():
    r = run_debate(_MockLike(), "report", {"objective": "x"}, [])
    for key in (
        "rounds",
        "bull",
        "bear",
        "synthesis",
        "stance",
        "strongest_bull",
        "strongest_bear",
        "confidence_delta",
    ):
        assert key in r, key
    assert r["rounds"] == 2
    assert len(r["bull"]) == 2 and len(r["bear"]) == 2
    for turn in r["bull"] + r["bear"]:
        assert set(turn) == {"arguments", "key_evidence", "confidence"}
    assert r["stance"] in ("bullish", "bearish", "mixed")
    assert -1.0 <= r["confidence_delta"] <= 1.0
    json.dumps(r, default=str)  # JSON-safe


def test_scripted_debate_shape_and_convergence_injection():
    c = _ScriptedClient()
    plan = [{"symbol": "GLD", "side": "long", "entry": 240, "stop": 232, "target": 255}]
    r = run_debate(
        c,
        "# Report\nGLD sharpe 0.88",
        {"title": "Gold"},
        [{"tool": "backtest", "args": {"symbol": "GLD"}, "ok": True}],
        trade_plan=plan,
        rounds=2,
    )
    assert "error" not in r
    assert r["rounds"] == 2
    assert len(r["bull"]) == 2 and len(r["bear"]) == 2
    assert r["stance"] == "bullish"
    assert abs(r["confidence_delta"] - 0.35) < 1e-9
    assert "GLD" in r["strongest_bull"]
    # call order per round: bull, bear, manager -> round-2 personas are calls 3/4
    bull_r2_user = c.calls[3][1]["content"]
    bear_r2_user = c.calls[4][1]["content"]
    assert "Previous round" in bull_r2_user
    assert "walk-forward decay" in bull_r2_user  # round-1 manager summary carried forward
    assert "Previous round" in bear_r2_user
    # evidence reaches every persona: report excerpt + compact plan + step digest
    first_user = c.calls[0][1]["content"]
    assert "sharpe 0.88" in first_user
    assert '"symbol": "GLD"' in first_user
    assert "backtest(" in first_user


# ---------- JSON parsing ----------


def test_parse_json_prose_wrapped_with_nested_braces_in_strings():
    raw = (
        'Sure!\n{"arguments": ["price broke {resistance} and \\"held\\""], '
        '"key_evidence": [], "confidence": 7}\nHope that helps.'
    )
    obj = _parse_json_object(raw)
    assert obj is not None
    assert obj["arguments"] == ['price broke {resistance} and "held"']
    assert obj["confidence"] == 7


def test_parse_json_rejects_trailing_commas():
    assert _parse_json_object('{"arguments": ["a",], "confidence": 5,}') is None


def test_parse_json_no_json_at_all():
    assert _parse_json_object("just prose, no object") is None
    assert _parse_json_object("") is None


# ---------- evidence digest ----------


def test_digest_steps_truncates_args_and_caps_count():
    steps = [
        {"tool": f"tool_{i}", "args": {"symbol": "X" * 500, "i": i}, "ok": True, "duration_s": 0.5}
        for i in range(20)
    ]
    out = _digest_steps(steps)
    lines = out.splitlines()
    assert len(lines) == 14  # capped to the LAST 14 steps
    assert "tool_6" in lines[0] and "tool_19" in lines[-1]
    assert all(len(ln) < 300 for ln in lines)  # long args truncated to 240 chars
    assert "-> OK" in lines[-1]
    assert "-> ERR" in _digest_steps([{"tool": "bt", "args": {}, "ok": False}])


# ---------- early stop ----------


def test_manager_continue_false_stops_after_round_one():
    c = _ScriptedClient(manager_continue=False)
    r = run_debate(
        c,
        "report",
        {"objective": "x"},
        [{"tool": "backtest", "args": {"symbol": "GLD"}, "ok": True}],
        rounds=2,
    )
    assert r["rounds"] == 1
    assert len(r["bull"]) == 1 and len(r["bear"]) == 1
    assert len(c.calls) == 3  # bull + bear + manager, then stop
    assert "error" not in r


# ---------- episodes (track record) ----------


def test_episodes_injected_into_both_personas_only():
    c = _ScriptedClient(manager_continue=False)
    eps = "Last week the bull was wrong on NVDA; the bear called the fade."
    r = run_debate(c, "report", {"objective": "x"}, [], rounds=1, episodes=eps)
    assert r["rounds"] == 1
    for idx in (0, 1):  # bull + bear user prompts
        content = c.calls[idx][1]["content"]
        assert "## Your track record so far" in content
        assert "NVDA" in content
    assert "track record" not in c.calls[2][1]["content"]  # manager stays clean


# ---------- failure handling ----------


def test_total_failure_returns_error_never_raises():
    class _Boom:
        api = ""

        def chat(self, messages, tools):
            raise RuntimeError("provider down")

    r = run_debate(_Boom(), "report", {}, [])
    assert r["rounds"] == 0
    assert "error" in r
