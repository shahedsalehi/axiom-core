"""Agent-settings hardening and the cheap-reflection seam.

Two behaviours that are security- or cost-relevant and therefore worth pinning:

- ``GET /api/agent/config`` must **not** return stored API keys on a normal page
  load. They ride along only for an explicit ``include_key=true`` (the Settings
  form's "reveal"). A credential on an ordinary response is the kind of thing that
  ends up in a proxy log or a screenshot.
- Reflection calls (``outcome_reflect``) can be pointed at a cheap model, and when
  they are not, nothing changes — the seam must be inert by default.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.agent.config import AgentConfig


@pytest.fixture
def agent_config(tmp_path, monkeypatch):
    """A private agent config file (never the real one — it holds API keys)."""
    path = tmp_path / "agent_config.json"
    path.write_text(
        json.dumps(
            {
                "provider": "gemini",
                "model": "gemini-2.0-flash",
                "api_key": "AIzaSySTOREDKEYSTOREDKEYSTORED1",
                "finnhub_api_key": "finnhub-secret-value-1234",
                "max_rounds": 16,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AXIOM_AGENT_CONFIG", str(path))
    return AgentConfig(path=path)


@pytest.fixture
def client(agent_config, monkeypatch):
    # Import inside the fixture: conftest sets AXIOM_AUTH_ENABLED=0, and a
    # module-level import of app.main would build the middleware too early.
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "0")
    import app.main as main

    monkeypatch.setattr(main, "agent_cfg", agent_config, raising=False)
    from app.main import app

    return TestClient(app)


# ------------------------------------------------------- config key exposure --


def test_config_omits_keys_by_default(client):
    body = client.get("/api/agent/config").json()
    assert body["api_key"] == ""
    assert body["finnhub_api_key"] == ""
    # ...but the form can still tell that a key IS configured
    assert body["api_key_set"] is True
    assert body["finnhub_api_key_set"] is True
    # and the raw response must not contain the secret anywhere
    text = client.get("/api/agent/config").text
    assert "AIzaSySTOREDKEYSTOREDKEYSTORED1" not in text
    assert "finnhub-secret-value-1234" not in text


def test_config_reveals_keys_only_when_asked(client):
    body = client.get("/api/agent/config?include_key=true").json()
    assert body["api_key"] == "AIzaSySTOREDKEYSTOREDKEYSTORED1"
    assert body["finnhub_api_key"] == "finnhub-secret-value-1234"


def test_config_explicitly_false_still_hides(client):
    for query in ("?include_key=false", "?include_key=0"):
        body = client.get(f"/api/agent/config{query}").json()
        assert body["api_key"] == "", f"{query} leaked the key"


def test_an_empty_include_key_is_rejected_not_treated_as_true(client):
    """`?include_key=` must not be read as "yes" — FastAPI rejects the empty value."""
    r = client.get("/api/agent/config?include_key=")
    assert r.status_code == 422, "an empty include_key was accepted"
    assert "AIzaSySTOREDKEYSTOREDKEYSTORED1" not in r.text


def test_public_defaults_to_hiding(agent_config):
    """The model layer is the backstop: `public()` must default to safe."""
    assert agent_config.public()["api_key"] == ""
    assert agent_config.public(include_key=True)["api_key"]


def test_a_partial_save_keeps_the_provider_address(agent_config):
    """Changing one unrelated setting must not reset base_url/model.

    The fields were read with ``patch.get(...) or ""``, so a patch that omitted them looked
    like "clear it" and fell back to the provider preset — for a `custom` provider that is
    ``http://127.0.0.1:8080/v1``, which cannot work from a container. The agent's own
    ``config_set`` tool is exactly such a partial save.
    """
    agent_config.update(
        {"provider": "custom", "base_url": "http://host.example:8080/v1", "model": "my-model"}
    )
    agent_config.update({"temperature": 0.25})
    fresh = type(agent_config)(path=agent_config.path)
    assert fresh.base_url() == "http://host.example:8080/v1"
    assert fresh.model() == "my-model"
    assert fresh.temperature() == 0.25


def test_an_explicit_empty_address_still_falls_back_to_the_preset(agent_config):
    """Switching providers clears the field in the UI and expects the new preset."""
    # `custom` has no preset URL (the user must supply one), so use a provider that does.
    agent_config.update({"provider": "lmstudio", "base_url": "", "model": ""})
    fresh = type(agent_config)(path=agent_config.path)
    assert fresh.base_url() == "http://127.0.0.1:1234/v1"
    assert fresh.model()


# --------------------------------------------------------- cheap reflection --


def test_quick_config_is_the_main_config_when_unset(agent_config, monkeypatch):
    """Inert by default: an unconfigured seam must change nothing."""
    monkeypatch.delenv("AXIOM_QUICK_PROVIDER", raising=False)
    monkeypatch.delenv("AXIOM_QUICK_MODEL", raising=False)
    assert agent_config.quick_configured() is False
    assert agent_config.quick_config() is agent_config


def test_quick_config_switches_to_a_local_model(agent_config, monkeypatch):
    monkeypatch.delenv("AXIOM_QUICK_PROVIDER", raising=False)
    monkeypatch.delenv("AXIOM_QUICK_MODEL", raising=False)
    agent_config.data["quick_provider"] = "lmstudio"
    agent_config.data["quick_model"] = "qwen3-8b"

    assert agent_config.quick_configured() is True
    quick = agent_config.quick_config()
    assert quick.provider() == "lmstudio"
    assert quick.model() == "qwen3-8b"
    # a local provider never carries the premium provider's credential
    assert quick.api_key() == ""
    assert quick.max_rounds() == 1  # a reflection is one call


def test_quick_config_never_carries_another_providers_key(agent_config, monkeypatch):
    """Sending one provider's key to a different provider would be a leak."""
    monkeypatch.delenv("AXIOM_QUICK_PROVIDER", raising=False)
    monkeypatch.delenv("AXIOM_QUICK_MODEL", raising=False)
    # The main config holds a Gemini key; the quick target is a different cloud.
    agent_config.data["quick_provider"] = "openai"
    agent_config.data["quick_model"] = "gpt-4o-mini"
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    quick = agent_config.quick_config()
    assert quick.provider() == "openai"
    assert quick.api_key() == ""  # never the Gemini key


