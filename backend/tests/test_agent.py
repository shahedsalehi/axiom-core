"""Unit tests for agent modules (#5): llm parsing/retry, brief parsing,
critic JSON extraction, knowledge store, shares, store pruning, run gates."""

from __future__ import annotations

import hashlib
import json
import tempfile
from datetime import date
from pathlib import Path

import pytest

from app.agent.config import AgentConfig
from app.agent.llm import BaseClient
from app.agent.store import SessionStore


class _FakeCfg:
    def provider(self):
        return "mock"

    def base_url(self):
        return ""

    def model(self):
        return ""

    def temperature(self):
        return 0.4

    def api_key(self):
        return ""

    def max_rounds(self):
        return 8

    def hitl_gates(self):
        return False


@pytest.fixture
def client():
    c = BaseClient(_FakeCfg())
    return c


# ---------- llm.parse_reply ----------


def test_parse_reply_report(client):
    assert client.parse_reply('{"report": "done"}') == {"report": "done"}


def test_parse_reply_tool_call(client):
    r = client.parse_reply('{"tool": {"name": "backtest", "args": {"symbol": "SPY"}}}')
    assert r["tool_calls"] == [{"name": "backtest", "args": {"symbol": "SPY"}}]


def test_parse_reply_fenced_json(client):
    r = client.parse_reply('```json\n{"report": "ok"}\n```')
    assert r == {"report": "ok"}


def test_parse_reply_malformed_tool(client):
    r = client.parse_reply('{"tool": {"name": "backtest", "args": {"symbol": SPY}}')
    assert "error" in r


def test_parse_reply_plain_text_becomes_report(client):
    r = client.parse_reply("Here is my analysis.")
    assert r == {"report": "Here is my analysis."}


def test_parse_reply_truncated_json_repair(client):
    r = client.parse_reply('{"tool": {"name": "sweep", "args": {"values": [1, 2, 3]}}')
    assert r.get("tool_calls")


def test_parse_reply_batched_tool_calls(client):
    """Batched protocol: several independent calls in one reply (conserve rounds)."""
    r = client.parse_reply(
        '{"tool_calls": [{"name": "news", "args": {"symbol": "SPY"}}, '
        '{"name": "market_sentiment", "args": {"symbol": "SPY"}}]}'
    )
    assert [c["name"] for c in r["tool_calls"]] == ["news", "market_sentiment"]


def test_parse_reply_batched_with_prose(client):
    r = client.parse_reply(
        'Running these together:\n{"tool_calls": [{"name": "backtest", "args": {"symbol": "SPY"}}]}\ndone'
    )
    assert len(r["tool_calls"]) == 1 and r["tool_calls"][0]["name"] == "backtest"


def test_parse_reply_batched_drops_nameless_entries(client):
    r = client.parse_reply(
        '{"tool_calls": [{"args": {"symbol": "SPY"}}, {"name": "news", "args": {}}]}'
    )
    assert len(r["tool_calls"]) == 1 and r["tool_calls"][0]["name"] == "news"


def test_parse_reply_empty_batch_is_not_a_tool_call(client):
    """An empty tool_calls list must not count as a tool round — it falls through
    to the report path instead of silently consuming a round."""
    r = client.parse_reply('{"tool_calls": []}')
    assert "tool_calls" not in r or not r["tool_calls"]


def test_extract_json_object_with_prose(client):
    obj = client._extract_json_object('Thinking...\n{"a": 1}\nDone.')
    assert obj == {"a": 1}


# ---------- store pruning (#6) ----------


