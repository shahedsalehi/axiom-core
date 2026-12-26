"""End-to-end attribution: a real research run lands in the ledger.

The unit suites prove the capture layer works in isolation. This one proves the
*wiring* — that running the agent fills the ledger with rows a human can read:
the session id on every row, the round number, the rendered system prompt hash,
and the HTTP calls a tool made underneath.

Uses the **mock provider with a stubbed transport**, so no network is involved
and the assertions are deterministic, while every layer in between (runner →
`llm.call` → `_post_with_retry` → audit store) is the real one.
"""

from __future__ import annotations

import json

import pytest

from app.agent.runner import run_agent
from app.agent.store import SessionStore
from app.audit.store import AuditStore


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    @property
    def text(self):
        return json.dumps(self._payload)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    store = AuditStore(db_path=tmp_path / "axiom.db")
    # Patch the DEFINING module's singleton. pp.audit re-exports it, but both
    # pp.audit.record_* and the /api/audit router call pp.audit.store.
    # audit_store() at request time, so that is the binding to replace. Also
    # drop the cached instance so nothing built before the patch survives.
    from app.audit import store as store_mod
    from app import audit as audit_pkg

    monkeypatch.setattr(store_mod, "audit_store", lambda: store)
    monkeypatch.setattr(audit_pkg, "audit_store", lambda: store)
    store_mod.reset_store()
    return store


def _scripted(payloads):
    """A transport that replies with each payload in turn (OpenAI shape)."""
    queue = list(payloads)

    def post(*_a, **_k):
        payload = queue.pop(0) if queue else {"choices": [{"message": {"content": '{"report": "end"}'}}]}
        return FakeResponse(payload)

    return post


def _tool_call(name: str, args: dict) -> dict:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"function": {"name": name, "arguments": json.dumps(args)}}
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 900, "completion_tokens": 30, "total_tokens": 930},
    }


def _report(text: str = "## Report\n\nDone.") -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": json.dumps({"report": text})}}],
        "usage": {"prompt_tokens": 1500, "completion_tokens": 200, "total_tokens": 1700},
    }


def test_a_real_run_fills_the_ledger_with_readable_rows(tmp_path, monkeypatch, ledger):
    """The point of the whole feature: read back what the agent actually did."""
    from app.agent.config import MemberConfig

    cfg = MemberConfig(provider="openai", model="gpt-4o-mini", api_key="sk-testtesttesttest",
                       max_rounds=4)
    sessions = SessionStore(root=tmp_path / "sessions")
    sid = sessions.create({"title": "attribution", "objective": "check the ledger"})

    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        _scripted([
            _tool_call("available_symbols", {}),
            _tool_call("strategy_catalog", {}),
            _report(),
        ]),
    )

    result = run_agent(cfg, sessions, sid)
    assert result["status"] == "done"

    rows = ledger.list_calls(session_id=sid)
    assert len(rows) >= 3, f"expected one row per LLM round, got {len(rows)}"

    # 1. Attribution: every row knows which session it belongs to...
    assert all(r["session_id"] == sid for r in rows)
    # 2. ...which pass it was. The research loop tags its rounds "brief", and the
    #    post-report critic pass (which every completed run makes) tags "critic" —
    #    so the ledger distinguishes the analysis from the review of it.
    assert {r["role"] for r in rows} == {"brief", "critic"}
    brief_rows = [r for r in rows if r["role"] == "brief"]
    assert len(brief_rows) >= 2
    # 3. ...and which round, so the run reads in order.
    assert sorted(r["round"] for r in brief_rows) == list(range(1, len(brief_rows) + 1))
    assert all(r["round"] == 0 for r in rows if r["role"] == "critic")
    # 4. Each row carries a real request and a real response.
    for row in rows:
        full = ledger.get_call(row["id"])
        assert full["request"]["messages"], "the outgoing conversation must be captured"
        assert full["response"], "the provider reply must be captured"
    # 5. The system prompt is pinned by hash — the prompt→output link.
    assert all(r["system_sha"] for r in rows)
    assert len({r["system_sha"] for r in rows}) >= 1
    # ...and the research loop's prompt hash is identical across its rounds, since
    # it is the same system prompt re-sent with a growing conversation.
    assert len({r["system_sha"] for r in brief_rows}) == 1
    # ...while the critic runs with its OWN prompt, so its hash differs — which is
    # exactly how the console can say "this paragraph was written under a
    # different prompt than that one".
    critic_sha = {r["system_sha"] for r in rows if r["role"] == "critic"}
    assert critic_sha and critic_sha.isdisjoint({r["system_sha"] for r in brief_rows})
    # 6. Tokens and cost come through, and measured is never confused with
    #    guessed: this script reports usage on every scripted reply, but the
    #    runner's final nudge is answered by the transport's unscripted fallback
    #    (which reports none), so exactly that row must be flagged as an estimate.
    assert all(r["tokens_total"] > 0 for r in rows)
    estimated = [r for r in rows if r["tokens_estimated"]]
    measured = [r for r in rows if not r["tokens_estimated"]]
    assert measured, "scripted replies report usage, so most rows are measured"
    assert len(estimated) <= 1, "only the unscripted fallback reply lacks usage"
    assert sum(r["cost_usd"] for r in rows) > 0
    # 7. The session cost roll-up reads without touching the bodies.
    cost = ledger.session_cost(sid)
    assert cost["calls"] == len(rows)
    assert cost["by_model"]["gpt-4o-mini"]["tokens"] == sum(r["tokens_total"] for r in rows)
    assert cost["by_role"]["brief"]["calls"] == len(brief_rows)


