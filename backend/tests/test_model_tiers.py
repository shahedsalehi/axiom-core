"""Model tiers: the review pass may run cheap; decisions do not.

The seam (`quick_config()` / `AXIOM_QUICK_MODEL`) existed but nothing used it in the runner, so
a brief paid main-model prices for a critic pass. The tests pin both halves: the critic uses the
quick tier when configured, and the debate/triad keep the main client on purpose.
"""

from __future__ import annotations

import pytest

from app.agent import runner as runner_mod
from app.agent.config import AgentConfig
from app.agent.store import SessionStore


class _Client:
    def __init__(self, model: str) -> None:
        self.model = model
        self.api = "fake"


@pytest.fixture
def made(monkeypatch):
    calls: list[str] = []

    def _make(cfg):
        model = cfg.model()
        calls.append(model)
        return _Client(model)

    monkeypatch.setattr(runner_mod, "make_client", _make)
    return calls


def _runner(tmp_path, cfg: AgentConfig) -> runner_mod.AgentRunner:
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o", "kind": "research"})
    return runner_mod.AgentRunner(cfg, store, sid)


def test_without_a_quick_model_the_review_uses_the_main_client(tmp_path, made, monkeypatch):
    monkeypatch.delenv("AXIOM_QUICK_MODEL", raising=False)
    monkeypatch.delenv("AXIOM_QUICK_PROVIDER", raising=False)
    r = _runner(tmp_path, AgentConfig())
    assert r.cheap_client() is r.client


def test_a_configured_quick_model_gets_its_own_client(tmp_path, made, monkeypatch):
    monkeypatch.setenv("AXIOM_QUICK_MODEL", "tiny-model")
    r = _runner(tmp_path, AgentConfig())
    cheap = r.cheap_client()
    assert cheap is not r.client
    assert cheap.model == "tiny-model"
    # Cached: calling twice must not build a second client.
    assert r.cheap_client() is cheap


def test_the_debate_and_triad_stay_on_the_main_model():
    """A cheap model in a decision pass changes what the desk does, not just its bill."""
    import inspect

    source = inspect.getsource(runner_mod.AgentRunner)
    assert "run_risk_triad(self.client" in source
    assert "run_debate(\n                self.client" in source
    assert "run_critic(self.cheap_client()" in source


def test_a_broken_quick_target_falls_back_to_the_main_client(tmp_path, monkeypatch):
    monkeypatch.setenv("AXIOM_QUICK_MODEL", "tiny-model")

    def _boom(cfg):
        raise RuntimeError("no such provider")

    monkeypatch.setattr(runner_mod, "make_client", lambda cfg: _Client("main"))
    r = _runner(tmp_path, AgentConfig())
    monkeypatch.setattr(runner_mod, "make_client", _boom)
    assert r.cheap_client() is r.client
