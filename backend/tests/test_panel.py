"""Unit + integration tests for the multi-model panel (feature #4)."""

from __future__ import annotations

from app.agent.config import MemberConfig
from app.agent.panel import (
    PanelStore,
    _template_report,
    extract_verdict,
    run_panel,
    synthesize,
)
from app.agent.store import SessionStore


def _member(label, bias, ideas, conviction=None):
    return {
        "label": label,
        "provider": "mock",
        "model": "mock-1",
        "role": "researcher",
        "report": "## Mock report\n\n## VERDICT\nbias: {}\nconviction: {}".format(
            bias, conviction if conviction is not None else 0.5
        ),
        "trade_plan": ideas,
        "verdict": {"bias": bias, "conviction": conviction},
    }


def test_extract_verdict():
    assert extract_verdict("## VERDICT\nbias: bull\nconviction: 0.85") == {"bias": "bull", "conviction": 0.85}
    assert extract_verdict("bias= bear")["bias"] == "bear"
    assert extract_verdict("no verdict here")["bias"] is None
    assert extract_verdict("") == {"bias": None, "conviction": None}


def test_synthesize_consensus_and_conflict():
    m1 = _member("Qwen", "bull", [{"symbol": "GLD", "side": "LONG", "entry": 240, "stop": 235, "target": 252}])
    m2 = _member("Gemini", "bull", [{"symbol": "GLD", "side": "LONG", "entry": 241, "stop": 234, "target": 250}])
    m3 = _member("Claude", "bear", [{"symbol": "GLD", "side": "SHORT", "entry": 240, "stop": 248}])
    stats = synthesize([m1, m2, m3])
    # GLD is a conflict: LONG vs SHORT -> not a consensus idea
    assert stats["n_members"] == 3
    assert stats["quorum"] == 2
    assert stats["conflicts"] and stats["conflicts"][0]["symbol"] == "GLD"
    assert stats["consensus_trade_plan"] == []
    assert stats["verdict_counts"] == {"bull": 2, "bear": 1, "neutral": 0}
    assert stats["agreement_score"] == round(2 / 3, 3)
    assert stats["disagreement"] is True


def test_synthesize_quorum():
    m1 = _member("A", "bull", [{"symbol": "GLD", "side": "LONG", "entry": 240, "confidence": 0.7}])
    m2 = _member("B", "bull", [{"symbol": "GLD", "side": "LONG", "entry": 250, "confidence": 0.6}])
    m3 = _member("C", "neutral", [{"symbol": "QQQ", "side": "LONG", "entry": 500}])
    stats = synthesize([m1, m2, m3])
    # GLD supported by 2/3 -> quorum, consensus=2; QQQ by 1/3 -> not
    assert len(stats["consensus_trade_plan"]) == 1
    idea = stats["consensus_trade_plan"][0]
    assert idea["symbol"] == "GLD" and idea["side"] == "LONG"
    assert idea["consensus"] == 2 and idea["consensus_n"] == 3
    assert idea["entry"] == 245  # median of [240, 250]
    assert len(stats["other_ideas"]) == 1


def test_panel_store_redacts_keys(tmp_path):
    store = PanelStore(tmp_path / "panels.json")
    saved = store.save(
        {
            "name": "triple",
            "mode": "consensus",
            "members": [
                {"provider": "lmstudio", "model": "qwen", "api_key": "secret-1", "role": "bull"},
                {"provider": "gemini", "model": "gemini-2.0-flash", "api_key": "secret-2"},
                {"provider": "anthropic", "model": "claude", "api_key": "secret-3"},
            ],
        }
    )
    assert saved["members"][0]["api_key"] == ""  # redacted
    listed = store.list()
    assert listed[0]["name"] == "triple"
    for m in listed[0]["members"]:
        assert m.get("api_key") == ""
    assert store.get("triple")["members"][1]["model"] == "gemini-2.0-flash"
    assert store.delete("triple") is True
    assert store.delete("triple") is False