def test_attribution_does_not_leak_into_the_next_run(tmp_path, monkeypatch, ledger):
    """A run's session id must not stick to whatever runs next on this thread.

    The context is set with a token and reset in a ``finally``; if that ever
    regressed, an unattributed startup call would be filed under the last user's
    research session — a quiet, confusing kind of wrong.
    """
    from app.agent.config import MemberConfig
    from app.audit import record_llm_call
    from app.audit.context import current_context_row

    sessions = SessionStore(root=tmp_path / "sessions")
    first = sessions.create({"title": "one", "objective": "x"})
    monkeypatch.setattr("app.agent.llm.requests.post", _scripted([_report()]))
    run_agent(MemberConfig(provider="openai", model="gpt-4o-mini", max_rounds=1), sessions, first)

    # The run is over: the context is back to empty on this thread.
    assert current_context_row()["session_id"] == ""

    # An unattributed write afterwards therefore belongs to no session.
    record_llm_call(model="orphan", status=200)
    orphan = [r for r in ledger.list_calls() if r["session_id"] == ""]
    assert len(orphan) == 1
    assert orphan[0]["model"] == "orphan"


def test_the_mock_provider_records_nothing_because_it_makes_no_call(monkeypatch, ledger, tmp_path):
    """The mock client short-circuits before any transport — correctly unaudited."""
    from app.agent.config import MemberConfig

    sessions = SessionStore(root=tmp_path / "sessions")
    sid = sessions.create({"title": "mock", "objective": "x"})
    result = run_agent(MemberConfig(provider="mock", model="mock-1", max_rounds=3), sessions, sid)
    assert result["status"] in ("done", "error")
    assert ledger.count_calls() == 0


def test_the_timeline_reads_the_run_back_in_order(tmp_path, monkeypatch, ledger):
    """The console's data source: one typed, ordered array for one session."""
    from app.agent.config import MemberConfig

    sessions = SessionStore(root=tmp_path / "sessions")
    sid = sessions.create({"title": "timeline", "objective": "x"})
    monkeypatch.setattr(
        "app.agent.llm.requests.post",
        _scripted([_tool_call("available_symbols", {}), _report()]),
    )
    run_agent(MemberConfig(provider="openai", model="gpt-4o-mini", max_rounds=2), sessions, sid)

    entries = ledger.timeline(session_id=sid)
    assert entries, "the timeline must not be empty for a completed run"
    kinds = {e["kind"] for e in entries}
    assert "llm" in kinds
    # A completed run that produced no trade plan still records that as a decision:
    # "we looked and passed" is a result, and without the row it is
    # indistinguishable from a run that died before producing anything.
    assert "decision" in kinds
    no_trade = next(e for e in entries if e["kind"] == "decision")
    assert no_trade["decision_kind"] == "no_trade"
    # entries come back in real-time order
    assert [e["t"] for e in entries] == sorted(e["t"] for e in entries)
    # the research rounds are numbered in order within the timeline
    rounds = [e["round"] for e in entries if e["kind"] == "llm" and e["role"] == "brief"]
    assert rounds == sorted(rounds)
    assert rounds == list(range(1, len(rounds) + 1))


def test_a_secret_in_the_run_never_reaches_the_ledger(tmp_path, monkeypatch, ledger):
    """The key is in the Authorization header of every round; it must not be stored."""
    from app.agent.config import MemberConfig

    secret = "sk-abcdefghijklmnopqrstuvwxyz012345"
    sessions = SessionStore(root=tmp_path / "sessions")
    sid = sessions.create({"title": "secrets", "objective": "x"})
    monkeypatch.setattr("app.agent.llm.requests.post", _scripted([_report()]))
    run_agent(
        MemberConfig(provider="openai", model="gpt-4o-mini", api_key=secret, max_rounds=1),
        sessions,
        sid,
    )
    for row in ledger.list_calls(session_id=sid):
        full = ledger.get_call(row["id"])
        assert secret not in json.dumps(full)
        assert row["key_id"] and len(row["key_id"]) == 12
