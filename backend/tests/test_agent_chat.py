"""Phase 0: the conversational turn, its stream, and its audit trail.

Every test here exists because the corresponding failure mode is silent. A chat turn that does not
remember the previous turn still returns a confident answer; a turn whose LLM calls are
unattributed still answers, and only shows up later as "No replay available" in the Console.
"""

from __future__ import annotations

import json

import pytest

from app.agent import chat as chat_mod
from app.agent.store import session_store, steps_with_ids
# Resolve the ledger through the MODULE, not a by-value import: conftest patches
# `app.audit.store.audit_store` at call time, and a frozen pointer would silently read the
# real database (which shows up as an EMPTY read, not an error).
from app.audit import store as audit_store_mod


class Recording:
    """A model client that ALSO writes to the audit ledger.

    The real capture happens inside the transport layer (`_post_with_retry`), which a scripted
    client bypasses. Recording here reproduces the production path faithfully -- in particular the
    row's `session_id` comes from the ambient audit context, not from an argument, which is the
    coupling that made the original bug invisible to review.
    """

    provider = "fake"
    model = "fake-1"

    def __init__(self, replies: list[dict]):
        self.replies = list(replies)
        self.seen: list[list[dict]] = []

    def chat(self, messages, tools=None):
        self.seen.append([dict(m) for m in messages])
        reply = self.replies.pop(0) if self.replies else {"content": ""}
        audit_store_mod.audit_store().record_llm_call(
            provider=self.provider,
            model=self.model,
            request={"messages": messages},
            response={"choices": [{"message": {"content": reply.get("content") or ""}}]},
            ok=True,
            prompt_id="agent.system",
            prompt_version=0,
        )
        return reply


@pytest.fixture
def client():
    """A TestClient over the real app.

    `conftest.py` isolates stores but does not provide a client, so every API test module builds
    its own -- this one included.
    """
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


@pytest.fixture(autouse=True)
def store():
    """The isolated session store, with its schema guaranteed.

    The per-test database is created lazily by whoever reaches it first, so the schema is ensured
    here rather than relying on some other module having done it. Without this, a test whose first
    database access is an assertion can see `no such table: agent_sessions`.
    """
    from app.core import db

    db.init_db(None)
    return session_store()


@pytest.fixture
def sid(store) -> str:
    return chat_mod.open_chat_session(first_message="first question", store=store)


def _find(sid: str) -> dict:
    """The created session's summary row.

    `list()` returns every session in the isolated database, so lookups match on the id rather than
    taking the first row.
    """
    for row in session_store().list():
        if row["id"] == sid:
            return row
    raise AssertionError(f"session {sid} is not in the list")


def _get(sid: str) -> dict:
    """The full session document, with a readable failure instead of an AttributeError."""
    doc = session_store().get(sid)
    assert doc is not None, f"session {sid} could not be read back"
    return doc


# ------------------------------------------------------------------ a turn happens


def test_a_turn_answers(sid):
    turn = chat_mod.chat_turn(sid, "hello", client=Recording([{"content": "Hi."}]), store=session_store())
    assert turn.ok
    assert turn.reply == "Hi."


def test_a_turn_creates_a_chat_session_when_asked_directly(store):
    sid = chat_mod.open_chat_session(first_message="what is the regime?", store=store)
    assert sid
    assert store.get(sid) is not None, "the session was not persisted"
    row = _find(sid)
    assert row["kind"] == "chat"


def test_the_session_reads_as_running_until_the_turn_finishes(sid):
    """`create()` hardcodes `queued`; a live conversation must not look queued.

    A finished chat writes `done` as of P0 — research already did, and two spellings of
    "finished" meant a filter on `done` silently excluded every chat.
    """
    row = _find(sid)
    assert row["status"] == "running"
    chat_mod.chat_turn(sid, "hi", client=Recording([{"content": "hello"}]), store=session_store())
    row = _find(sid)
    assert row["status"] == "done"