def test_member_config_resolution(monkeypatch):
    c = MemberConfig(provider="mock", model="")
    assert c.provider() == "mock"
    # explicit key wins over env
    c2 = MemberConfig(provider="gemini", model="gemini-2.0-flash", api_key="explicit")
    assert c2.api_key() == "explicit"
    monkeypatch.setenv("GEMINI_API_KEY", "from-env")
    c3 = MemberConfig(provider="gemini", model="gemini-2.0-flash")
    assert c3.api_key() == "from-env"
    # local provider never uses a key
    c4 = MemberConfig(provider="lmstudio", model="qwen")
    assert c4.api_key() == ""


def test_validate_panel_members(monkeypatch):
    """Local members: placeholder/blank models auto-fill from the server,
    unknown models raise a clear ValueError, short-form ids are accepted."""
    import pytest

    from app.agent.panel import validate_panel_members

    monkeypatch.setattr(
        "app.agent.panel.fetch_local_models",
        lambda base_url, timeout=4.0: ["google/gemma-4-12b-qat", "qwen/qwen3.6-27b"],
    )

    filled = validate_panel_members(
        [
            {"provider": "lmstudio", "model": "local-model", "label": "A"},
            {"provider": "lmstudio", "model": "", "label": "B"},
            {"provider": "mock", "label": "C"},
        ]
    )
    assert filled[0]["model"] == "google/gemma-4-12b-qat"
    assert filled[1]["model"] == "google/gemma-4-12b-qat"
    assert filled[2].get("model") is None  # mock untouched

    ok = validate_panel_members([{"provider": "lmstudio", "model": "qwen3.6-27b", "label": "Q"}])
    assert ok[0]["model"] == "qwen3.6-27b"  # lenient match

    with pytest.raises(ValueError):
        validate_panel_members([{"provider": "lmstudio", "model": "not-a-model", "label": "X"}])

    monkeypatch.setattr("app.agent.panel.fetch_local_models", lambda base_url, timeout=4.0: [])
    with pytest.raises(ValueError):
        validate_panel_members([{"provider": "lmstudio", "model": "local-model", "label": "Y"}])


def test_runner_shared_cache_reuse(tmp_path):
    """A second panelist should reuse evidence another panelist computed."""
    import json

    from app.agent.config import MemberConfig
    from app.agent.runner import run_agent

    store = SessionStore(tmp_path / "sessions")
    shared: dict[str, str] = {}
    producers: dict[str, str] = {}
    sig = json.dumps({"name": "available_symbols", "args": {}}, sort_keys=True, default=str)
    shared[sig] = '{"cached": true}'
    producers[sig] = "Qwen"

    sid = store.create({"title": "member", "objective": "test", "symbols": [], "strategies": [], "context": ""})
    member_cfg = MemberConfig(provider="mock", model="", max_rounds=8)
    res = run_agent(member_cfg, store, sid, shared_cache=shared, shared_label="Gemini", shared_producers=producers)
    assert res["status"] == "done"
    steps = store.get(sid)["steps"]
    assert steps[0]["shared_from"] == "Qwen"  # reused, not recomputed