def test_quick_env_overrides_the_stored_value(agent_config, monkeypatch):
    agent_config.data["quick_provider"] = "lmstudio"
    agent_config.data["quick_model"] = "stored-model"
    monkeypatch.setenv("AXIOM_QUICK_PROVIDER", "ollama")
    monkeypatch.setenv("AXIOM_QUICK_MODEL", "env-model")
    assert agent_config.quick_provider() == "ollama"
    assert agent_config.quick_model() == "env-model"


def test_config_update_persists_the_quick_target(agent_config, monkeypatch):
    agent_config.update({"quick_provider": "lmstudio", "quick_model": "small-model"})
    reloaded = AgentConfig(path=agent_config.path)
    assert reloaded.quick_provider() == "lmstudio"
    assert reloaded.quick_model() == "small-model"
    assert reloaded.public()["quick_configured"] is True


def test_reflection_uses_the_quick_target(agent_config, monkeypatch):
    """The seam is only useful if the reflection call actually routes through it."""
    monkeypatch.delenv("AXIOM_QUICK_PROVIDER", raising=False)
    monkeypatch.delenv("AXIOM_QUICK_MODEL", raising=False)
    agent_config.data["quick_provider"] = "mock"
    agent_config.data["quick_model"] = "mock-1"
    monkeypatch.setattr("app.agent.config.AgentConfig", lambda *a, **k: agent_config)

    from app.agent import outcomes

    seen: dict = {}

    def fake_make_client(cfg):
        seen["provider"] = cfg.provider()

        class _Client:
            api = "mock"

            def chat(self, messages, tools):
                return {"report": "a lesson"}

        return _Client()

    monkeypatch.setattr("app.agent.llm.make_client", fake_make_client)
    text = outcomes.reflect_on_outcome({"symbol": "SPY", "side": "long"}, {"hit": True})
    assert text == "a lesson"
    assert seen["provider"] == "mock"  # routed to the cheap target, not the main one