def test_event_pruning_summary(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    for i in range(420):
        store.append_event(sid, "tool" if i % 2 == 0 else "result", f"e{i}")
    d = store.get(sid)
    assert len(d["events"]) < 400
    assert d["events"][0]["type"] == "summary"
    assert "tool" in d["events"][0]["message"]


def test_recover_stale(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    store.set_status(sid, "running")
    recovered = store.recover_stale()
    assert sid in recovered
    assert store.get(sid)["status"] == "interrupted"


# ---------- brief parsing (#23) ----------


def test_brief_parse_clean(client):
    from app.agent.brief import parse_brief

    class FakeChat:
        def chat(self, messages, tools):
            return {
                "raw": (
                    '{"title": "T", "objective": "backtest SPY", "symbols": ["SPY"], '
                    '"strategies": ["sma_cross"], "context": ""}'
                )
            }

    b = parse_brief(FakeChat(), "backtest SPY with sma_cross", ["SPY"], ["sma_cross"])
    assert b["parsed_by_llm"] is True
    assert b["symbols"] == ["SPY"]
    assert b["strategies"] == ["sma_cross"]
    assert b["unrecognized_symbols"] == []
    assert b["unrecognized_strategies"] == []


def test_brief_parse_unknowns_flag(client):
    from app.agent.brief import parse_brief

    class FakeChat:
        def chat(self, messages, tools):
            return {"raw": '{"objective": "test", "symbols": ["XYZ"], "strategies": ["mystery"]}'}

    b = parse_brief(FakeChat(), "test", ["SPY"], ["sma_cross"])
    assert b["unrecognized_symbols"] == ["XYZ"]
    assert b["unrecognized_strategies"] == ["mystery"]


def test_brief_parse_garbage_graceful(client):
    from app.agent.brief import parse_brief

    class FakeChat:
        def chat(self, messages, tools):
            return {"raw": "not json at all"}

    b = parse_brief(FakeChat(), "test", [], [])
    assert b["parsed_by_llm"] is False


# ---------- critic (#20) ----------


def test_critic_parse_risks(client):
    from app.agent.critic import _parse_critique

    raw = 'Here you go:\n{"risks": ["a", "b"], "caveats": ["c"], "score": 6.5, "verdict": "ok"}'
    c = _parse_critique(raw)
    assert c["risks"] == ["a", "b"]
    assert c["score"] == 6.5


def test_critic_mock_short_circuit():
    from app.agent.critic import run_critic

    class MockLike:
        api = "mock"

    r = run_critic(MockLike(), "report", {"objective": "x"}, [])
    assert r["score"] == 5.0
    assert len(r["risks"]) >= 1


# ---------- knowledge base (#25) ----------


def test_knowledge_add_list_filter(tmp_path):
    from app.agent.knowledge import KnowledgeStore

    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    ks.add("fast SMAs overfit on SPY", symbols=["SPY"], strategies=["sma_cross"])
    ks.add("GLD tracks gold well", symbols=["GLD"])
    assert len(ks.list()) == 2
    assert len(ks.list(symbols=["GLD"])) == 1
    assert len(ks.list(strategies=["sma_cross"])) == 1
    assert ks.relevant(symbols=["SPY"]) == ["fast SMAs overfit on SPY"]


def test_knowledge_dup_suppressed(tmp_path):
    from app.agent.knowledge import KnowledgeStore

    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    ks.add("same insight")
    ks.add("same insight")
    assert len(ks.list()) == 1


def test_knowledge_sqlite_path_is_isolated(tmp_path):
    """An explicit path resolves to an isolated database *beside* it.

    It must never fall through to the application database: the suite's conftest
    builds the store as ``KnowledgeStore(path=tmp_path / "learnings.json")``, and
    comparing that argument against a monkeypatched module global once sent
    exactly those writes to the user's real database.
    """
    from app.agent.knowledge import KnowledgeStore

    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    assert ks.db_path == tmp_path / "axiom.db"
    assert ks.legacy_path is None  # an isolated store imports nothing

    ks.add("fast SMAs overfit on SPY", symbols=["SPY"])
    assert len(ks.list()) == 1
    # The JSON file the store was named after is never created (and no tmp junk).
    assert not (tmp_path / "learnings.json").exists()
    assert {p.name for p in tmp_path.iterdir()} <= {
        "axiom.db",
        "axiom.db-wal",
        "axiom.db-shm",
        # conftest redirects the DEFAULT database into its own directory
        "app",
    }


def test_knowledge_record_key_set_is_pinned(tmp_path):
    """The agent/HTTP-facing record shape: the 12 keys ``add()`` writes.

    The JSON store returned whatever the file held; a SQLite row reads back as
    the full canonical shape, so a silent key drift here would change what the
    Research page and the ``learnings`` agent tool see.

    ``owner_user`` joined this shape deliberately (P1-4): the Research page badges a
    learning and offers to share it, which needs the memory-partition bucket. It is
    a different field from ``owner`` (provenance) -- see AGENTS.md.
    """
    from app.agent.knowledge import KnowledgeStore

    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    item = ks.add("pinned shape", symbols=["SPY"], strategies=["sma_cross"])
    keys = {
        "id", "ts", "text", "symbols", "strategies", "source_session",
        "kind", "tags", "origin", "severity", "owner", "owner_user",
    }
    assert set(item) == keys
    assert set(ks.list()[0]) == keys
    assert ks.list()[0] == item  # read-back is exactly what add() returned


def test_knowledge_cap_and_teach_pinned_eviction(tmp_path):
    """Cap 200, and an evicted ``teach`` displaces a kept legacy record.

    This is the JSON store's rule verbatim: the new record is inserted first, so
    when the dropped tail holds a teach while the kept head holds a legacy entry,
    the teach takes that (first) legacy slot — which is what drops the record
    that triggered the eviction.
    """
    from app.agent.knowledge import _LEARNING_CAP, KnowledgeStore

    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    teach = ks.add("human correction of the overfit claim", kind="teach")
    for i in range(_LEARNING_CAP):
        ks.add(f"legacy insight {i}")

    rows = ks.list(limit=_LEARNING_CAP + 10)
    assert len(rows) == _LEARNING_CAP
    texts = [r["text"] for r in rows]
    assert rows[0]["id"] == teach["id"]  # the teach survived in the newest slot
    assert f"legacy insight {_LEARNING_CAP - 1}" not in texts  # dropped instead
    assert f"legacy insight {_LEARNING_CAP - 2}" in texts


def test_knowledge_cap_keeps_the_newest_learnings(tmp_path):
    from app.agent.knowledge import _LEARNING_CAP, KnowledgeStore

    ks = KnowledgeStore(path=tmp_path / "learnings.json")
    total = _LEARNING_CAP + 25
    for i in range(total):
        ks.add(f"insight {i}")

    rows = ks.list(limit=total)
    texts = {r["text"] for r in rows}
    assert len(rows) == _LEARNING_CAP
    assert rows[0]["text"] == f"insight {total - 1}"  # newest first
    assert f"insight {total - _LEARNING_CAP - 1}" not in texts  # evicted
    assert f"insight {total - _LEARNING_CAP}" in texts  # oldest survivor


def test_knowledge_legacy_json_imported_once(tmp_path, monkeypatch):
    """The default store imports its legacy array once, in array order."""
    import app.agent.knowledge as knowledge_mod
    from app.core import db

    legacy = tmp_path / "legacy_learnings.json"
    legacy.write_text(
        json.dumps(
            [
                {"id": "l1", "ts": 2000.0, "text": "newest", "symbols": ["SPY"], "strategies": []},
                {"id": "l2", "ts": 1000.0, "text": "oldest"},
            ]
        ),
        encoding="utf-8",
    )
    database = tmp_path / "app.db"
    monkeypatch.setenv("AXIOM_DATABASE_URL", f"sqlite:///{database.as_posix()}")
    # The default store's legacy source is the frozen module constant.
    monkeypatch.setattr(knowledge_mod, "_LEGACY_FILE", legacy)

    store = knowledge_mod.KnowledgeStore()  # no path -> the application database
    assert store.db_path is None
    rows = store.list()
    assert [r["id"] for r in rows] == ["l1", "l2"]  # array order, newest first
    assert rows[0]["kind"] == "legacy"  # the schema default fills the gap
    assert rows[1]["symbols"] == [] and rows[1]["tags"] == []

    # A fresh instance must not import the same file a second time.
    assert len(knowledge_mod.KnowledgeStore().list()) == 2
    with db.connect(database) as conn:
        ledger = conn.execute(
            "SELECT rows FROM legacy_imports WHERE key = :key", {"key": f"learnings:{legacy}"}
        ).fetchone()
    assert ledger["rows"] == 2


def test_knowledge_corrupt_legacy_file_degrades_to_empty(tmp_path, monkeypatch):
    import app.agent.knowledge as knowledge_mod

    legacy = tmp_path / "broken_learnings.json"
    legacy.write_text("{ not json", encoding="utf-8")
    monkeypatch.setenv(
        "AXIOM_DATABASE_URL", f"sqlite:///{(tmp_path / 'app.db').as_posix()}"
    )
    monkeypatch.setattr(knowledge_mod, "_LEGACY_FILE", legacy)

    store = knowledge_mod.KnowledgeStore()
    assert store.list() == []  # never raises, never blocks boot
    assert store.add("the store still works")  # and stays usable
    assert len(store.list()) == 1


# ---------- shares (#32) ----------


def test_share_roundtrip(tmp_path):
    from app.agent.shares import ShareStore

    ss = ShareStore(root=tmp_path / "shares")
    s = ss.create("Title", "report body", {"risks": ["x"]}, "mock")
    got = ss.get(s["id"])
    assert got["report"] == "report body"
    assert got["critique"]["risks"] == ["x"]
    assert ss.delete(s["id"]) is True
    assert ss.get(s["id"]) is None


# ---------- trade journal (#44) ----------


def test_journal_add_stats_insights(tmp_path):
    from app.agent.journal import TradeJournal

    j = TradeJournal(path=tmp_path / "trades.json")
    j.add(
        {
            "symbol": "SPY", "instrument": "etf", "side": "long", "entry": 100,
            "exit": 110, "qty": 10, "risk": 100, "setup": "breakout",
        }
    )
    j.add(
        {
            "symbol": "SPY", "instrument": "etf", "side": "long", "entry": 100,
            "exit": 90, "qty": 10, "risk": 100, "setup": "breakout",
        }
    )
    j.add(
        {
            "symbol": "QQQ", "instrument": "call", "side": "long", "entry": 5,
            "exit": 6, "qty": 1, "risk": 50, "setup": "gap-up",
        }
    )
    assert len(j.list()) == 3
    s = j.stats()
    assert s["n"] == 3
    assert s["win_rate"] == pytest.approx(2 / 3, abs=0.0001)
    assert s["net_pnl"] == pytest.approx(100 + (-100) + 1)
    assert len(s["by_setup"]) == 2
    assert len(s["by_instrument"]) == 2
    assert j.insights()  # >=3 trades -> insights present


def test_journal_delete(tmp_path):
    from app.agent.journal import TradeJournal

    j = TradeJournal(path=tmp_path / "trades.json")
    t = j.add({"symbol": "SPY", "entry": 10, "exit": 11})
    assert j.delete(t["id"]) is True
    assert len(j.list()) == 0


# ---------- experiment store (#48) ----------


def test_experiment_record_and_rank(tmp_path):
    from app.agent.experiments import ExperimentStore

    es = ExperimentStore(db_path=tmp_path / "experiments.db")
    r1 = es.record(
        "backtest",
        {"symbol": "SPY", "strategy": "sma_cross", "strategy_params": {"fast": 20}},
        {"metrics": {"total_return": 0.5, "sharpe": 1.1, "num_trades": 20}},
        session_id="s1",
        source="agent",
    )
    r2 = es.record("backtest", {"symbol": "SPY", "strategy": "golden_cross"},
                    {"metrics": {"total_return": 0.2, "sharpe": 0.8, "num_trades": 12}}, session_id="s1", source="user")
    assert len(r1) == 1 and len(r2) == 1
    assert len(es.list()) == 2
    best = es.best(metric="sharpe")
    assert best[0]["strategy"] == "sma_cross"
    # non-metric tools are skipped
    assert es.record("available_symbols", {}, {"count": 3}) == []
    assert len(es.list()) == 2


def test_experiment_source_filter(tmp_path):
    from app.agent.experiments import ExperimentStore

    es = ExperimentStore(db_path=tmp_path / "experiments.db")
    es.record("backtest", {"symbol": "SPY", "strategy": "sma_cross"},
              {"metrics": {"sharpe": 1.0, "num_trades": 10}}, source="agent")
    es.record("backtest", {"symbol": "QQQ", "strategy": "ema_cross"},
              {"metrics": {"sharpe": 0.5, "num_trades": 10}}, source="user")
    assert len(es.list(source="agent")) == 1
    assert len(es.list(source="user")) == 1
    assert len(es.list()) == 2
    assert es.stats()["by_source"] == {"agent": 1, "user": 1}


def test_experiment_sweep_records_many(tmp_path):
    from app.agent.experiments import ExperimentStore

    es = ExperimentStore(db_path=tmp_path / "experiments.db")
    rows = es.record(
        "parameter_sweep",
        {"symbol": "SPY", "strategy": "sma_cross", "strategy_params": {}},
        {
            "param": "fast",
            "table": [
                {"fast": 10, "sharpe": 0.5, "total_return": 0.1, "num_trades": 20},
                {"fast": 20, "sharpe": 1.2, "total_return": 0.2, "num_trades": 15},
                {"fast": 30, "sharpe": 0.9, "total_return": 0.15, "num_trades": 12},
            ],
        },
        source="agent",
    )
    assert len(rows) == 3
    assert len(es.list()) == 3
    # each row carries its swept param value
    params = {r["strategy_params"].get("fast") for r in es.list()}
    assert params == {10, 20, 30}
    # best ranks across all swept configs
    assert es.best(metric="sharpe")[0]["strategy_params"]["fast"] == 20


def test_experiment_walkforward_records_windows(tmp_path):
    from app.agent.experiments import ExperimentStore

    es = ExperimentStore(db_path=tmp_path / "experiments.db")
    rows = es.record(
        "walk_forward",
        {"symbol": "SPY", "strategy": "sma_cross", "strategy_params": {}},
        {
            "windows": [
                {
                    "start": "2020-01-01", "end": "2020-06-30",
                    "metric": {"sharpe": 0.4, "total_return": 0.1, "num_trades": 8},
                },
                {
                    "start": "2020-07-01", "end": "2020-12-31",
                    "metric": {"sharpe": 0.7, "total_return": 0.2, "num_trades": 9},
                },
            ]
        },
        source="user",
    )
    assert len(rows) == 2


def test_experiment_clear_by_source(tmp_path):
    from app.agent.experiments import ExperimentStore

    es = ExperimentStore(db_path=tmp_path / "experiments.db")
    es.record("backtest", {"symbol": "SPY", "strategy": "sma_cross"},
              {"metrics": {"sharpe": 1.0, "num_trades": 10}}, source="agent")
    es.record("backtest", {"symbol": "QQQ", "strategy": "ema_cross"},
              {"metrics": {"sharpe": 0.5, "num_trades": 10}}, source="user")
    es.record("backtest", {"symbol": "GLD", "strategy": "ema_cross"},
              {"metrics": {"sharpe": 0.8, "num_trades": 10}}, source="user")
    assert es.clear(source="user") == 2
    assert len(es.list()) == 1
    assert es.list()[0]["source"] == "agent"
    assert es.clear() == 1
    assert len(es.list()) == 0


def test_experiment_date_filter(tmp_path):
    import time

    from app.agent.experiments import ExperimentStore

    es = ExperimentStore(db_path=tmp_path / "experiments.db")
    base = time.time()
    # record() stamps rows with the wall clock; ts= backdates one by 3 days.
    es.record("backtest", {"symbol": "SPY", "strategy": "sma_cross"},
              {"metrics": {"sharpe": 1.0, "num_trades": 10}}, source="agent",
              ts=base - 3 * 86400)
    es.record("backtest", {"symbol": "QQQ", "strategy": "ema_cross"},
              {"metrics": {"sharpe": 0.5, "num_trades": 10}}, source="agent", ts=base)
    day = 86400
    # only the recent one is within the last 2 days
    assert len(es.list(from_ts=base - 2 * day)) == 1
    assert len(es.list(from_ts=base - 10 * day)) == 2
    # best() respects the window too
    assert len(es.best(metric="sharpe", from_ts=base - 2 * day)) == 1


# ---------- runner gates (#21) ----------


class _ContinuationClient(BaseClient):
    """Stub client: first reply is a truncated report (finish_reason=length),
    second reply is the continuation, third forces a tool call that we ignore
    by making it return a report anyway."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.calls = 0

    def chat(self, messages, tools):
        self.calls += 1
        if self.calls == 1:
            return {"report": "## Analysis\n\nGold is rising. ", "finish_reason": "length"}
        if self.calls == 2:
            plan = '[{"symbol":"GLD","action":"buy"}]'
            return {
                "report": "Silver follows gold. ## TRADE PLAN\n\n```json\n" + plan + "\n```",
                "finish_reason": "stop",
            }
        return {"report": "unexpected", "finish_reason": "stop"}


def test_truncated_report_continues(tmp_path):
    """A report cut at the token limit (finish_reason=length) must be
    completed via a continuation round instead of being stored truncated."""
    from app.agent.runner import AgentRunner

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o", "symbols": ["GLD"], "strategies": ["rsi"]})
    r = AgentRunner(cfg, store, sid)
    r.client = _ContinuationClient(cfg)
    res = r.run()
    assert res and res["status"] == "done"
    report = res["report"]
    # both halves present, in order
    assert "Gold is rising" in report
    assert "Silver follows gold" in report
    assert report.index("Gold is rising") < report.index("Silver follows gold")
    assert "TRADE PLAN" in report
    # stored session reflects the full report
    d = store.get(sid)
    assert d and d["status"] == "done"
    assert "Silver follows gold" in d.get("report", "")


def test_truncated_report_budget_limited(tmp_path):
    """After 3 continuations the runner stops asking and accepts the report
    (all accumulated chunks merged) rather than looping forever."""
    from app.agent.runner import AgentRunner

    class _AlwaysTruncated(_ContinuationClient):
        def chat(self, messages, tools):
            self.calls += 1
            return {"report": f"chunk-{self.calls} ", "finish_reason": "length"}

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    r = AgentRunner(cfg, store, sid)
    r.client = _AlwaysTruncated(cfg)
    res = r.run()
    assert res and res["status"] == "done"  # accepted after continuation budget exhausted
    # every chunk the model produced is preserved, in order
    assert "chunk-1" in res["report"]
    assert "chunk-2" in res["report"]
    assert "chunk-3" in res["report"]
    assert "chunk-4" in res["report"]
    assert res["report"].index("chunk-1") < res["report"].index("chunk-4")
    # the loop terminated instead of spinning: 4 runner calls (3 continuation
    # nudges + the accepted final) plus a couple of critic-pass calls on the
    # same stub client — nowhere near the full max_rounds budget
    assert r.client.calls <= 8


def test_hitl_gate_thresholds(tmp_path):
    from app.agent.runner import AgentRunner

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock", "hitl": True})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    r = AgentRunner(cfg, store, sid)
    assert r._hitl_gate("monte_carlo", {"n_sims": 400})
    assert not r._hitl_gate("monte_carlo", {"n_sims": 100})
    assert r._hitl_gate("parameter_sweep", {"values": list(range(8))})
    assert not r._hitl_gate("parameter_sweep", {"values": list(range(4))})
    assert r._hitl_gate("portfolio_backtest", {"symbols": ["A", "B", "C", "D"]})
    assert not r._hitl_gate("portfolio_backtest", {"symbols": ["A", "B", "C"]})
    assert r._hitl_gate("walk_forward", {"n_windows": 6})


def test_hitl_disabled_by_default(tmp_path):
    from app.agent.runner import AgentRunner

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    r = AgentRunner(cfg, store, sid)
    assert not r._hitl_gate("monte_carlo", {"n_sims": 500})


# ---------- research deep-dive (AGENT-1): templates + evidence trails ----------


def test_morning_weekly_templates_render():
    """Both brief templates must render through .format(today=, snapshot=) without
    raising, and keep the model-facing {score}/{label}/... placeholders as literal
    braces (the evidence-trail template is an example for the model, not a format
    field)."""
    from app.agent.morning import MORNING_BRIEF, WEEKLY_BRIEF

    for template in (MORNING_BRIEF, WEEKLY_BRIEF):
        rendered = template.format(
            today="2026-08-14",
            snapshot='{"indices": []}',
            # The economy section is filled by the endpoint from `market_context()`;
            # `format` raises on a missing placeholder, so it must be supplied here.
            economy_block="(unavailable)",
        )
        assert "2026-08-14" in rendered
        assert "## TRADE PLAN" in rendered
        assert "Evidence Trail" in rendered
        assert "{{" not in rendered  # all escaped braces got rendered
        assert "{score}" in rendered and "{label}" in rendered
        assert "{sharpe}" in rendered and "{owf_sharpe}" in rendered
        # the deep-dive requirements are spelled out for the model
        assert "web_search" in rendered
        assert "read_article" in rendered
        assert "market_sentiment" in rendered
        assert "walk_forward" in rendered


_EVIDENCE_REPORT = """\
# Morning Brief

SPY led tech higher. [backtest:SPY@15y] [news:cnbc.com]

**Evidence Trail for SPY:**
- News sources: https://cnbc.com/spy, reuters.com
- Sentiment: 0.7 (bullish) from alphavantage
- Backtest: SMA cross over 15y, Sharpe=1.2, maxDD=18, Win rate=55% [backtest:SPY@15y]
- Walk-forward: out-of-sample Sharpe=0.9, consistency=0.8
- Regimes: 22% bull, -4% bear
- Confidence: HIGH [news:cnbc.com]

**Evidence Trail for GLD:**
- News sources: https://ktico.com/gold
- Sentiment: -0.2 (bearish)
- Backtest: buy_hold over 5y, Sharpe=0.4, maxDD=9
- Confidence: MED

## TRADE PLAN
```json
{"ideas": [
  {"symbol": "SPY", "instrument": "etf", "side": "long", "entry": 500, "stop": 490,
   "target": 520, "size": "100 shares", "risk_pct": 1.0, "expiry": null, "strike": 0,
   "rationale": "trend continuation", "confidence": "high"},
  {"symbol": "GLD", "instrument": "etf", "side": "long", "entry": 200, "stop": 190,
   "target": 220, "size": "50 shares", "risk_pct": 1.0, "expiry": null, "strike": 0,
   "rationale": "safe haven", "confidence": "medium"}
]}
```
"""


def test_extract_trade_plan_ideas_with_evidence():
    """extract_trade_plan recovers ideas from a report that also carries the
    evidence-trail blocks + inline refs the deep-dive protocol requires."""
    from app.agent.morning import extract_trade_plan

    plan = extract_trade_plan(_EVIDENCE_REPORT)
    assert [i["symbol"] for i in plan] == ["SPY", "GLD"]
    assert plan[0]["confidence"] == "high"


def test_extract_evidence_trails_parses():
    """The **Evidence Trail for TICKER:** blocks parse into the structured,
    JSON-safe shape build_evidence_trail() produces."""
    from app.agent.morning import extract_evidence_trails

    trails = extract_evidence_trails(_EVIDENCE_REPORT)
    assert len(trails) == 2
    by = {t["ticker"]: t for t in trails}
    spy = by["SPY"]
    assert "https://cnbc.com/spy" in spy["news_sources"]
    assert spy["sentiment"] == {"score": 0.7, "label": "bullish", "provider": "alphavantage"}
    assert spy["backtest"]["strategy"] == "SMA cross"
    assert spy["backtest"]["period"] == "15y"
    assert spy["backtest"]["sharpe"] == 1.2
    assert spy["backtest"]["max_drawdown"] == 18.0
    assert spy["backtest"]["win_rate"] == 55.0
    assert spy["walk_forward"]["oos_sharpe"] == 0.9
    assert spy["walk_forward"]["consistency"] == 0.8
    assert spy["regimes"]["bull"] == 22.0
    assert spy["regimes"]["bear"] == -4.0
    assert spy["confidence"] == "HIGH"
    assert any(r.startswith("[backtest:SPY@15y]") for r in spy["inline_refs"])
    # partial trails still record the ticker with empty defaults
    assert by["GLD"]["walk_forward"]["oos_sharpe"] == 0.0
    assert by["GLD"]["regimes"] == {"bull": 0.0, "bear": 0.0, "neutral": 0.0}
    assert by["GLD"]["confidence"] == "MED"


def test_flag_missing_evidence_quiet_when_covered():
    """Ideas that have an evidence block (or a symbol-specific inline ref) are not
    warned — the report passes through unchanged."""
    from app.agent.morning import extract_evidence_trails, extract_trade_plan, flag_missing_evidence

    plan = extract_trade_plan(_EVIDENCE_REPORT)
    trails = extract_evidence_trails(_EVIDENCE_REPORT)
    out = flag_missing_evidence(_EVIDENCE_REPORT, plan, trails)
    assert out == _EVIDENCE_REPORT

    # coverage via inline ref alone is enough for an idea with no block
    ref_only = _EVIDENCE_REPORT + "\n\n[backtest:QQQ@10y]\n"
    plan2 = extract_trade_plan(_EVIDENCE_REPORT) + [{"symbol": "QQQ"}]
    out2 = flag_missing_evidence(ref_only, plan2, trails)
    assert out2 == ref_only


def test_flag_missing_evidence_soft_nudge():
    """An idea with NO evidence trail gets a non-blocking warning appended; the
    original report is preserved verbatim and the warning names the symbol."""
    from app.agent.morning import extract_evidence_trails, extract_trade_plan, flag_missing_evidence

    report = (
        "# Morning Brief\n\nIdea dump.\n\n## TRADE PLAN\n```json\n"
        '{"ideas": [{"symbol": "XYZ", "instrument": "stock", "side": "long", '
        '"entry": 10, "stop": 9, "target": 12, "size": "", "risk_pct": 1.0, '
        '"expiry": null, "strike": 0, "rationale": "vibes", "confidence": "low"}]}\n'
        "```\n"
    )
    plan = extract_trade_plan(report)
    trails = extract_evidence_trails(report)
    assert plan and not trails
    out = flag_missing_evidence(report, plan, trails)
    assert out != report
    assert out.startswith(report.rstrip())  # original content kept (non-blocking)
    assert "Evidence check (auto)" in out
    assert "XYZ" in out
    assert "low confidence" in out


def test_record_sources_captures_web_search(tmp_path):
    """_record_sources must log web_search results so the ## Sources section can
    cite them even when the model forgets to."""
    from app.agent.runner import AgentRunner

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    r = AgentRunner(cfg, store, sid)
    r._record_sources("web_search", {"results": [{"title": "SPY rally", "url": "https://cnbc.com/spy"}]})
    assert any("https://cnbc.com/spy" in s and "SPY rally" in s for s in r._sources)


def test_runner_appends_evidence_warning(monkeypatch, tmp_path):
    """End-to-end: the runner runs flag_missing_evidence on the model's report and
    persists the appended warning + empty evidence_trails on the session."""
    from app.agent.knowledge import KnowledgeStore
    from app.agent.plan import PlanStore
    import app.agent.runner as runner_mod

    class FakeChat:
        api = "mock"

        def chat(self, messages, tools):
            return {
                "report": (
                    "# Brief\n\n## TRADE PLAN\n```json\n"
                    '{"ideas": [{"symbol": "XYZ", "instrument": "stock", "side": "long", '
                    '"entry": 10, "stop": 9, "target": 12, "size": "", "risk_pct": 1.0, '
                    '"expiry": null, "strike": 0, "rationale": "vibes", "confidence": "low"}]}\n'
                    "```\n"
                )
            }

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: FakeChat())
    monkeypatch.setattr("app.agent.plan.plan_store", lambda: PlanStore(root=tmp_path / "plans"))
    monkeypatch.setattr(
        "app.agent.knowledge.knowledge_store", lambda: KnowledgeStore(path=tmp_path / "learnings.json")
    )
    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Morning Brief", "objective": "o", "kind": "morning"})
    res = runner_mod.run_agent(cfg, store, sid)
    assert res["status"] == "done"
    stored = store.get(sid)
    assert "Evidence check (auto)" in stored["report"]
    assert stored["evidence_trails"] == []
    assert [i["symbol"] for i in stored["trade_plan"]] == ["XYZ"]


@pytest.mark.parametrize("positions", [{}, {"ledger-xle": "XLE"}])
def test_a_zero_idea_desk_run_still_publishes_a_no_trade_plan(monkeypatch, tmp_path, positions):
    """A desk run that returns ``{"ideas": []}`` is a recorded no-trade result.

    The publish rule used to require an idea or one of the four debate brief kinds,
    so a zero-idea desk run appeared on Research and silently vanished from Plans.
    """
    from app.agent.knowledge import KnowledgeStore
    from app.agent.plan import PlanStore
    import app.agent.runner as runner_mod

    class FakeChat:
        api = "mock"

        def chat(self, messages, tools):
            return {
                "report": (
                    "# Swing Desk — 2026-10-30\n\nEverything is extended; no setup "
                    "qualifies.\n\n## TRADE PLAN\n```json\n"
                    '{"ideas": []}\n'
                    "```\n"
                )
            }

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: FakeChat())
    monkeypatch.setattr("app.agent.plan.plan_store", lambda: PlanStore(root=tmp_path / "plans"))
    monkeypatch.setattr(
        "app.agent.knowledge.knowledge_store", lambda: KnowledgeStore(path=tmp_path / "learnings.json")
    )
    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Desk Run", "objective": "o", "kind": "desk", "held_positions": positions})
    res = runner_mod.run_agent(cfg, store, sid)
    assert res["status"] == "done"
    stored = store.get(sid)
    assert stored["trade_plan"] == []
    assert stored["plan_id"], "a zero-idea desk run must still publish a plan"
    plans = PlanStore(root=tmp_path / "plans").list()
    assert len(plans) == 1
    assert plans[0]["kind"] == "desk"
    assert plans[0]["n_ideas"] == 0
    reviews = [{"ledger_id": lid, "symbol": symbol, "status": "missing_verdict"} for lid, symbol in positions.items()]
    assert stored["held_position_reviews"] == reviews
    assert PlanStore(root=tmp_path / "plans").get(plans[0]["id"])["held_position_reviews"] == reviews


@pytest.mark.parametrize("parallel", [False, True])
def test_research_run_pins_the_news_cutoff_and_withholds_live_tools(monkeypatch, tmp_path, parallel):
    from app.agent import runner

    class ReplayChat:
        def chat(self, messages, tools):
            if any("verified result at the historical news cutoff" in item.get("content", "") for item in messages):
                return {"report": "Historical headline review; the full article was unavailable."}
            return {"tool_calls": [
                {"name": "market_news", "args": {"query": "fixture", "as_of": "2026-11-01"}},
                {"name": "read_article", "args": {"url": "https://fixtures.example.invalid/news"}},
                {"name": "market_sentiment", "args": {"symbols": ["SPY"]}},
            ]}

    calls = []

    def invoke(name, args):
        calls.append((name, args))
        return {"ok": True, "headlines": []}

    monkeypatch.setattr(runner, "make_client", lambda cfg: ReplayChat())
    monkeypatch.setattr(runner, "invoke_tool", invoke)
    cfg = AgentConfig(tmp_path / "agent.json")
    monkeypatch.setattr(cfg, "parallel_read_tools", lambda: parallel)
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Replay fixture", "news_as_of": "2026-10-21T09:30:00-04:00"})
    assert runner.run_agent(cfg, store, sid)["status"] == "done"
    assert calls == [("market_news", {"query": "fixture", "as_of": "2026-10-21T13:30:00.000000Z"})]
    steps = store.get(sid)["steps"]
    assert [step["ok"] for step in steps] == [True, False, False]


# ---------- plan/report parity: lint + critique on the published plan ----------


def test_attach_report_checks_persists_and_idempotent(tmp_path):
    """attach_report_checks stores lint/critique on a plan and never clobbers
    values already present (idempotent across re-runs)."""
    from app.agent.plan import PlanStore

    ps = PlanStore(root=tmp_path / "plans")
    p = ps.create(title="Brief", report="r", session_id="s1")
    pid = p["id"]

    lint = {"grounded_share": 0.9, "n_metrics": 5, "metric_ungrounded_count": 1, "ungrounded": ["42%"]}
    critique = {"score": 6.5, "risks": ["thin sample"], "caveats": ["pre-market"], "strengths": ["multi-source"]}
    assert ps.attach_report_checks(pid, lint=lint, critique=critique) is True
    got = ps.get(pid)
    assert got["lint"] == lint
    assert got["critique"] == critique

    # re-attach with different values: existing ones win (no clobber)
    assert ps.attach_report_checks(pid, lint={"grounded_share": 0.1}, critique=None) is False
    got2 = ps.get(pid)
    assert got2["lint"]["grounded_share"] == 0.9
    assert got2["critique"] == critique

    # missing plan: no-op, no exception
    assert ps.attach_report_checks("does-not-exist", lint=lint) is False


def test_runner_attaches_critique_to_published_plan(monkeypatch, tmp_path):
    """End-to-end parity: after a morning run auto-publishes its plan, the plan
    record carries the critique (risk/caveats) so the Plan page can render it."""
    from app.agent.knowledge import KnowledgeStore
    from app.agent.plan import PlanStore
    import app.agent.runner as runner_mod

    class FakeChat:
        api = "mock"

        def chat(self, messages, tools):
            return {
                "report": (
                    "# Brief\n\n## TRADE PLAN\n```json\n"
                    '{"ideas": [{"symbol": "XYZ", "instrument": "stock", "side": "long", '
                    '"entry": 10, "stop": 9, "target": 12, "size": "", "risk_pct": 1.0, '
                    '"expiry": null, "strike": 0, "rationale": "vibes", "confidence": "low"}]}\n'
                    "```\n"
                )
            }

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: FakeChat())
    monkeypatch.setattr("app.agent.plan.plan_store", lambda: PlanStore(root=tmp_path / "plans"))
    monkeypatch.setattr(
        "app.agent.knowledge.knowledge_store", lambda: KnowledgeStore(path=tmp_path / "learnings.json")
    )
    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Morning Brief", "objective": "o", "kind": "morning"})
    res = runner_mod.run_agent(cfg, store, sid)
    assert res["status"] == "done"

    ps = PlanStore(root=tmp_path / "plans")
    plans = ps.list()
    assert len(plans) == 1
    plan = ps.get(plans[0]["id"])
    # mock critic always returns a non-trivial critique -> must be on the plan
    assert plan.get("critique"), "plan should carry the critique for Plan-page parity"
    assert isinstance(plan["critique"].get("risks"), list)


# ---------------------------------------------------------------------------
# Duplicate-skip feedback loop regression (2026-08-24 weekly run: 29 skips).
# Compaction dropped old results -> model re-asked -> skip nudges embedded the
# full cached result (~2200 chars) -> conversation grew -> more compaction.
# Fix: short duplicate notices + an injected [LEDGER] of executed experiments.
# ---------------------------------------------------------------------------


def _mk_runner(tmp_path):
    from app.agent.runner import AgentRunner

    cfg = AgentConfig(path=tmp_path / "agent.json")
    cfg.update({"provider": "mock"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    return AgentRunner(cfg, store, sid)


def test_duplicate_notice_is_short_with_excerpt():
    import json as _json

    tmp = Path(tempfile.mkdtemp())
    r = _mk_runner(tmp)
    notice = r._duplicate_notice("backtest", "R" * 1800)
    # must NOT re-embed the full 1800-char result (that fed the loop)
    assert len(notice) < 900
    assert "Result excerpt:" in notice
    assert "[LEDGER]" in notice
    sig = _json.dumps({"name": "backtest", "args": {}}, sort_keys=True)
    assert sig  # sanity


def test_compact_injects_ledger_of_executed_experiments(monkeypatch):
    import app.agent.runner as runner_mod

    tmp = Path(tempfile.mkdtemp())
    r = _mk_runner(tmp)
    r.messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "brief"},
    ]
    for i in range(5):
        r._append("assistant", '{"tool": {"name": "tool%d", "args": {}}}' % i)
        r._append("result", "x" * 1500)
        sig = json.dumps({"name": "tool%d" % i, "args": {}}, sort_keys=True)
        r._executed[sig] = "res"

    monkeypatch.setattr(runner_mod, "_context_budget", lambda cfg: 3000)
    r._compact()

    ledgers = [m for m in r.messages if m["content"].startswith("[LEDGER]")]
    assert len(ledgers) == 1, "exactly one ledger message"
    assert ledgers[0]["role"] == "user"
    # ledger must sit right after system+brief so it survives future compaction
    assert r.messages.index(ledgers[0]) == 2
    assert "tool4" in ledgers[0]["content"]

    # a second compaction refreshes in place instead of appending another
    n_before = len(r.messages)
    r._compact()
    assert len(r.messages) == n_before
    assert len([m for m in r.messages if m["content"].startswith("[LEDGER]")]) == 1


def test_desk_postprocess_rejects_an_off_list_symbol_and_computes_sizes(monkeypatch):
    from app.agent import desk_post

    seen = {}

    def fake_execute(idea, **kw):
        seen[idea["symbol"]] = kw
        return {"status": "dry_run", "qty": 35, "risk_dollars": 175.0, "risk_pct_nav": 0.35, "position_pct_nav": 7.0, "binding_cap": "position"}

    monkeypatch.setattr("app.execution.oms.execute_idea", fake_execute)
    ideas, summary = desk_post.postprocess(
        [
            {"symbol": "XLE", "action": "open", "entry": 100.0, "stop": 95.0},
            {"symbol": "FAKE", "action": "open", "entry": 10.0, "stop": 9.0, "screen_evidence": {"rank": 1}},
            {"symbol": "NVDA", "action": "close", "ledger_id": "nope"},
        ],
        candidate_symbols={"XLE"},
        screen_evidence={"XLE": {"rank": 2}},
        live_positions={"L1": "GLD"},
        client=object(),
    )
    assert ideas[0]["computed"]["qty"] == 35
    assert ideas[0]["screen_evidence"] == {"rank": 2}
    assert "candidate list" in ideas[1]["rejected_reason"]
    assert "screen_evidence" not in ideas[1]
    assert "ledger_id" in ideas[2]["rejected_reason"]
    assert summary["off_list"] == ["FAKE"]
    assert summary["computed"] == 1
    # Q5-2: the rejected idea is a shadow, so the skipped trade can be marked later.
    assert summary.get("shadows") == 1
    from app.portfolio import shadow

    rows = shadow.list_shadows()
    assert rows and rows[0]["symbol"] == "FAKE"
    assert "not on today's candidate list" in rows[0]["reason"]


def test_a_desk_idea_without_an_evidence_trail_is_not_published(monkeypatch):
    """New ideas need the trail; exits may still reduce risk without one."""
    from app.agent import desk_post

    monkeypatch.setattr(
        "app.execution.oms.execute_idea",
        lambda idea, **kw: {"status": "dry_run", "qty": 10, "risk_dollars": 50.0},
    )
    ideas, summary = desk_post.postprocess(
        [
            {"symbol": "XLE", "action": "open", "entry": 100.0, "stop": 95.0},
            {"symbol": "GLD", "action": "trim", "ledger_id": "L1", "fraction": 0.5},
        ],
        candidate_symbols={"XLE"},
        live_positions={"L1": "GLD"},
        client=object(),
        report="# Desk\n\nNo research blocks here.\n",
        require_evidence=True,
    )
    assert "no evidence trail" in ideas[0]["rejected_reason"]
    assert summary["computed"] == 0
    assert summary["missing_evidence"] == ["GLD", "XLE"]
    # A trim is risk reduction: it must not be blocked by the evidence gate.
    assert "rejected_reason" not in ideas[1]
    assert "no evidence trail" in ideas[1]["evidence_gaps"]


def test_desk_position_verdicts_match_the_lot_and_reject_conflicts():
    from app.agent.desk_post import held_position_reviews, postprocess

    positions = {"lot-a": "GLD", "lot-b": "GLD", "lot-c": "XLE"}
    ideas, _ = postprocess(
        [{"symbol": "GLD", "ledger_id": "lot-a", "action": "close"},
         {"symbol": "GLD", "ledger_id": "lot-a", "action": "hold"},
         {"symbol": "GLD", "ledger_id": "lot-c", "action": "trim"}],
        candidate_symbols=set(),
        live_positions=positions,
    )
    assert "multiple verdicts" in ideas[0]["rejected_reason"]
    assert "symbol does not match" in ideas[2]["rejected_reason"]
    assert [row["status"] for row in held_position_reviews(positions, ideas)] == [
        "conflicting_verdicts", "missing_verdict", "missing_verdict",
    ]


def test_an_evidence_trail_lets_the_idea_through(monkeypatch):
    from app.agent import desk_post

    monkeypatch.setattr(
        "app.execution.oms.execute_idea",
        lambda idea, **kw: {"status": "dry_run", "qty": 10, "risk_dollars": 50.0, "checks": []},
    )
    report = """\
# Desk

**Evidence Trail for XLE:**
- News sources: https://example.com/energy
- Sentiment: 0.3 (bullish) from test
- Backtest: trend over 5y, Sharpe=0.7
- Walk-forward: out-of-sample Sharpe=0.5

## TRADE PLAN
```json
{"ideas": [{"symbol": "XLE", "action": "open", "entry": 100.0, "stop": 95.0}]}
```
"""
    def step(tool, result):
        raw = json.dumps({"symbol": "XLE", **result})
        return {"tool": tool, "args": {"symbol": "XLE"}, "ok": True, "evidence_result": raw,
                "evidence": {"result_sha256": hashlib.sha256(raw.encode()).hexdigest()}}

    backtest = step("backtest", {"strategy": "trend", "strategy_params": {"lookback": 10},
                                "data_through": "2024-11-29", "metrics": {"sharpe": 0.7}})
    walk = step("walk_forward", {"strategy": "trend", "strategy_params": {"lookback": 10},
                                 "data_through": "2024-11-29", "windows": [{}, {}]})
    technicals = step("technicals_snapshot", {"completed_through": "2024-11-29"})
    ideas_to_review = [{"symbol": "XLE", "action": "open", "entry": 100.0, "stop": 95.0}]
    settings = {
        "candidate_symbols": {"XLE"}, "client": object(), "report": report,
        "require_evidence": True, "completed_session": date(2024, 11, 29),
    }
    ideas, summary = desk_post.postprocess(ideas_to_review, evidence_steps=[backtest, walk, technicals], **settings)
    assert summary["computed"] == 1
    assert ideas[0]["computed"]["qty"] == 10
    assert not ideas[0].get("rejected_reason")
    mismatch = step("walk_forward", {"strategy": "trend", "strategy_params": {"lookback": 20},
                                     "data_through": "2024-11-29", "windows": [{}, {}]})
    stale = step("technicals_snapshot", {"completed_through": "2024-11-27", "last_bar": "2024-11-29"})
    broken = {**backtest, "evidence_result": "{}"}
    for evidence, expected in [
        ([backtest, mismatch, technicals], "matching walk-forward"),
        ([backtest, walk, stale], "technical snapshot through 2024-11-29"),
        ([backtest, walk, {**technicals, "args": {"symbol": "SPY"}}], "technical snapshot"),
        ([backtest, walk, {**technicals, "ok": False}], "technical snapshot"),
        ([broken, walk, technicals], "verified backtest"),
    ]:
        ideas, summary = desk_post.postprocess(ideas_to_review, evidence_steps=evidence, **settings)
        assert expected in ideas[0]["rejected_reason"]
        assert "computed" not in ideas[0] and summary["computed"] == 0