def test_panel_run_full_mock(tmp_path):
    """End-to-end: 3 mock members research in parallel, moderator synthesizes."""
    store = SessionStore(tmp_path / "sessions")
    brief = {
        "title": "Gold thesis",
        "objective": "Is gold a buy?",
        "symbols": ["GLD"],
        "strategies": ["sma_cross", "rsi"],
        "context": "",
        "kind": "panel",
        "schedule": {"enabled": False},
    }
    sid = store.create(brief)
    store.update(
        sid,
        panel={
            "mode": "auto",
            "max_rounds": 8,
            "members": [
                {"provider": "mock", "model": "mock-1", "label": "M1"},
                {"provider": "mock", "model": "mock-1", "label": "M2"},
                {"provider": "mock", "model": "mock-1", "label": "M3"},
            ],
        },
    )
    result = run_panel(store, sid)
    assert result["status"] == "done"

    parent = store.get(sid)
    assert parent["status"] == "done"
    assert parent["kind"] == "panel"
    assert parent["report"]  # moderator/template report
    assert "Panel consensus" in parent["report"]

    # three child member sessions, tagged
    children = [s for s in store.list() if s["kind"] == "panel_member"]
    assert len(children) == 3
    for c in children:
        assert c["parent"] == sid
    # panel summary written
    summary = parent["panel"]
    assert summary["mode"] == "auto"
    assert summary["config"]["members"][0]["label"] == "M1"
    assert len(summary["members"]) == 3
    assert all(m["status"] == "done" for m in summary["members"])
    assert summary["consensus"]["n_members"] == 3
    assert summary["consensus"]["agreement_score"] == 1.0  # all mock => neutral
    # the consensus trade plan is published to Plans, like a brief's
    assert summary["config"]["members"][0]["label"] == "M1"
    # (this all-neutral panel has no ideas, so nothing is published)
    assert parent.get("plan_id") in ("", None)
    # parent report is NOT the mock canned report but the synthesised one
    assert "Axiom" not in parent["report"][:60]


def test_a_panel_with_ideas_publishes_its_consensus_plan(tmp_path, monkeypatch):
    """A panel's consensus plan is a deliverable, not only a paragraph on Research."""
    from app.agent import panel

    report = (
        "# Panel\n\n## TRADE PLAN\n```json\n"
        '{"ideas": [{"symbol": "GLD", "side": "long", "entry": 240, "stop": 220, '
        '"target": 280, "size": "", "risk_pct": 1.0, "rationale": "x", "confidence": "med"}]}'
        "\n```\n"
    )
    monkeypatch.setattr(panel, "_template_report", lambda *args, **kwargs: report)

    store = SessionStore(tmp_path / "sessions-plan")
    sid = store.create(
        {
            "title": "Gold",
            "objective": "Is gold a buy?",
            "symbols": ["GLD"],
            "strategies": [],
            "context": "",
            "kind": "panel",
            "schedule": {"enabled": False},
        }
    )
    store.update(
        sid,
        panel={
            "mode": "auto",
            "max_rounds": 4,
            "members": [
                {"provider": "mock", "model": "mock", "label": "A"},
                {"provider": "mock", "model": "mock", "label": "B"},
            ],
        },
    )
    panel.run_panel(store, sid)
    parent = store.get(sid)
    assert parent.get("plan_id")
    from app.agent.plan import plan_store

    published = plan_store().get(parent["plan_id"])
    assert published is not None
    assert published.get("kind") == "panel"
    assert published.get("trade_plan")


def test_template_report_includes_trade_plan():
    members = [
        _member("A", "bull", [{"symbol": "GLD", "side": "LONG", "entry": 240, "consensus": 2}]),
        _member("B", "bull", [{"symbol": "GLD", "side": "LONG", "entry": 250, "consensus": 2}]),
    ]
    stats = synthesize(members)
    report = _template_report(members, {"title": "X"}, stats)
    assert "## CONSENSUS" in report
    assert "## TRADE PLAN" in report
    assert '"symbol": "GLD"' in report


def test_panel_moderator_member_double_role(tmp_path):
    """One of the research agents can double as moderator (mode=member)."""
    store = SessionStore(tmp_path / "sessions")
    brief = {"title": "T", "objective": "o", "symbols": ["GLD"], "strategies": [], "context": "", "kind": "panel", "schedule": {"enabled": False}}
    sid = store.create(brief)
    store.update(
        sid,
        panel={
            "mode": "consensus",
            "max_rounds": 8,
            "members": [
                {"provider": "mock", "model": "mock-1", "label": "Double"},
                {"provider": "mock", "model": "mock-1", "label": "Plain"},
            ],
            "moderator": {"mode": "member", "member_index": 0},
        },
    )
    run_panel(store, sid)
    parent = store.get(sid)
    assert parent["status"] == "done"
    mod = parent["panel"]["moderator"]
    assert mod["source"] == "member"
    assert "Double" in mod["label"]