def test_a_turn_records_tool_calls(sid):
    client = Recording(
        [
            {"tool_calls": [{"name": "get_economy_state", "args": {"detail_level": "full_macro"}}]},
            {"content": "GOLDILOCKS."},
        ]
    )
    turn = chat_mod.chat_turn(sid, "what is the regime?", client=client, store=session_store())
    assert turn.ok
    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0]["tool"] == "get_economy_state"
    assert turn.to_dict()["tool_call_count"] == 1


# ----------------------------------------------- memory: the whole point of a turn


def test_a_turn_sees_the_previous_turn():
    """Without ledger reconstruction every turn starts blank, which still *looks* fine."""
    sid = chat_mod.open_chat_session(first_message="q1", store=session_store())
    chat_mod.chat_turn(
        sid, "what is the US regime?", client=Recording([{"content": "GOLDILOCKS, 85%."}])
    , store=session_store())

    second = Recording([{"content": "Canada follows."}])
    chat_mod.chat_turn(sid, "and Canada?", client=second, store=session_store())

    assert second.seen, "the model was never called"
    joined = " ".join(str(m.get("content") or "") for m in second.seen[0])
    assert "what is the US regime?" in joined, "the previous question was not carried forward"
    assert "GOLDILOCKS" in joined, "the previous answer was not carried forward"
    assert "and Canada?" in joined


def test_the_second_turn_sends_a_coherent_exchange():
    sid = chat_mod.open_chat_session(first_message="q1", store=session_store())
    chat_mod.chat_turn(sid, "first", client=Recording([{"content": "one"}]), store=session_store())
    second = Recording([{"content": "two"}])
    chat_mod.chat_turn(sid, "second", client=second, store=session_store())
    roles = [m["role"] for m in second.seen[0]]
    assert roles[0] == "system", roles
    assert "user" in roles and "assistant" in roles
    # The newest message is last.
    assert second.seen[0][-1]["role"] == "user"


def test_history_is_read_from_the_ledger(sid):
    chat_mod.chat_turn(sid, "one", client=Recording([{"content": "first answer"}]), store=session_store())
    history = chat_mod.chat_history(sid)
    assert history, "history must be reconstructable"
    assert history[0]["role"] == "system"
    assert any(m.get("role") == "user" for m in history)


def test_history_keeps_every_user_turn(sid):
    """Anchoring on the oldest request dropped every user message after the first turn.

    The model then saw its own answers without the questions, which is how a follow-up reads as
    "it didn't understand what I was replying to".
    """
    chat_mod.chat_turn(sid, "ONE", client=Recording([{"content": "a1"}]), store=session_store())
    chat_mod.chat_turn(sid, "TWO", client=Recording([{"content": "a2"}]), store=session_store())
    third = Recording([{"content": "a3"}])
    chat_mod.chat_turn(sid, "THREE", client=third, store=session_store())

    history = " | ".join(str(m.get("content")) for m in chat_mod.chat_history(sid))
    assert "ONE" in history and "TWO" in history and "THREE" in history
    sent = " | ".join(str(m.get("content")) for m in third.seen[0])
    assert "TWO" in sent, "the middle user turn was not sent to the model"


def test_chat_transcript_keeps_every_user_turn(sid):
    """The UI transcript is the session's own event log, not the ledger's tool traffic."""
    chat_mod.chat_turn(sid, "ONE", client=Recording([{"content": "a1"}]), store=session_store())
    chat_mod.chat_turn(sid, "TWO", client=Recording([{"content": "a2"}]), store=session_store())
    doc = session_store().get(sid) or {}
    assert doc.get("events"), "chat_turn did not write user/assistant events"
    transcript = chat_mod.chat_transcript(sid, store=session_store())
    contents = [m["content"] for m in transcript]
    assert "ONE" in contents and "TWO" in contents
    assert [m["role"] for m in transcript[:2]] == ["user", "assistant"]


