"""Read a stored LLM request/response back as a normalised conversation.

These three helpers were private to `app/modules/audit/router.py`, where they let the Research
Console render a session's conversation by reading the audit ledger. The chat loop needs exactly
the same capability: a chat turn must reconstruct what the model has already been told, and the
ledger is the authoritative record of that.

They live here rather than being imported across a module boundary for a specific reason: if the
Console and the chat loop each parse a stored request their own way, they will eventually disagree
about what the model saw. One parser, one answer. The audit router imports these now.

Why the ledger rather than a conversation store: every LLM call already records the exact message
array it sent, so the conversation is derivable. Adding a second copy would create two records of
the same thing that could drift — and `AGENTS.md` is explicit that a new store has costs
(migrations, test isolation, backup coverage) that this does not need to pay.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("axiom.agent.conversation")

__all__ = ["messages_of", "response_text_of", "system_message_of", "merge_user_turns"]


def messages_of(call: dict | None) -> list[dict]:
    """The conversation from a stored request payload, across provider shapes.

    OpenAI-compatible providers store `messages: [{role, content}]`. Gemini stores
    `systemInstruction` plus `contents: [{role, parts}]`. Both normalise to
    `[{role, content}]` so a caller never has to know which provider produced the row.
    """
    if not call:
        return []
    request = call.get("request")
    if not isinstance(request, dict):
        return []
    messages = request.get("messages")
    if isinstance(messages, list):
        return [m for m in messages if isinstance(m, dict)]
    # Gemini: systemInstruction + contents[{role, parts}]
    out: list[dict] = []
    system = request.get("systemInstruction")
    if isinstance(system, dict):
        text = "".join(str(p.get("text") or "") for p in system.get("parts") or [])
        if text:
            out.append({"role": "system", "content": text})
    for item in request.get("contents") or []:
        if not isinstance(item, dict):
            continue
        text = "".join(str(p.get("text") or "") for p in item.get("parts") or [])
        role = "assistant" if item.get("role") == "model" else "user"
        if text:
            out.append({"role": role, "content": text})
    return out


def system_message_of(call: dict | None) -> str:
    """The rendered system prompt from a call's request payload."""
    for message in messages_of(call):
        if message.get("role") == "system":
            return str(message.get("content") or "")
    return ""


def response_text_of(call: dict | None) -> str:
    """The model's text output from a stored response, across provider shapes."""
    if not call:
        return ""
    response = call.get("response")
    if isinstance(response, str):
        return response
    if not isinstance(response, dict):
        return ""
    try:
        choices = response.get("choices") or []
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message") or {}
            content = message.get("content")
            if content:
                return str(content)
            reasoning = message.get("reasoning_content") or message.get("reasoning")
            if reasoning:
                return f"[reasoning only]\n{reasoning}"
            calls = message.get("tool_calls") or []
            if calls:
                names = [((c or {}).get("function") or {}).get("name") for c in calls]
                return "[tool call] " + ", ".join(str(n) for n in names if n)
        blocks = response.get("content")
        if isinstance(blocks, list):
            text = "".join(
                str(b.get("text") or "")
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "text"
            )
            if text:
                return text
            names = [
                str(b.get("name") or "")
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "tool_use"
            ]
            if names:
                return "[tool call] " + ", ".join(n for n in names if n)
            stop = response.get("stop_reason")
            return f"[{stop}]" if stop else ""
        candidates = response.get("candidates") or []
        if candidates and isinstance(candidates[0], dict):
            parts = (candidates[0].get("content") or {}).get("parts") or []
            text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
            if text:
                return text
            names = [
                str((p.get("functionCall") or {}).get("name") or "")
                for p in parts
                if isinstance(p, dict) and p.get("functionCall")
            ]
            if names:
                return "[tool call] " + ", ".join(n for n in names if n)
    except Exception as exc:  # noqa: BLE001 — display helper, never fatal
        log.debug("could not read response text: %s", exc)
    return ""


#: A stored response that is really a tool-call marker rather than prose. Skipped when
#: reconstructing a conversation: it is not what the user saw.
_TOOL_MARKER = "[tool call]"


def latest_messages(audit_store: Any, session_id: str, limit: int = 20) -> list[dict]:
    """The conversation as of the most recent LLM call in `session_id`, INCLUDING its answer.

    The **newest** request is the base, not the oldest. A conversation only grows, so the last
    request the model saw already contains every earlier user turn and prose answer. Anchoring on
    the oldest row in the window dropped every user message after the first turn: the transcript
    showed the model's answers but not the questions that produced them, and a follow-up could not
    tell what "it" referred to. The newest request also contains the tool results of the current
    turn, which a prose-only reconstruction would lose.

    The newest row's own response is appended when it is prose. If the turn ended on a tool call,
    its response is a `[tool call]` marker and the answer will be the next row's response; that row
    becomes the newest on the following turn.

    Returns `[]` when the session has no attributed calls, which is the honest answer: either it
    has not run yet, or its calls were logged without a session (the failure that reads as
    "No replay available" in the console). Never raises — a chat turn must not die because the
    ledger is unavailable; it simply starts from the system prompt.
    """
    try:
        listed = audit_store.list_calls(session_id=session_id, limit=limit)
        if not listed:
            return []
        rows = [audit_store.get_call(c["id"]) for c in listed]
        try:
            rows.sort(key=lambda r: (float(r.get("ts") or 0), float(r.get("seq") or 0)))
        except Exception:  # noqa: BLE001
            pass

        newest = rows[-1]
        out = messages_of(newest)
        text = response_text_of(newest).strip()
        if text and not text.startswith(_TOOL_MARKER):
            if not any(
                m.get("role") == "assistant" and str(m.get("content") or "").strip() == text
                for m in out
            ):
                out.append({"role": "assistant", "content": text})
        return out
    except Exception as exc:  # noqa: BLE001
        log.debug("could not rebuild the conversation for %s: %s", session_id, exc)
        return []


def merge_user_turns(history: list[dict], transcript: list[dict]) -> list[dict]:
    """Restore user turns a damaged ledger reconstruction lost, without disturbing tool traffic.

    The ledger is the base (system prompt, tool results, assistant prose). The session's events
    are the only complete record of the user's side when a turn was rebuilt from the oldest
    request. A missing user turn is inserted immediately before the assistant reply that followed
    it; if that reply is not in the ledger, the turn is left out rather than guessed into the
    wrong position.
    """
    if not history or not transcript:
        return history
    out = [dict(m) for m in history]
    present = {
        str(m.get("content") or "").strip()
        for m in out
        if str(m.get("role") or "") == "user"
    }
    for index, message in enumerate(transcript):
        if str(message.get("role") or "") != "user":
            continue
        text = str(message.get("content") or "").strip()
        if not text or text in present:
            continue
        answer = ""
        for later in transcript[index + 1 :]:
            if str(later.get("role") or "") == "assistant":
                answer = str(later.get("content") or "").strip()
                break
        if not answer:
            continue
        for at, existing in enumerate(out):
            if (
                str(existing.get("role") or "") == "assistant"
                and str(existing.get("content") or "").strip() == answer
            ):
                out.insert(at, {"role": "user", "content": text})
                present.add(text)
                break
    return out
