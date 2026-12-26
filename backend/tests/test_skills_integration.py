"""Activation, end to end: a skill changes what the model is offered.

The unit tests prove the policy; these prove the two loops apply it. The failure they guard
against is silent: a `use_skill` call that returns a beautiful procedure while the model keeps
the full 62-tool surface, so the procedure's "use only these tools" is a suggestion rather
than a contract.
"""

from __future__ import annotations

import pytest

from app.agent import chat as chat_mod
from app.agent.config import AgentConfig
from app.agent.runner import AgentRunner
from app.agent.store import SessionStore
from app.jobs import store as job_store_mod
from app.skills.store import skill_store


@pytest.fixture(autouse=True)
def _indexed():
    skill_store().refresh()


class ScriptedClient:
    """A model client that records the tools offered on each call."""

    provider = "fake"
    model = "fake-1"

    def __init__(self, replies: list[dict]) -> None:
        self.replies = list(replies)
        self.tools: list[list[str]] = []
        self.messages: list[list[dict]] = []

    def chat(self, messages, tools=None):
        self.tools.append([t.get("name") for t in (tools or [])])
        self.messages.append([dict(m) for m in messages])
        return self.replies.pop(0) if self.replies else {"content": ""}


def _names(schemas) -> set[str]:
    return {s["name"] for s in schemas}


# ------------------------------------------------------------------- runner --


def test_runner_narrows_after_activating_a_skill(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    runner = AgentRunner(AgentConfig(path=tmp_path / "cfg.json"), store, sid)

    full = _names(runner._skill_tools())
    assert "backtest" in full

    runner._activate_skill(
        {
            "activate": "triage-morning-brief",
            "slug": "triage-morning-brief",
            "allowed_tools": ["list_runs", "diagnose_run", "session_report", "report_status"],
        }
    )
    narrowed = _names(runner._skill_tools())
    assert "backtest" not in narrowed
    assert {"list_runs", "diagnose_run"} <= narrowed
    # Progressive disclosure survives inside an active skill.
    assert {"read_skill", "read_skill_file"} <= narrowed
    assert runner.active_skills == ["triage-morning-brief"]


def test_runner_records_and_persists_the_activation(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    runner = AgentRunner(AgentConfig(path=tmp_path / "cfg.json"), store, sid)
    runner._activate_skill(
        {"activate": "triage-morning-brief", "allowed_tools": ["list_runs"]}
    )
    doc = store.get(sid)
    assert doc["active_skills"] == ["triage-morning-brief"]
    assert doc["skill_set_hash"]
    assert any(e.get("type") == "skill" for e in doc["events"])


def test_runner_activation_is_idempotent(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "t", "objective": "o"})
    runner = AgentRunner(AgentConfig(path=tmp_path / "cfg.json"), store, sid)
    payload = {"activate": "triage-morning-brief", "allowed_tools": ["list_runs"]}
    runner._activate_skill(payload)
    before = len(runner.messages)
    runner._activate_skill(payload)
    assert runner.active_skills == ["triage-morning-brief"]
    assert len(runner.messages) == before


# --------------------------------------------------------------------- chat --


def test_chat_preactivated_skill_narrows_the_first_request(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "chat", "objective": "x"})
    client = ScriptedClient([{"content": "here is the triage"}])

    turn = chat_mod.chat_turn(
        sid,
        "triage this morning's brief",
        client=client,
        store=store,
        skills=["triage-morning-brief"],
    )

    assert turn.reply == "here is the triage"
    assert turn.active_skills == ["triage-morning-brief"]
    offered = set(client.tools[0])
    assert "list_runs" in offered
    assert "backtest" not in offered
    assert store.get(sid)["active_skills"] == ["triage-morning-brief"]


def test_chat_a_use_skill_call_narrows_the_next_round(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "chat", "objective": "x"})
    client = ScriptedClient(
        [
            {"tool_calls": [{"name": "use_skill", "args": {"slug": "triage-morning-brief"}}]},
            {"content": "diagnosed"},
        ]
    )

    turn = chat_mod.chat_turn(sid, "figure out the failed brief", client=client, store=store)

    assert len(client.tools) == 2
    assert "backtest" in client.tools[0]
    assert "backtest" not in client.tools[1]
    assert "list_runs" in client.tools[1]
    assert turn.active_skills == ["triage-morning-brief"]
    # The narrowing was persisted, so a resumed conversation still knows.
    assert store.get(sid)["active_skills"] == ["triage-morning-brief"]