def test_merge_user_turns_puts_a_lost_question_before_its_answer():
    from app.agent.conversation import merge_user_turns

    history = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "ONE"},
        {"role": "assistant", "content": "a1"},
        {"role": "assistant", "content": "a2"},
    ]
    transcript = [
        {"role": "user", "content": "ONE"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "TWO"},
        {"role": "assistant", "content": "a2"},
    ]
    merged = merge_user_turns(history, transcript)
    assert [m["content"] for m in merged] == ["s", "ONE", "a1", "TWO", "a2"]


def test_history_is_empty_rather_than_wrong_without_a_ledger():
    """A session with no attributed calls must say so, not invent a conversation."""
    sid = chat_mod.open_chat_session(first_message="no calls", store=session_store())
    assert chat_mod.chat_history(sid) == []


# ------------------------------------------------------- attribution (the silent bug)


def test_llm_calls_are_attributed_to_the_session(sid):
    """The ledger derives session_id from the ambient audit context.

    `chat_turn` must therefore run inside `audit_context(session_id=...)`. It did not, initially —
    every call was recorded with no session and `chat_history` returned nothing.
    """
    chat_mod.chat_turn(sid, "hello", client=Recording([{"content": "Hi."}]), store=session_store())
    calls = audit_store_mod.audit_store().list_calls(session_id=sid, limit=20)
    assert calls, "no LLM call was attributed to the session"


def test_attribution_does_not_leak_between_sessions():
    a = chat_mod.open_chat_session(first_message="a", store=session_store())
    b = chat_mod.open_chat_session(first_message="b", store=session_store())
    chat_mod.chat_turn(a, "QUESTION-ONLY-IN-A", client=Recording([{"content": "A"}]), store=session_store())
    chat_mod.chat_turn(b, "QUESTION-ONLY-IN-B", client=Recording([{"content": "B"}]), store=session_store())
    assert audit_store_mod.audit_store().list_calls(session_id=a, limit=20)
    assert audit_store_mod.audit_store().list_calls(session_id=b, limit=20)
    # And each sees only its own turn 1 user message.
    # Use distinctive markers: a naive `"in a"` / `"in b"` check matches the system prompt's own
    # wording ("You are in a live conversation with a user..."), which is how this test first
    # failed -- a false positive, not a real leak.
    b_history = " ".join(str(m.get("content")) for m in chat_mod.chat_history(b))
    assert "QUESTION-ONLY-IN-B" in b_history
    assert "QUESTION-ONLY-IN-A" not in b_history


# --------------------------------------------------- the Evidence view (steps, not events)


def test_tool_calls_are_written_as_steps(sid):
    """The Evidence view reads `steps_with_ids`; events alone leave that panel empty."""
    client = Recording(
        [
            {"tool_calls": [{"name": "get_economy_state", "args": {"detail_level": "full_macro"}}]},
            {"content": "done"},
        ]
    )
    chat_mod.chat_turn(sid, "regime?", client=client, store=session_store())
    steps = steps_with_ids(_get(sid))
    assert len(steps) == 1
    assert steps[0]["tool"] == "get_economy_state"
    assert steps[0].get("step_id"), "a step without an id cannot be cited"


def test_events_are_still_written_for_the_timeline(sid):
    chat_mod.chat_turn(sid, "hi", client=Recording([{"content": "hello"}]), store=session_store())
    events = _get(sid).get("events") or []
    assert any(e.get("type") == "user" for e in events)
    assert any(e.get("type") == "assistant" for e in events)


def test_a_long_reply_is_stored_whole_in_the_timeline(sid):
    """The Console renders events, so a reply cut at 4 000 chars reads as a broken answer.

    The transcript itself comes from the audit ledger (full messages), but the Evidence/timeline
    view reads these rows — they must carry the answer, not a prefix of it, up to a sane bound.
    """
    answer = "".join(f"line {i:05d} of the answer\n" for i in range(400)).rstrip()  # 10 000 chars
    turn = chat_mod.chat_turn(sid, "explain", client=Recording([{"content": answer}]), store=session_store())
    assert turn.reply == answer
    stored = [e for e in (_get(sid).get("events") or []) if e.get("type") == "assistant"]
    assert stored, "no assistant event was written"
    assert stored[-1]["message"] == answer
    assert "line 00399 of the answer" in stored[-1]["message"]


