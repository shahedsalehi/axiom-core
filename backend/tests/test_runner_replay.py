"""The conversation replay is actually written.

`AgentRunner._save_replay` used to call **itself**. The recursion error was swallowed by
the surrounding `except`, so no research run ever persisted a replay while the code
looked correct and the tests that exercised `SessionStore.set_replay` passed. This test
drives the runner method, which is the only thing that can catch that shape of bug.
"""

from __future__ import annotations

from app.agent.config import AgentConfig
from app.agent.runner import AgentRunner
from app.agent.store import SessionStore


def _runner(tmp_path) -> tuple[AgentRunner, SessionStore, str]:
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "replay", "objective": "prove it writes"})
    cfg = AgentConfig(path=tmp_path / "agent_config.json")
    return AgentRunner(cfg, store, sid), store, sid


def test_save_replay_persists_the_conversation(tmp_path):
    runner, store, sid = _runner(tmp_path)
    runner.messages = [
        {"role": "system", "content": "you are the desk"},
        {"role": "user", "content": "research AAPL"},
        {"role": "assistant", "content": '{"tool": {"name": "backtest"}}'},
    ]
    runner._save_replay()
    doc = store.get(sid)
    assert [m["role"] for m in doc["replay"]] == ["system", "user", "assistant"]
    assert doc["replay"][1]["content"] == "research AAPL"


def test_save_replay_is_idempotent(tmp_path):
    runner, store, sid = _runner(tmp_path)
    runner.messages = [{"role": "user", "content": "one"}]
    runner._save_replay()
    runner._save_replay()
    assert len(store.get(sid)["replay"]) == 1


def test_save_replay_never_raises_when_the_session_is_gone(tmp_path):
    """A missing session must not crash a run that is otherwise finishing."""
    runner, store, sid = _runner(tmp_path)
    store.delete(sid)
    runner.messages = [{"role": "user", "content": "x"}]
    runner._save_replay()  # no exception
