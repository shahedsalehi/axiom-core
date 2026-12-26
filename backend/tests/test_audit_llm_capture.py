"""LLM call capture (feature #91) — the ledger's most valuable rows.

The contract these tests pin:

- **every attempt gets a row**, including a transport failure and a 429 that is
  retried, so "why did this take 40 minutes" is answerable;
- the row carries the *exact* request and response (redacted, capped);
- usage is normalized across the three provider shapes, and a provider that
  reports nothing gets a flagged estimate rather than a silent zero;
- cost is computed for a priced model and never invented for an unknown one;
- the rendered system prompt is hashed, which is how a prompt version is later
  tied to an output;
- an unattributed call still records.
"""

from __future__ import annotations

import json

import pytest

from app.agent import llm as llm_mod
from app.agent.config import AgentConfig, MemberConfig
from app.agent.llm import (
    AnthropicClient,
    GeminiClient,
    OpenAIClient,
    reset_pacing,
)
from app.audit.store import AuditStore, sha16


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A fresh ledger per test, wired into the module-level factory."""
    s = AuditStore(db_path=tmp_path / "axiom.db")
    # Patch BOTH bindings (see test_audit_api for why) and drop the cached
    # instance so nothing built before the patch survives.
    from app.audit import store as store_mod
    from app import audit as audit_pkg

    monkeypatch.setattr(store_mod, "audit_store", lambda: s)
    monkeypatch.setattr(audit_pkg, "audit_store", lambda: s)
    store_mod.reset_store()
    reset_pacing()
    return s


class FakeResponse:
    """Minimal stand-in for ``requests.Response``."""

    def __init__(self, status_code: int, payload, headers: dict | None = None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        if isinstance(self._payload, str):
            raise ValueError("not json")
        return self._payload

    @property
    def text(self) -> str:
        return self._payload if isinstance(self._payload, str) else json.dumps(self._payload)


def _cfg(provider="openai", **kw):
    cfg = MemberConfig(provider=provider, model=kw.pop("model", "gpt-4o-mini"), **kw)
    return cfg


# ------------------------------------------------------------ happy path --


def test_one_row_per_successful_call(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(
            200,
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": '{"tool": {"name": "backtest", "args": {"symbol": "SPY"}}}',
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1200, "completion_tokens": 40, "total_tokens": 1240},
            },
        ),
    )
    tools = [
        {"name": "backtest", "description": "run one",
         "parameters": {"type": "object", "properties": {}}}
    ]
    client = OpenAIClient(_cfg())
    client.chat(
        [{"role": "system", "content": "you are the desk"}, {"role": "user", "content": "go"}],
        tools,
    )

    rows = store.list_calls()
    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "openai"
    assert row["model"] == "gpt-4o-mini"
    assert row["api"] == "openai"
    assert row["status"] == 200
    assert row["ok"] is True
    assert row["attempt"] == 1
    assert row["tokens_prompt"] == 1200
    assert row["tokens_completion"] == 40
    assert row["tokens_total"] == 1240
    assert row["tokens_estimated"] is False
    assert row["cost_usd"] > 0
    assert row["finish_reason"] == "stop"
    assert row["duration_ms"] >= 0
    assert row["n_tool_calls"] >= 1
    # The rendered system prompt is hashed — this is the prompt→output link that
    # later lets the Prompt Studio say "version 4 produced this report".
    expected_system = OpenAIClient(_cfg())._build_messages(
        [{"role": "system", "content": "you are the desk"}], tools
    )[0]["content"]
    assert row["system_sha"] == sha16(expected_system)
    assert "you are the desk" in expected_system
    # ...and the hash is of the FULL outgoing prompt (tool protocol included),
    # not merely of the caller's template text.
    assert row["system_sha"] != sha16("you are the desk")


def test_request_and_response_bodies_are_verbatim(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "hello there"}}]}),
    )
    OpenAIClient(_cfg()).chat([{"role": "user", "content": "ping"}], [])
    full = store.get_call(store.list_calls()[0]["id"])
    sent = full["request"]
    assert sent["model"] == "gpt-4o-mini"
    assert any("ping" in str(m.get("content")) for m in sent["messages"])
    assert full["response"]["choices"][0]["message"]["content"] == "hello there"


# --------------------------------------------------------------- retries --


def test_a_failed_transport_attempt_is_still_recorded(store, monkeypatch):
    import requests

    def boom(*_a, **_k):
        raise requests.ConnectionError("connection reset by peer")

    monkeypatch.setattr("app.agent.llm.requests.post", boom)
    monkeypatch.setattr("app.agent.llm.MAX_LLM_ATTEMPTS", 2)
    monkeypatch.setattr("app.agent.llm.time.sleep", lambda *_a: None)

    with pytest.raises(llm_mod.LLMError):
        OpenAIClient(_cfg()).chat([{"role": "user", "content": "go"}], [])

    rows = store.list_calls()
    assert len(rows) == 2  # one row per attempt, both failures
    assert all(r["ok"] is False for r in rows)
    assert all(r["status"] == 0 for r in rows)
    assert "ConnectionError" in rows[0]["error"]
    assert {r["attempt"] for r in rows} == {1, 2}


def test_the_llm_timeout_is_the_configured_default(store, monkeypatch):
    """A local model can legitimately take longer than 240s to answer.

    The client used to hard-code ``timeout=240``; three read timeouts failed a
    whole research run while the server was still generating. The default is now
    15 minutes, and a config can override it.
    """
    seen = {}

    def post(*_a, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        return FakeResponse(200, {"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr("app.agent.llm.requests.post", post)
    OpenAIClient(_cfg()).chat([{"role": "user", "content": "go"}], [])
    assert seen["timeout"] == llm_mod.DEFAULT_LLM_TIMEOUT_S == 900.0


def test_429_then_success_is_two_rows(store, monkeypatch):
    calls = {"n": 0}

    def post(*_a, **_k):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeResponse(429, "rate limited, retry in 1s", {"Retry-After": "1"})
        return FakeResponse(200, {"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr("app.agent.llm.requests.post", post)
    monkeypatch.setattr("app.agent.llm.time.sleep", lambda *_a: None)

    OpenAIClient(_cfg()).chat([{"role": "user", "content": "go"}], [])

    rows = store.list_calls()
    assert len(rows) == 2
    by_attempt = {r["attempt"]: r for r in rows}
    assert by_attempt[1]["status"] == 429 and by_attempt[1]["ok"] is False
    assert by_attempt[2]["status"] == 200 and by_attempt[2]["ok"] is True


def test_daily_quota_fails_fast_and_is_recorded(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(
            429, '{"error": {"message": "Quota exceeded ... per day quotaId GenerateRequestsPerDay"}}'
        ),
    )
    with pytest.raises(llm_mod.LLMError):
        GeminiClient(MemberConfig(provider="gemini", model="gemini-2.0-flash")).chat(
            [{"role": "user", "content": "go"}], []
        )
    rows = store.list_calls()
    assert len(rows) == 1
    assert rows[0]["status"] == 429


# ----------------------------------------------------------- pacing state --


def test_pacing_is_per_provider_not_global():
    """A 429 from one provider must not make a different provider wait.

    The original implementation used module-level globals, so a throttled Gemini
    call paced every LM Studio call too (and serialised the panel's parallel
    members through one counter).
    """
    from app.agent.llm import _PACING_GAP, _pacing_key, _throttled

    reset_pacing()
    gemini = {"api": "gemini", "base_url": "https://generativelanguage.googleapis.com",
              "model": "gemini-2.0-flash"}
    local = {"api": "openai", "base_url": "http://127.0.0.1:1234/v1", "model": "qwen"}
    _throttled(_pacing_key(gemini))
    assert _PACING_GAP.get(_pacing_key(gemini), 0.0) >= 12.0
    assert _PACING_GAP.get(_pacing_key(local), 0.0) == 0.0
    reset_pacing()
    assert _PACING_GAP == {}


def test_unattributed_call_still_records(store, monkeypatch):
    """No meta (a script, a test, an odd caller) must not lose the record."""
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]}),
    )
    # Call the transport directly, as a caller with no client metadata would.
    llm_mod._post_with_retry("http://x/v1/chat/completions", {"model": "m"}, {})
    rows = store.list_calls()
    assert len(rows) == 1
    assert rows[0]["model"] == ""
    assert rows[0]["status"] == 200


# ---------------------------------------------------------------- usage --


def test_anthropic_usage_shape(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(
            200,
            {
                "content": [{"type": "text", "text": "report"}],
                "usage": {"input_tokens": 800, "output_tokens": 200},
                "stop_reason": "end_turn",
            },
        ),
    )
    AnthropicClient(MemberConfig(provider="anthropic", model="claude-sonnet-4")).chat(
        [{"role": "user", "content": "go"}], []
    )
    row = store.list_calls()[0]
    assert row["tokens_prompt"] == 800
    assert row["tokens_completion"] == 200
    assert row["tokens_total"] == 1000
    assert row["tokens_estimated"] is False


def test_gemini_usage_shape(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(
            200,
            {
                "candidates": [{"content": {"parts": [{"text": "report"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 100,
                                  "totalTokenCount": 600},
            },
        ),
    )
    GeminiClient(MemberConfig(provider="gemini", model="gemini-2.0-flash")).chat(
        [{"role": "user", "content": "go"}], []
    )
    row = store.list_calls()[0]
    assert row["tokens_prompt"] == 500
    assert row["tokens_completion"] == 100
    assert row["tokens_total"] == 600


def test_local_server_without_usage_gets_a_flagged_estimate(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "y" * 400}}]}),
    )
    OpenAIClient(MemberConfig(provider="lmstudio", model="local-model")).chat(
        [{"role": "user", "content": "x" * 800}], []
    )
    row = store.list_calls()[0]
    assert row["tokens_estimated"] is True
    assert row["tokens_prompt"] > 0
    assert row["tokens_total"] > 0
    assert row["cost_usd"] == 0.0  # a local model is known-free, not unknown


def test_unknown_cloud_model_is_free_but_flagged(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]}),
    )
    OpenAIClient(MemberConfig(provider="openrouter", model="some/brand-new-model")).chat(
        [{"role": "user", "content": "go"}], []
    )
    row = store.list_calls()[0]
    assert row["cost_usd"] == 0.0
    assert row["tokens_estimated"] is True  # the reader can tell we do not know


# ------------------------------------------------------------ redaction --


def test_a_key_echoed_in_an_error_body_never_reaches_the_row(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(
            401, '{"error": {"message": "API key not valid: key=AIzaSyLEAKEDLEAKEDLEAKEDLEAKED12"}}'
        ),
    )
    client = GeminiClient(
        MemberConfig(provider="gemini", model="gemini-2.0-flash", api_key="AIzaSyREALKEYREALKEYREALKEY")
    )
    with pytest.raises(llm_mod.LLMError):
        client.chat([{"role": "user", "content": "go"}], [])

    row = store.get_call(store.list_calls()[0]["id"])
    blob = json.dumps(row)
    assert "AIzaSyLEAKEDLEAKEDLEAKEDLEAKED12" not in blob
    assert "AIzaSyREALKEYREALKEYREALKEY" not in blob
    # The Gemini client puts the key in the URL query string — also scrubbed.
    assert "key=AIzaSyREALKEY" not in blob
    assert row["key_id"] and len(row["key_id"]) == 12
    assert row["redactions"] >= 1
    # The error text survives (it is the diagnosis), only the secret is gone.
    assert "API key not valid" in row["error"]


def test_authorization_header_is_never_stored(store, monkeypatch):
    captured = {}

    def post(url, **kwargs):
        captured.update(kwargs)
        return FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]})

    monkeypatch.setattr("app.agent.llm.requests.post", lambda *a, **k: post(a[0], **k))
    OpenAIClient(
        MemberConfig(provider="openai", model="gpt-4o-mini", api_key="sk-abcdefghijklmnopqrstuvwxyz")
    ).chat([{"role": "user", "content": "go"}], [])

    # The header really was sent (so the call worked)...
    assert captured["headers"]["Authorization"].startswith("Bearer ")
    # ... but it is not in the ledger, because the payload capture is body-only
    # and the key is fingerprinted rather than stored.
    row = store.get_call(store.list_calls()[0]["id"])
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in json.dumps(row)


# ---------------------------------------------------------- llm.call() API --


def test_llm_call_stamps_the_role_on_the_row(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "critique"}}]}),
    )
    client = OpenAIClient(_cfg())
    llm_mod.call(client, [{"role": "user", "content": "review"}], [], role="critic")
    row = store.list_calls()[0]
    assert row["role"] == "critic"


def test_llm_call_records_exactly_one_row(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]}),
    )
    llm_mod.call(OpenAIClient(_cfg()), [{"role": "user", "content": "go"}], [], role="brief", round=3)
    assert store.count_calls() == 1
    row = store.list_calls()[0]
    assert row["round"] == 3


def test_llm_call_restores_the_previous_context(store, monkeypatch):
    from app.audit.context import audit_context, current_context_row

    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]}),
    )
    with audit_context(session_id="ses-1", role="brief"):
        llm_mod.call(OpenAIClient(_cfg()), [{"role": "user", "content": "go"}], [], role="critic")
        assert current_context_row()["role"] == "brief"
    rows = store.list_calls()
    assert rows[0]["session_id"] == "ses-1"
    assert rows[0]["role"] == "critic"


def test_llm_call_returns_the_client_reply_unchanged(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": '{"report": "done"}'}}]}),
    )
    reply = llm_mod.call(OpenAIClient(_cfg()), [{"role": "user", "content": "go"}], [])
    assert reply["report"] == "done"
    assert "raw" in reply


def test_prompt_identity_rides_on_the_reply(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]}),
    )
    reply = llm_mod.call(
        OpenAIClient(_cfg()), [{"role": "user", "content": "go"}], [],
        prompt_id="agent.system", prompt_version=4,
    )
    assert reply["prompt_id"] == "agent.system"
    assert reply["prompt_version"] == 4


# ------------------------------------------------------------ kill switch --


def test_audit_disabled_records_nothing(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]}),
    )
    monkeypatch.setenv("AXIOM_AUDIT_ENABLED", "0")
    reply = OpenAIClient(_cfg()).chat([{"role": "user", "content": "go"}], [])
    assert reply["report"] == "hi"  # the call still works
    assert store.count_calls() == 0


def test_a_broken_ledger_does_not_break_the_call(monkeypatch, tmp_path):
    """The single most important property: auditing is never load-bearing."""
    def explode(**_fields):
        raise RuntimeError("ledger is on fire")

    monkeypatch.setattr("app.audit.store.AuditStore.record_llm_call", explode)
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "still works"}}]}),
    )
    reply = OpenAIClient(_cfg()).chat([{"role": "user", "content": "go"}], [])
    assert reply["report"] == "still works"


# ------------------------------------------------------- timed_llm_call --


def test_timed_llm_call_records_even_when_the_body_raises(store):
    from app.audit import timed_llm_call
    from app.audit import _RECORD_LLM_PARAMS

    with pytest.raises(ValueError):
        with timed_llm_call(model="m", provider="openai", request={"a": 1}) as rec:
            rec["status"] = 500
            raise ValueError("kaboom")
    rows = store.list_calls()
    assert len(rows) == 1
    assert rows[0]["status"] == 500
    assert rows[0]["ok"] is False
    assert "ValueError" in rows[0]["error"]
    # the whitelist must stay in sync with the recorder's signature
    import inspect

    from app.audit import record_llm_call

    actual = set(inspect.signature(record_llm_call).parameters)
    assert _RECORD_LLM_PARAMS <= actual


def test_timed_llm_call_ignores_unknown_bookkeeping_keys(store):
    from app.audit import timed_llm_call

    with timed_llm_call(model="m", provider="openai") as rec:
        rec["my_own_note"] = "not a recorder parameter"
        rec["status"] = 200
    assert store.count_calls() == 1


# --------------------------------------------------------- attribution --


def test_mock_client_makes_no_network_call_but_still_works():
    """The mock provider short-circuits before the transport, so nothing is
    recorded — which is correct: there was no API call to audit."""
    client = llm_mod.make_client(MemberConfig(provider="mock", model="mock-1"))
    reply = client.chat([{"role": "result", "content": "x"}], [])
    assert isinstance(reply, dict)


def test_agent_config_client_records_provider_and_model(store, monkeypatch, tmp_path):
    """AgentConfig (not MemberConfig) must attribute just as precisely."""
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"provider": "openai", "model": "gpt-4o", "api_key": "sk-testkey1234567890"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]}),
    )
    client = OpenAIClient(AgentConfig(path=cfg_path))
    client.chat([{"role": "user", "content": "go"}], [])
    row = store.list_calls()[0]
    assert row["provider"] == "openai"
    assert row["model"] == "gpt-4o"
    assert row["key_id"] and row["key_id"] != "sk-testkey1234567890"


def test_non_json_error_page_is_recorded_as_text(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(502, "<html>bad gateway</html>"),
    )
    with pytest.raises(llm_mod.LLMError):
        OpenAIClient(_cfg()).chat([{"role": "user", "content": "go"}], [])
    row = store.get_call(store.list_calls()[0]["id"])
    assert "bad gateway" in str(row["response"])


def test_endpoint_and_base_url_are_recorded(store, monkeypatch):
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        lambda *a, **k: FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]}),
    )
    OpenAIClient(MemberConfig(provider="lmstudio", model="qwen")).chat(
        [{"role": "user", "content": "go"}], []
    )
    row = store.list_calls()[0]
    assert row["base_url"] == "http://127.0.0.1:1234/v1"
    assert row["endpoint"].endswith("/chat/completions")