def test_panel_moderator_none(tmp_path):
    """moderator mode=none -> deterministic aggregation, no LLM call."""
    store = SessionStore(tmp_path / "sessions")
    brief = {"title": "T", "objective": "o", "symbols": ["GLD"], "strategies": [], "context": "", "kind": "panel", "schedule": {"enabled": False}}
    sid = store.create(brief)
    store.update(
        sid,
        panel={
            "mode": "consensus",
            "max_rounds": 8,
            "members": [
                {"provider": "mock", "model": "mock-1", "label": "A"},
                {"provider": "mock", "model": "mock-1", "label": "B"},
            ],
            "moderator": {"mode": "none"},
        },
    )
    run_panel(store, sid)
    parent = store.get(sid)
    assert parent["status"] == "done"
    assert parent["panel"]["moderator"]["source"] == "none"
    assert "Panel consensus" in parent["report"]


def test_assign_diversity_distinct_angles_and_temps():
    """Same-model copies get distinct perspectives + temperature offsets so
    4x Qwen genuinely diverge instead of reproducing the same output."""
    from app.agent.panel import _assign_diversity

    members = [
        {"provider": "lmstudio", "model": "qwen", "label": "Q1"},
        {"provider": "lmstudio", "model": "qwen", "label": "Q2"},
        {"provider": "lmstudio", "model": "qwen", "label": "Q3"},
        {"provider": "lmstudio", "model": "qwen", "label": "Q4"},
    ]
    out = _assign_diversity(members, temperature_base=0.4)
    perspectives = [m["perspective"] for m in out]
    temps = [m["temperature"] for m in out]
    assert len(set(perspectives)) == 4  # all different angles
    assert len(set(temps)) == 4  # all different temperatures
    # bull/bear roles keep their role and are not reassigned an angle/temp
    role = _assign_diversity([{"provider": "lmstudio", "model": "qwen", "role": "bull"}], 0.4)
    assert "perspective" not in role[0] and "temperature" not in role[0]