def test_chat_reports_an_activation_that_fails(tmp_path):
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "chat", "objective": "x"})
    client = ScriptedClient([{"content": "ok"}])

    turn = chat_mod.chat_turn(
        sid, "use the ghost skill", client=client, store=store, skills=["no-such-skill"]
    )
    assert turn.reply == "ok"
    # The model is told plainly rather than silently continuing as if it had the procedure.
    sent = "\n".join(str(m.get("content")) for m in client.messages[0])
    assert "could not be activated" in sent
    assert "no such skill" in sent
    assert turn.active_skills == []


# ------------------------------------------------------- the control plane (P3) --


def test_a_long_report_reaches_the_model_whole(tmp_path):
    """The bug: an 18 KB brief was cut to 4 KB by the chat's tool-result cap.

    `session_report` declared a larger result budget (24 KB), and the loop must honour it —
    otherwise the model tells the user, correctly, that the rest of the report "isn't
    exposed" to it, while the tool had returned every character.
    """
    store = SessionStore(root=tmp_path / "sessions")
    brief = store.create({"title": "Long brief", "objective": "o", "kind": "morning"})
    body = "".join(f"line {i:05d} of the brief\n" for i in range(600))
    assert len(body) > 12_000
    store.update(brief, report=body, status="done")

    sid = store.create({"title": "chat", "objective": "x", "kind": "chat"})
    client = ScriptedClient(
        [
            {"tool_calls": [{"name": "session_report", "args": {"session_id": brief}}]},
            {"content": "read it"},
        ]
    )
    chat_mod.chat_turn(sid, "read the brief", client=client, store=store)

    results = [m for m in client.messages[1] if m.get("role") == "result"]
    assert results, "the tool result was never embedded"
    embedded = results[-1]["content"]
    assert len(embedded) > 11_000, (
        f"the report was cut to {len(embedded)} chars; the per-tool budget was not applied"
    )
    assert "line 00599 of the brief" in embedded, "the end of the report never reached the model"


def test_an_ordinary_tool_result_keeps_the_small_default():
    """The larger budget is per tool, not a global loosening of the chat context."""
    # `list_skills` returns a small payload; the cap must not have moved for everything.
    from app.capabilities.policy import result_chars_for

    assert result_chars_for("list_skills", 4000) == 4000
    assert result_chars_for("session_report", 4000) == 24_000


def test_a_chat_turn_can_create_a_skill(tmp_path):
    """The whole point of P3: "write yourself a procedure" works from a conversation."""
    from app.agent.config import AgentConfig

    AgentConfig().update({"self_config": "skills"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "chat", "objective": "x"})
    client = ScriptedClient(
        [
            {
                "tool_calls": [
                    {
                        "name": "skill_create",
                        "args": {
                            "slug": "from-chat",
                            "name": "From chat",
                            "description": "A procedure written in a conversation.",
                            "body": "1. Do the thing.",
                            "tags": ["ops"],
                        },
                    }
                ]
            },
            {"content": "Created from-chat."},
        ]
    )

    turn = chat_mod.chat_turn(sid, "write yourself a procedure for this", client=client, store=store)

    assert turn.reply == "Created from-chat."
    doc = skill_store().get("from-chat")
    assert doc is not None
    assert doc["frontmatter"]["description"] == "A procedure written in a conversation."
    # and the tool call is in the turn's audit-visible trace
    assert [c["tool"] for c in turn.tool_calls] == ["skill_create"]


def test_a_chat_turn_can_schedule_a_job(tmp_path):
    from app.agent.config import AgentConfig

    AgentConfig().update({"self_config": "jobs"})
    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "chat", "objective": "x"})
    client = ScriptedClient(
        [
            {
                "tool_calls": [
                    {
                        "name": "job_create",
                        "args": {
                            "name": "Weekday brief",
                            "job_kind": "report",
                            "report_kind": "morning",
                            "schedule_kind": "cron",
                            "schedule_expr": "0 13 * * 1-5",
                            "timezone": "America/New_York",
                        },
                    }
                ]
            },
            {"content": "Scheduled."},
        ]
    )

    chat_mod.chat_turn(sid, "run the brief weekdays at 7am", client=client, store=store)
    rows = job_store_mod.job_store().list()
    assert len(rows) == 1
    assert rows[0]["schedule_expr"] == "0 13 * * 1-5"
    assert rows[0]["name"] == "Weekday brief"