# ---------------------------------------------------------------- the two views agree


def test_list_and_detail_agree_on_the_title(sid):
    """`list()` reads the brief; `get()` rebuilds from columns. Both must be updated."""
    chat_mod.chat_turn(sid, "what is the US regime?", client=Recording([{"content": "x"}]), store=session_store())
    detail = _get(sid)
    row = _find(sid)
    assert detail["title"] == row["title"]


# ------------------------------------------------------------------------- the budget


def test_the_tool_call_budget_is_enforced(sid):
    calls = [{"tool_calls": [{"name": "get_economy_state", "args": {}}]} for _ in range(30)]
    turn = chat_mod.chat_turn(
        sid, "loop", client=Recording(calls), max_tool_calls=3, max_rounds=10
    , store=session_store())
    assert len(turn.tool_calls) <= 3 + 1, f"budget exceeded: {len(turn.tool_calls)}"
    assert not turn.ok
    assert turn.stopped_reason == "tool_budget_exhausted"


def test_a_spent_budget_still_produces_an_answer(sid):
    """'Stop calling tools' alone leaves a model with nothing said; the window fixes that."""
    calls = [{"tool_calls": [{"name": "get_economy_state", "args": {}}]}, {"content": "late answer"}]
    turn = chat_mod.chat_turn(sid, "q", client=Recording(calls), max_tool_calls=1, max_rounds=8, store=session_store())
    assert turn.ok
    assert turn.reply == "late answer"


def test_a_failing_tool_does_not_kill_the_turn(sid):
    client = Recording(
        [
            {"tool_calls": [{"name": "no_such_tool", "args": {}}]},
            {"content": "I could not fetch that."},
        ]
    )
    turn = chat_mod.chat_turn(sid, "q", client=client, store=session_store())
    assert turn.ok
    assert turn.tool_calls[0]["ok"] is False


# ------------------------------------------------------------------------- the stream


def test_the_stream_reports_tool_frames_in_order(client, monkeypatch):
    """`turn` -> `tool` -> `tool_result` -> `done`, which is what the browser parser depends on.

    Proved against a real turn (a stub provider, isolated backend) before being pinned here: the
    exact order was `['turn', 'tool', 'tool_result', 'done']`. A page that renders the tool trace
    needs the `tool` frame to arrive BEFORE the reply, otherwise the trace appears all at once at
    the end and there is no point streaming at all.
    """
    client_stub = Recording(
        [
            {"tool_calls": [{"name": "get_economy_state", "args": {"detail_level": "full_macro"}}]},
            {"content": "GOLDILOCKS, uncalibrated."},
        ]
    )
    monkeypatch.setattr(chat_mod, "_client_for", lambda cfg: client_stub)

    with client.stream("POST", "/api/agent/chat/stream", json={"message": "regime?"}) as resp:
        events = [line[7:] for line in resp.iter_lines() if line.startswith("event: ")]

    assert events[0] == "turn", events
    assert "tool" in events, f"no tool frame: {events}"
    assert "tool_result" in events, f"no tool_result frame: {events}"
    assert events.index("tool") < events.index("done"), "the tool frame must precede done"
    assert events.index("tool_result") < events.index("done")
    assert events.count("done") == 1, f"duplicate done frames: {events}"


def test_the_stream_emits_the_documented_events(client, monkeypatch):
    """The event names are a contract the CLI and any MCP host depend on."""
    monkeypatch.setattr(
        chat_mod,
        "_client_for",
        lambda cfg: Recording([{"content": "streamed answer"}]),
    )
    with client.stream("POST", "/api/agent/chat/stream", json={"message": "hi"}) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        events = [line[7:] for line in resp.iter_lines() if line.startswith("event: ")]
    assert events[0] == "turn"
    assert events[-1] == "done"
    assert events.count("done") == 1, f"duplicate done frames: {events}"