def test_openai_client_empty_content_native_fallback(monkeypatch):
    """A local model that returns EMPTY content for native tool schemas should
    be retried with the text-JSON protocol (Gemma-on-LM-Studio failure mode)."""
    from app.agent.config import MemberConfig
    from app.agent.llm import OpenAIClient

    class _FakeResp:
        status_code = 200

        def __init__(self, data):
            self._data = data

        def json(self):
            return self._data

        @property
        def text(self):
            import json as _json

            return _json.dumps(self._data)

    sent = []

    def fake_post(url, payload, headers):
        sent.append(payload)
        if "tools" in payload:
            # native-tools request -> empty content, no tool_calls
            return _FakeResp({"choices": [{"message": {"role": "assistant", "content": None}}]})
        # text-JSON retry -> a real tool call
        return _FakeResp(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": '{"tool": {"name": "backtest", "args": {"symbol": "GLD"}}}',
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr("app.agent.llm._post_with_retry", fake_post)
    client = OpenAIClient(MemberConfig(provider="lmstudio", model="qwen"))
    reply = client.chat(
        [{"role": "user", "content": "go"}],
        [{"name": "backtest", "parameters": {"type": "object", "properties": {}}}],
    )
    assert reply.get("tool_calls") and reply["tool_calls"][0]["name"] == "backtest"
    assert len(sent) == 2
    assert "tools" not in sent[1]  # second attempt used the text-JSON protocol


def test_openai_client_reasoning_content_surfaced(monkeypatch):
    """Thinking models that emit only reasoning_content are surfaced as raw
    (not silently treated as a report)."""
    from app.agent.config import MemberConfig
    from app.agent.llm import OpenAIClient

    class _FakeResp:
        status_code = 200

        def __init__(self, data):
            self._data = data

        def json(self):
            return self._data

        @property
        def text(self):
            import json as _json

            return _json.dumps(self._data)

    def fake_post(url, payload, headers):
        return _FakeResp(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "reasoning_content": "thinking about gold...",
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr("app.agent.llm._post_with_retry", fake_post)
    client = OpenAIClient(MemberConfig(provider="lmstudio", model="gemma"))
    reply = client.chat([{"role": "user", "content": "go"}], [])
    assert not (reply.get("report") or "")
    assert "thinking about gold" in reply.get("raw", "")


def test_lint_report_grounded_vs_ungrounded():
    from app.agent.claimlinter import evidence_badge, lint_report

    steps = [
        {"tool": "backtest", "summary": '{"sharpe": 0.88, "total_return": 0.3178, "max_drawdown": -0.14}'},
        {"tool": "sweep", "summary": '{"best": 20.0, "win_rate": 0.61}'},
    ]
    report = (
        "The SMA cross on GLD delivered a Sharpe of 0.88 and a total return of "
        "31.78% with max drawdown -14%. The best fast window was 20. "
        "The strategy will print money forever and the moon is 4.2 light-years away."
    )
    lint = lint_report(report, steps)
    # 0.88, 31.78%, -14%, 20 grounded; 4.2 invented
    assert lint["grounded"] >= 4
    assert lint["ungrounded_count"] >= 1
    invented = [c for c in lint["ungrounded"] if c["number"] == 4.2]
    assert invented, "the invented 4.2 must be flagged"
    assert invented[0]["metric_claim"] is False
    assert "not traceable" in lint["verdict"] or "not found" in lint["verdict"]
    assert evidence_badge(lint) in ("grounded", "mostly grounded", "⚠ needs review")


def test_lint_report_percentage_normalization():
    from app.agent.claimlinter import lint_report

    steps = [{"tool": "backtest", "summary": '{"total_return": 0.3178}'}]
    # '31.78%' in the report must match the 0.3178 in the tool result
    lint = lint_report("Total return was 31.78% and that's all.", steps)
    assert lint["ungrounded_count"] == 0
    assert lint["grounded_share"] == 1.0


def test_lint_report_exempts_years_and_counts():
    from app.agent.claimlinter import lint_report

    steps = [{"tool": "backtest", "summary": '{"sharpe": 0.5}'}]
    lint = lint_report("From 2020 to 2026, 3 trades, sharpe 0.50.", steps)
    # years and the small count are exempt; sharpe grounded
    assert lint["ungrounded_count"] == 0


def test_rag_semantic_search_ranks_relevance():
    from app.agent.rag import build_corpus, semantic_search

    corpus = build_corpus(
        knowledge=[{"text": "SMA cross works on GLD; stop at 2x ATR.", "symbols": ["GLD"], "strategies": ["sma_cross"]}],
        journal=[{"symbol": "GLD", "side": "LONG", "pnl": 1200, "r_multiple": 2.1, "setup": "trend pullback", "notes": "worked in uptrend"}],
        sessions=[
            {
                "brief": {"title": "Gold", "symbols": ["GLD"], "strategies": ["sma_cross"]},
                "report": "GLD golden cross gave 0.88 sharpe over 2024-26.",
            }
        ],
    )
    assert len(corpus) == 3
    hits = semantic_search("Is gold still a buy with the SMA cross?", corpus, symbols=["GLD"], strategies=["sma_cross"])
    assert hits
    assert hits[0]["source"] in ("knowledge", "journal", "session")
    # a totally unrelated query should score low / be filtered out
    unrelated = semantic_search("should I buy a toaster oven", corpus)
    assert all(h["score"] < 0.5 for h in unrelated)


def test_rag_end_to_end(tmp_path):
    """rag_search reads the three live stores and returns JSON-safe results."""
    import json

    from app.agent.knowledge import KnowledgeStore
    from app.agent.rag import build_corpus, semantic_search
    from app.agent.store import SessionStore

    k = KnowledgeStore(tmp_path / "learnings.json")
    k.add("Momentum longs on QQQ worked when volume expanded.", symbols=["QQQ"], strategies=["momentum"])
    store = SessionStore(tmp_path / "sessions")
    store.create({"title": "QQQ momentum", "objective": "check momentum", "symbols": ["QQQ"], "strategies": ["momentum"], "context": "", "kind": "research", "schedule": {}})
    corpus = build_corpus(knowledge=k.list(), journal=[], sessions=store.list())
    hits = semantic_search("QQQ momentum long", corpus, symbols=["QQQ"], strategies=["momentum"])
    assert hits
    json.dumps(hits, default=str)  # JSON-safe


def test_extract_trade_plan_truncated_salvage():
    """A TRADE PLAN whose JSON was cut off mid-array still yields the complete
    ideas the model managed to write (morning briefs failing to show on Plans)."""
    from app.agent.morning import extract_trade_plan

    report = (
        "## TRADE PLAN\n```json\n{\"ideas\": [\n"
        "{\"symbol\": \"DIA\", \"side\": \"long\", \"entry\": 540, \"stop\": 530, \"target\": 555},\n"
        "{\"symbol\": \"GLD\", \"side\": \"short\", \"entry\": 405, \"stop\": 412},\n"
        "{\"symbol\": \"AAPL\", \"side\": \"long\", \"entry\": 200\n"  # truncated
        "```\n"
    )
    ideas = extract_trade_plan(report)
    assert [i["symbol"] for i in ideas] == ["DIA", "GLD"]


def test_extract_trade_plan_well_formed():
    from app.agent.morning import extract_trade_plan

    report = '## TRADE PLAN\n{"ideas": [{"symbol": "GLD", "side": "long", "entry": 400}]}'
    ideas = extract_trade_plan(report)
    assert len(ideas) == 1 and ideas[0]["symbol"] == "GLD"


def test_portfolio_review_brief_context():
    """The portfolio-review brief includes positions + recent plans + a clear
    objective and a TRADE PLAN format that supports close actions."""
    from app.agent.morning import portfolio_review_brief

    b = portfolio_review_brief(
        recent_plans=[
            {"date": "2026-08-11", "title": "Morning Brief", "trade_plan": [{"symbol": "GLD", "side": "long", "entry": 400}]}
        ],
        positions=[{"symbol": "GLD", "qty": 10, "avg_entry_price": 390, "current_price": 405, "market_value": 4050, "unrealized_pl": 150, "day_pnl": 12, "side": "long"}],
        account={"equity": 100000, "cash": 50000, "buying_power": 150000},
        today="2026-08-12",
    )
    assert b["kind"] == "portfolio_review"
    assert "GLD" in b["context"] and "long" in b["context"]
    assert "PAPER PORTFOLIO" in b["context"]
    assert "action" in b["objective"] and "close" in b["objective"]
    assert "HOLD, CLOSE, ADD" in b["objective"]
    assert b["title"] == "Portfolio Review — 2026-08-12"


def test_web_search_keyless_fallback(monkeypatch):
    """web_search falls back to DuckDuckGo (keyless) when no API key is set,
    and parses result blocks."""
    from app.agent import news

    class _FakeResp:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    html = (
        '<a class="result__a" href="https://example.com/gold">Gold price today</a>'
        '<a class="result__snippet" href="#">up 2% on safe-haven bid</a>'
        '<a class="result__a" href="https://example.com/fed">Fed minutes</a>'
    )

    def fake_get(url, params=None, headers=None, timeout=None):
        return _FakeResp(html)

    monkeypatch.setattr(news, "_http_get", fake_get)
    # ensure no serper/brave keys resolve
    monkeypatch.setattr(news, "_serper_key", lambda: "")
    monkeypatch.setattr(news, "_brave_key", lambda: "")
    res = news.web_search("gold price", max_results=5)
    assert res["source"] == "duckduckgo"
    assert res["results"] and res["results"][0]["title"] == "Gold price today"
    assert res["results"][0]["url"] == "https://example.com/gold"