def test_the_stream_yields_events_before_the_turn_finishes(monkeypatch):
    """The tool frame must reach the client WHILE the turn runs, not in a batch at the end."""
    import threading

    from app.agent import chat as chat_mod
    from app.modules.agent import router as agent_router

    release = threading.Event()
    entered = threading.Event()

    class _Turn:
        def to_dict(self):
            return {"ok": True, "session_id": "s"}

    def _chat_turn(sid, message, on_event=None, **kwargs):
        on_event("tool", {"name": "x", "status": "running"})
        entered.set()
        release.wait(2.0)
        return _Turn()

    monkeypatch.setattr(chat_mod, "chat_turn", _chat_turn)
    body = agent_router.ChatTurnBody(message="hi")
    frames = agent_router._chat_turn_frames("s", False, body)

    assert next(frames).startswith("event: turn")
    # The first next() only starts the generator; the worker starts on the next pull,
    # so drain in a thread and observe the frame while the turn is still blocked.
    seen: list[str] = []
    saw_tool = threading.Event()

    def _drain() -> None:
        for chunk in frames:
            seen.append(chunk)
            if chunk.startswith("event: tool"):
                saw_tool.set()

    consumer = threading.Thread(target=_drain, daemon=True)
    consumer.start()
    assert saw_tool.wait(1.0), "no tool frame arrived while the turn was still running"
    release.set()
    consumer.join(3.0)
    assert any(chunk.startswith("event: done") for chunk in seen)


# ------------------------------------------------------------------------- the API


def test_the_turn_endpoint_creates_a_session(client, monkeypatch):
    monkeypatch.setattr(chat_mod, "_client_for", lambda cfg: Recording([{"content": "hello"}]))
    r = client.post("/api/agent/chat", json={"message": "first question"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["created_session"] is True
    assert body["session_id"]


def test_the_turn_endpoint_continues_a_session(client, monkeypatch):
    monkeypatch.setattr(chat_mod, "_client_for", lambda cfg: Recording([{"content": "hello"}]))
    first = client.post("/api/agent/chat", json={"message": "one"}).json()
    second = client.post(
        "/api/agent/chat", json={"message": "two", "session_id": first["session_id"]}
    ).json()
    assert second["created_session"] is False
    assert second["session_id"] == first["session_id"]


def test_the_history_endpoint_reports_the_ledger(client, monkeypatch):
    monkeypatch.setattr(chat_mod, "_client_for", lambda cfg: Recording([{"content": "hello"}]))
    body = client.post("/api/agent/chat", json={"message": "one"}).json()
    h = client.get(f"/api/agent/chat/{body['session_id']}/history").json()
    assert h["has_ledger"] is True
    assert h["n_messages"] >= 2
    assert isinstance(h["messages"], list)
    # The display transcript comes from the session events and starts with the user's turn.
    assert h["transcript"] and h["transcript"][0] == {"role": "user", "content": "one"}
    assert isinstance(h["transcript"], list)


def test_the_endpoints_are_under_api_and_therefore_authenticated(client):
    """A route outside `/api` would sit outside AuthMiddleware. This has shipped before."""
    spec = client.app.openapi()["paths"]
    for path in ("/api/agent/chat", "/api/agent/chat/stream", "/api/agent/chat/{sid}/history"):
        assert path in spec, f"{path} not registered"


def test_an_empty_message_is_rejected(client):
    r = client.post("/api/agent/chat", json={"message": ""})
    assert r.status_code == 422


def test_chat_payloads_are_json_safe(client, monkeypatch):
    monkeypatch.setattr(chat_mod, "_client_for", lambda cfg: Recording([{"content": "ok"}]))
    body = client.post("/api/agent/chat", json={"message": "hi"}).json()
    json.dumps(body)  # raises on a non-serialisable value
    assert "NaN" not in json.dumps(body)
