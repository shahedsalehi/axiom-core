"""A conversational turn over Axiom's tools: the backend behind `axiom ask` and the MCP server.

THE PROBLEM THIS SOLVES. `AgentRunner.run()` is one-shot: `_run()` builds a fresh message array
from the session brief every time, so reusing it for chat would mean every turn starts from zero
context and the follow-up question "and what about Canada?" has nothing to refer back to.

THE DESIGN, and the three decisions that matter:

1. **A chat is a session.** `kind="chat"`. That is not cosmetic: it means a conversation appears
   on the Research page, its LLM calls are attributed in the audit ledger, its tool calls land in
   the Evidence view, and it is included in publication bundles -- all without a line of new
   storage code. The alternative (a separate conversations table) would have been a second record
   of the same thing, able to drift, needing its own migration, test isolation and backup coverage.

2. **History comes from the ledger, not a new store.** Every LLM call already records the exact
   message array it sent, and `agent/conversation.py` normalises it across provider shapes. So the
   conversation is *derivable* -- there is nothing to persist separately. This is the single
   biggest simplification here, and it is why Phase 0 has no migration.

3. **The session is opened BEFORE the loop.** The ledger derives a row's `session_id` from the
   ambient `audit_context`; a session created afterwards leaves every call unattributed, which
   reads in the Console as "No replay available" -- indistinguishable from a session that recorded
   nothing. The economy report shipped with exactly that bug, so the ordering is explicit here.

Also carried over from that work, because both were silent failures: tool calls are written as
`steps` (the Evidence view reads `steps_with_ids`, not `events`), and the `brief` is updated
alongside the columns (`list()` reads the brief, `get()` rebuilds from columns).

WHAT THIS MODULE DOES NOT DO: it does not fork the agent loop. It uses `llm.call`, `get_tool_schemas`
and `invoke_tool` -- the same three calls a research run uses. A second loop would diverge, and the
audit trail and provenance handling would diverge with it.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger("axiom.agent.chat")

__all__ = [
    "MAX_TOOL_CALLS",
    "MAX_ROUNDS",
    "SESSION_KIND",
    "ChatTurn",
    "chat_history",
    "chat_turn",
    "open_chat_session",
]

#: A chat session is a session. `kind` is what makes it appear on the Research page and in
#: bundles, and what lets the UI filter conversations out of research runs.
SESSION_KIND = "chat"

#: How many tool calls one turn may make. A stock/event question needs the news scan, the
#: technicals, a backtest family and a walk-forward; 8 made the model answer before the
#: validation ran (the 2026-10-29 GOOGL turn stopped at exactly 8). The report generators have
#: their own budgets; this is the interactive ceiling.
MAX_TOOL_CALLS = 24

#: Rounds, not tool calls, caps the loop's iterations. A round may contain several calls, so this
#: is a safety net against a model that keeps emitting one call per round -- the governing limit
#: is `MAX_TOOL_CALLS`. The model is told to batch independent calls.
MAX_ROUNDS = 20

#: Tool results are embedded in the message array, so a large payload costs tokens on every
#: subsequent turn. Truncate; the model can call the tool again with narrower arguments.
TOOL_RESULT_CHARS = 4000

#: Appended to the system prompt for chat sessions. A research run is told to produce a report;
#: a conversation is told to answer. Keeping this as a suffix means the (cacheable) research
#: system prompt stays the prefix.
CHAT_SUFFIX = """

## Conversational mode

You are in a live conversation with a user at a terminal, not running a scheduled research brief.
Answer the question that was asked, in the register of a knowledgeable colleague: direct, specific,
and short unless the question genuinely needs length.

- Prefer answering from what you already know and what tools return. Do not pad.
- Call a tool only when the answer depends on data you do not have. A factual look-up can be one
  call; a stock or market-event question follows the research protocol below.

## Stock and market-event questions — research, not a headline

When the user asks why a stock moved, whether it is a buy, or about a specific event:

- **News first, and read it.** `market_news` with the ticker AND the event phrase (e.g.
  `symbols=["GOOGL"], query="Alphabet earnings drop"`), `limit` 20-30. Then `read_article` the
  3-5 most relevant items. If the feed is thin, `web_search` the event and read the direct
  publisher URLs. A single `market_news` call that returns general tape is not a news scan.
- **Today vs completed bars.** `technicals_snapshot` includes today's live quote as a
  `partial_bar` (labeled) when the market is open; `backtest` uses completed daily bars through
  the last close and returns `data_through`. State the difference explicitly. Never claim a
  daily backtest includes an unfinished session.
- **Validate the setup.** `strategy_catalog` once, then `backtest`, `walk_forward`,
  `strategy_significance`, `hmm_regimes` and `monte_carlo` for the setup you are testing. Add
  `earnings_calendar`, option tools, macro scenarios or `correlation` when they are material.
- Batch independent calls into ONE round with the tool-calls array. Do not stop after one or two
  calls when the user asked for a test; the budget is large enough for the evidence trail.
- End with the evidence trail: sources read, the numbers observed, what failed, and a clear
  verdict (including "not enough evidence / no trade"). Do not fill a gap with an invented number.
- **When asked to run one of the desk's own reports, CALL THE TOOL — never write the report
  yourself.** `run_morning_brief`, `run_weekly_brief`, `run_portfolio_review`,
  `run_crypto_brief`, `run_desk`, `run_stock_research` and `run_economy_report` start the real
  pre-built report: it creates a session, runs the full agent against live data, and publishes
  the resulting trade plan to the Plans page. Composing a brief from primitive tools produces
  something that reads similarly and is NOT the feature — there is no session of the right kind,
  nothing appears on Plans, and it cannot be scheduled or audited. After calling it, tell the
  user it started and where to watch, and use `report_status` to check whether it has finished
  rather than starting it again. **Never `rerun_session` an existing report** to "run it again":
  that runs the research agent over the old session and overwrites its report. Start a new one.
- If a number comes from the economic simulator, say so, and say whether the model is calibrated:
  `model_metadata.calibrated: false` means the levels are illustrative placeholders and only
  relative changes carry signal. Never present a simulated number as an observation.
- If you cannot answer, say what you would need. Do not invent a number.
- Reply in plain prose or markdown. There is no report envelope to fill in.

## Changing the desk itself

You can inspect and change Axiom, within the self-configuration level the operator set
(`self_describe` tells you which). Look before you edit, and read the object back after:

- **Procedures:** `list_skills` → `read_skill` → `use_skill` to follow one. `skill_create` /
  `skill_update` write one (applied immediately, versioned); `skill_distill` turns a finished
  run into a draft.
- **Schedules:** `job_list` first (a duplicate brief is duplicate spend), then `job_create` /
  `job_update` / `job_pause`. `job_run_now` tests one without moving its cadence.
- **What happened:** `list_runs` to find a run, `diagnose_run` to explain a failure,
  `session_report` to read a successful one, `rerun_session` to retry.
- **Settings:** `config_set` only *proposes* — nothing is applied until a person approves it.

After a write, call the read tool again and tell the user the exact id/slug and version you
created. Never claim a change you did not make. If a tool refuses because the level is too
low, say which level would be needed and stop — do not try to work around it.
"""


def _client_for(cfg: Any):
    from .llm import make_client

    return make_client(cfg)


@dataclass
class ChatTurn:
    """One conversational exchange."""

    session_id: str = ""
    reply: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    rounds: int = 0
    tool_call_budget: int = MAX_TOOL_CALLS
    error: str = ""
    stopped_reason: str = ""
    elapsed_ms: float = 0.0
    #: Skills activated during (or before) the turn. Handy for the UI and for the audit
    #: trail; the session column is the durable copy.
    active_skills: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.reply) and not self.error

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "session_id": self.session_id,
            "reply": self.reply,
            "rounds": self.rounds,
            "tool_call_count": len(self.tool_calls),
            "tool_call_budget": self.tool_call_budget,
            "tool_calls": self.tool_calls,
            "error": self.error,
            "stopped_reason": self.stopped_reason,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "active_skills": list(self.active_skills),
        }


def _system_prompt() -> str:
    """The research system prompt plus the conversational suffix.

    Uses the registry (so it stays editable in Prompt Studio) with the constant as the fallback --
    the same pattern every other call site uses, because a registry problem must never leave a
    turn without a system prompt.
    """
    from .prompts import active_body

    base = active_body("agent.system", fallback="")
    if not base:
        try:
            from .brief import SYSTEM_PROMPT

            base = SYSTEM_PROMPT
        except Exception:  # noqa: BLE001
            base = "You are a macro strategist at a systematic trading desk."
    # `.format` variables are intentionally not applied: the research prompt's placeholders are
    # for a scheduled brief (max_rounds/today/learnings). A chat substitutes none of them, so the
    # braces are left literal rather than raising KeyError mid-conversation.
    #
    # The skill catalogue IS appended (P1): a conversation is where "use the triage skill"
    # is most likely to be said, so the model has to know the library exists. It is the same
    # budgeted level-0 block the research loop gets, and any failure degrades to no block.
    try:
        from .config import AgentConfig

        cfg = AgentConfig()
        if cfg.skills_enabled():
            from ..skills.store import skill_store

            store = skill_store()
            store.refresh()
            block = store.block(cfg.skills_max_chars())
            if block:
                base = base + "\n\n" + block
    except Exception:  # noqa: BLE001 — optional context, never fatal
        pass
    return base + CHAT_SUFFIX


def open_chat_session(
    *,
    title: str = "",
    actor: str = "",
    first_message: str = "",
    store: Any | None = None,
) -> str:
    """Create the session a conversation runs in, BEFORE the first turn.

    Returns the id, or ``""`` on failure -- a chat turn must still work if storage is unavailable,
    it just will not be auditable.
    """
    try:
        if store is None:
            from .store import session_store

            store = session_store()
        objective = (first_message or title or "Conversation")[:400]
        brief = {
            "title": (title or _derive_title(objective))[:200],
            "kind": SESSION_KIND,
            "status": "running",
            "universe": [],
            "strategies": [],
            "objective": objective,
            "context": "Interactive conversation with the trading desk's tools.",
            "schedule": {"enabled": False, "every_hours": 0},
        }
        sid = store.create(brief, owner=actor or None)
        try:
            # `create()` hardcodes "queued" and ignores the brief's status, so the transition to
            # "running" is explicit -- otherwise the Research page shows a run that has not
            # started, and the stale-run sweep treats it differently after a crash.
            store.update(sid, status="running")
        except Exception as exc:  # noqa: BLE001
            log.debug("chat: could not mark %s running: %s", sid, exc)
        return sid
    except Exception as exc:  # noqa: BLE001
        log.warning("chat: could not open a session: %s", exc)
        return ""


def _derive_title(text: str) -> str:
    """A short title from the first message, for the session list."""
    clean = " ".join(str(text or "").split())
    if not clean:
        return "Conversation"
    if len(clean) <= 60:
        return clean
    cut = clean[:60]
    space = cut.rfind(" ")
    return (cut[:space] if space > 30 else cut).rstrip(" ,.;:") + "..."


def _truncate(payload: Any, limit: int = TOOL_RESULT_CHARS) -> str:
    """A JSON-safe string for the message array, bounded in size."""
    try:
        text = payload if isinstance(payload, str) else json.dumps(payload, default=str)
    except Exception:  # noqa: BLE001
        text = str(payload)
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _summarise(tool: str, out: dict) -> str:
    """A one-line human summary of a tool result, for events and the CLI."""
    if not isinstance(out, dict):
        return ""
    for key in ("summary", "note", "error", "message"):
        value = out.get(key)
        if value:
            return str(value)[:200]
    return ""


def chat_history(session_id: str) -> list[dict]:
    """The conversation as stored in the ledger, newest last.

    Thin wrapper over the shared parser so callers do not reach into the audit store directly.
    Returns ``[]`` when the session has no attributed calls.
    """
    try:
        from ..audit.store import current_store
        from .conversation import latest_messages

        return latest_messages(current_store(), session_id)
    except Exception as exc:  # noqa: BLE001
        log.debug("chat: could not read history for %s: %s", session_id, exc)
        return []


def chat_transcript(session_id: str, *, store: Any | None = None) -> list[dict]:
    """The conversation as it happened: the session's own user/assistant events.

    `chat_history` answers "what was the model sent"; this answers "what did the user see".
    They differ when a turn was reconstructed badly: the 2026-10-28 Telegram session lost every
    user turn after the first because the ledger parser anchored on the oldest request. The
    events are written per turn by `_persist_turn`, so they are the complete transcript even for
    a session whose ledger history is damaged. Tool events are excluded; this is prose only.

    Pass ``store=`` when the caller already resolved a session store: a test or a worker can bind
    a different store than the process singleton, and resolving here would silently read the wrong
    one.
    """
    try:
        if store is None:
            from .store import session_store

            store = session_store()
        doc = store.get(session_id) or {}
        events = doc.get("events") or []
    except Exception as exc:  # noqa: BLE001
        log.debug("chat: could not read transcript for %s: %s", session_id, exc)
        return []
    out: list[dict] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type") or "")
        if kind not in ("user", "assistant"):
            continue
        text = str(event.get("message") or "").strip()
        if not text:
            continue
        out.append({"role": "user" if kind == "user" else "assistant", "content": text})
    return out


def chat_turn(
    session_id: str,
    message: str,
    *,
    client: Any | None = None,
    max_tool_calls: int = MAX_TOOL_CALLS,
    max_rounds: int = MAX_ROUNDS,
    on_event: Callable[[str, dict], None] | None = None,
    store: Any | None = None,
    skills: list[str] | None = None,
    read_only: bool = False,
) -> ChatTurn:
    """One conversational turn: reconstruct, run the tool loop, persist, return.

    `on_event(kind, payload)` is called for `token`-free status events (`tool`, `tool_result`,
    `error`, `done`). Streaming providers that can deliver partial text are handled by the
    endpoint, not here -- this function returns the complete reply, which keeps it testable
    without a transport.

    `skills` pre-activates procedures for the turn (the UI's "ask with this skill" path and
    the CLI's `--skill`). The model can also activate one itself by calling `use_skill`;
    both go through the same `app.skills.activation` helpers, so the narrowing rule cannot
    drift between the two entry points.

    `read_only` filters every mutating capability out of both the schema list and the
    dispatcher. MCP's `ask_axiom` uses it: a foreign agent may ask Axiom to investigate, but the
    MCP surface must never be able to place, trim or close an order (or write memory).
    """
    t0 = time.time()
    result = ChatTurn(session_id=session_id, tool_call_budget=max(1, int(max_tool_calls)))
    budget = max(1, min(int(max_rounds), MAX_ROUNDS))

    def emit(kind: str, payload: dict) -> None:
        if on_event is None:
            return
        try:
            on_event(kind, payload)
        except Exception:  # noqa: BLE001 - a dead transport must not fail the turn
            log.debug("chat: event sink failed for %s", kind)

    blocked: set[str] = set()
    if read_only:
        try:
            from ..capabilities.policy import mutating_tools

            blocked = set(mutating_tools())
        except Exception:  # noqa: BLE001 - fail closed on the known writers
            blocked = {
                "alpaca_place_order",
                "alpaca_close_position",
                "alpaca_execute_ideas",
                "remember",
                "option_snapshot",
            }
    try:
        from .llm import LLMError, call as llm_call
        from .tools import get_tool_schemas, invoke_tool
        from ..capabilities.policy import result_chars_for
    except Exception as exc:  # noqa: BLE001
        result.error = f"the agent is unavailable: {exc}"
        result.elapsed_ms = (time.time() - t0) * 1000
        return result

    # ---- the conversation so far ------------------------------------------------
    prior = chat_history(session_id)
    try:
        # Repair a session whose ledger history was rebuilt from the oldest request: the
        # events still hold the user's side, so put a lost question back before its answer.
        from .conversation import merge_user_turns

        prior = merge_user_turns(prior, chat_transcript(session_id, store=store))
    except Exception:  # noqa: BLE001 — repair is best-effort; the ledger is still usable
        pass
    system = _system_prompt()
    if prior and prior[0].get("role") == "system":
        # Keep the stored system prompt: it is the cache prefix, and re-rendering it mid
        # conversation would invalidate the provider's prefix cache on every turn.
        prior = list(prior)
    else:
        prior = [{"role": "system", "content": system}] + list(prior)

    messages: list[dict] = [dict(m) for m in prior]
    messages.append({"role": "user", "content": message})

    if client is None:
        try:
            from .config import AgentConfig

            client = _client_for(AgentConfig())
        except Exception as exc:  # noqa: BLE001
            result.error = f"no model client is configured: {exc}"
            result.elapsed_ms = (time.time() - t0) * 1000
            return result

    tools = get_tool_schemas()
    if blocked:
        tools = [t for t in tools if str(t.get("name") or "") not in blocked]
    calls_used = 0
    low_budget_warned = False
    extra_rounds = 0
    # Skill state for this turn. `narrowed` only becomes true when an activated skill
    # actually declares an allowlist, so a skill without one never restricts anything.
    active: list[str] = []
    allow: set[str] = set()
    narrowed = False
    if skills:
        from ..skills import activation

        for slug in skills:
            payload = activation.resolve(slug)
            if not payload.get("ok"):
                messages.append(
                    {
                        "role": "user",
                        "content": "NOTE: the skill '{slug}' could not be activated: {err}. "
                        "Tell the user plainly and continue without it.".format(
                            slug=slug, err=payload.get("error", "unknown error")
                        ),
                    }
                )
                continue
            if activation.add(active, allow, payload):
                narrowed = True
                messages.append({"role": "user", "content": activation.notice(slug, allow)})
        if active:
            result.active_skills = list(active)
            if store is None:
                try:
                    from .store import session_store

                    store = session_store()
                except Exception:  # noqa: BLE001 — persistence is best-effort
                    store = None
            if store is not None:
                activation.persist(store, session_id, active)

    with _audit_scope(session_id):
        for rnd in range(1, budget + 1):
            result.rounds = rnd

            calls_left = max(0, result.tool_call_budget - calls_used)
            spent = calls_left <= 0
            # Recomputed each round so a `use_skill` earlier in this turn narrows the very
            # next request, exactly like the research loop.
            from ..skills import activation as _activation

            tools = _activation.tools(allow, narrowed)

            if spent:
                # A spent budget must not end the turn with nothing said. "Stop calling tools"
                # alone leaves a model holding a call it cannot place.
                extra_rounds += 1
                if extra_rounds > 2:
                    result.error = (
                        f"the tool-call budget ({result.tool_call_budget}) was spent without an "
                        "answer; raise it and try again"
                    )
                    result.stopped_reason = "tool_budget_exhausted"
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Your tool-call budget is spent. Answer now from the evidence above, in "
                            "plain prose. Do not call another tool."
                        ),
                    }
                )
            elif calls_left <= 2 and not low_budget_warned:
                # Once per turn: re-appending this every round stacked identical
                # user messages into a conversation that has no compaction.
                low_budget_warned = True
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"{calls_left} tool call(s) left. Stop investigating and answer the "
                            "question from what you have."
                        ),
                    }
                )

            try:
                from .prompts import active_version as _active_prompt_version

                reply = llm_call(
                    client,
                    messages,
                    tools,
                    role="chat",
                    round=rnd,
                    prompt_id="agent.system",
                    prompt_version=_active_prompt_version("agent.system"),
                )
            except LLMError as exc:
                result.error = f"the model call failed: {exc}"
                emit("error", {"message": result.error, "kind": "provider"})
                break
            except Exception as exc:  # noqa: BLE001
                log.exception("chat: provider crashed for %s", session_id)
                result.error = f"{type(exc).__name__}: {exc}"
                emit("error", {"message": result.error, "kind": "provider"})
                break

            tool_calls = reply.get("tool_calls") or []
            if reply.get("error"):
                # A malformed tool block: ask for a plain answer rather than looping on JSON.
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Your previous reply could not be parsed as a tool call. Answer in plain "
                            "prose instead, or call one tool with a single JSON object."
                        ),
                    }
                )
                continue

            if tool_calls:
                # Record the assistant turn as the tool request, so the next call sees a coherent
                # exchange rather than a bare user message.
                try:
                    rendered = json.dumps(
                        {"tool_calls": [{"name": c.get("name"), "args": c.get("args") or {}} for c in tool_calls]}
                    )
                except Exception:  # noqa: BLE001
                    rendered = "[tool call]"
                messages.append({"role": "assistant", "content": rendered})

                for tc_index, tc in enumerate(tool_calls):
                    name = str(tc.get("name") or "")
                    args = tc.get("args") or {}
                    if not name:
                        continue
                    if calls_used >= result.tool_call_budget:
                        skipped = [
                            str(c.get("name") or "?")
                            for c in tool_calls[tc_index:]
                            if c.get("name")
                        ]
                        # The assistant turn above announced EVERY call. Answer the
                        # ones we are skipping, or the transcript records a request
                        # that no provider ever saw a response for.
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "Budgets spent; these tool calls were not executed: "
                                    + ", ".join(skipped)
                                    + ". Answer now from the evidence above."
                                ),
                            }
                        )
                        break
                    calls_used += 1
                    started = time.time()
                    emit("tool", {"name": name, "args": args, "status": "running"})
                    try:
                        if name in blocked:
                            raise PermissionError(
                                f"'{name}' changes state and is not available in a read-only session"
                            )
                        out = invoke_tool(name, args)
                        ok = True
                    except Exception as exc:  # noqa: BLE001 - a failing tool is data, not a crash
                        out = {"error": str(exc)}
                        ok = False
                    elapsed = round(time.time() - started, 2)
                    summary = _truncate(out, result_chars_for(name, TOOL_RESULT_CHARS))
                    line = _summarise(name, out if isinstance(out, dict) else {})

                    # A `use_skill` result changes the next round's tool list.
                    if ok and name == "use_skill" and isinstance(out, dict) and out.get("activate"):
                        slug = str(out.get("activate"))
                        if slug not in active:
                            if _activation.add(active, allow, out):
                                narrowed = True
                            result.active_skills = list(active)
                            messages.append(
                                {"role": "user", "content": _activation.notice(slug, allow)}
                            )
                            if store is not None:
                                _activation.persist(store, session_id, active)
                            emit("skill", {"slug": slug, "active": list(active)})

                    result.tool_calls.append(
                        {
                            "round": rnd,
                            "tool": name,
                            "args": args,
                            "ok": ok,
                            "duration_s": elapsed,
                            "summary": line,
                        }
                    )
                    messages.append({"role": "result", "content": '{"result": ' + summary + "}"})
                    emit(
                        "tool_result",
                        {
                            "name": name,
                            "ok": ok,
                            "duration_s": elapsed,
                            "summary": line,
                        },
                    )
                    _persist_step(session_id, name, args, ok, elapsed, line, store=store, round=rnd)
                continue

            # No tool call: this is the answer.
            text = str(reply.get("content") or reply.get("report") or "").strip()
            if text:
                if str(reply.get("finish_reason") or "").lower() == "length":
                    # A truncated answer is not "answered": say so rather than letting the
                    # sentence stop mid-word and look complete.
                    text += "\n\n_(truncated: the model hit its output limit)_"
                    result.stopped_reason = "length"
                else:
                    result.stopped_reason = "answered"
                result.reply = text
            else:
                result.error = "the model returned an empty reply"
                emit("error", {"message": result.error, "kind": "provider"})
            break

        if not result.reply and not result.error:
            result.error = (
                f"no answer after {result.rounds} rounds ({calls_used} tool calls); try rephrasing "
                "or raising the tool-call budget"
            )
            result.stopped_reason = "round_budget_exhausted"
    result.elapsed_ms = (time.time() - t0) * 1000
    _persist_turn(session_id, message, result, store=store)
    emit("done", {"session_id": session_id, "finish_reason": result.stopped_reason})
    return result


def _audit_scope(session_id: str):
    """Attribute this turn's LLM calls (and every tool's HTTP calls) to the session.

    Returns a no-op context when there is no session, so the loop behaves identically whether or
    not the conversation is being recorded.
    """
    if not session_id:
        from contextlib import nullcontext

        return nullcontext()
    try:
        from ..audit.context import audit_context

        return audit_context(session_id=session_id, role="chat")
    except Exception:  # noqa: BLE001 - attribution is never worth failing a turn over
        from contextlib import nullcontext

        return nullcontext()


def _persist_step(
    session_id: str,
    tool: str,
    args: dict,
    ok: bool,
    elapsed: float,
    summary: str,
    *,
    store: Any | None = None,
    round: int = 0,
) -> None:
    """Write one tool call as a STEP, so the Evidence view can see it.

    `steps_with_ids` reads the `agent_session_steps` child table; events alone leave that panel
    permanently empty. Both are written, because the timeline and the evidence panel read
    different tables.

    `round` lets ``/trajectory`` join a step to the tokens and cost of the LLM call that
    requested it (the ledger stamps every call with its round).
    """
    if not session_id:
        return
    try:
        if store is None:
            from .store import session_store

            store = session_store()
        step = {
            "time": time.time(),
            "tool": tool,
            "args": args,
            "ok": ok,
            "duration_s": elapsed,
            "summary": summary,
        }
        if round:
            step["round"] = round
        store.append_step(session_id, step)
        store.append_event(
            session_id,
            "tool",
            "**{}** — {}".format(tool, summary or ("ok" if ok else "failed")),
        )
    except Exception as exc:  # noqa: BLE001
        log.debug("chat: could not persist a step for %s: %s", session_id, exc)


def _persist_turn(
    session_id: str, message: str, result: ChatTurn, *, store: Any | None = None
) -> None:
    """Record the exchange on the session, keeping `list()` and `get()` in agreement."""
    if not session_id:
        return
    try:
        if store is None:
            from .store import session_store

            store = session_store()
        # The transcript itself is rebuilt from the audit ledger (full messages), but the
        # Console and the Evidence view render these events — and a reply cut at 4 000 chars
        # there reads as a broken answer. Keep a cap (an event row should not be unbounded),
        # well above a normal reply.
        events = [
            {"type": "user", "message": message[:8_000]},
            {"type": "assistant", "message": (result.reply or result.error)[:20_000]},
        ]
        for event in events:
            try:
                store.append_event(session_id, event["type"], event["message"])
            except Exception:  # noqa: BLE001
                pass

        # The brief carries the title the session LIST shows, and it was written when the
        # session opened. Update both, or the list row keeps the first question forever.
        #
        # Status is `done`, not `complete` (P0): research sessions already wrote `done`,
        # and two spellings of "finished" meant `TERMINAL_STATUSES` had to know both while
        # anything filtering on `done` silently excluded every chat. `complete` is still
        # accepted on read for one release.
        try:
            current = store.get(session_id) or {}
            brief_doc = dict(current.get("brief") or {})
            if not brief_doc.get("title") or brief_doc.get("title") in ("Conversation", ""):
                brief_doc["title"] = _derive_title(message)
            brief_doc["objective"] = _derive_title(message)
            brief_doc["status"] = "done" if result.ok else "error"
            store.update(
                session_id,
                brief=brief_doc,
                status="done" if result.ok else "error",
                title=str(brief_doc.get("title") or "Conversation")[:200],
                report=result.reply or "",
                runs=result.rounds,
                error=result.error or "",
                # A chat failure is as durable as a research one: the Console and the
                # session list both read `last_error` without opening the document.
                last_error=result.error or "",
                last_error_at=time.time() if result.error else 0,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("chat: could not update the session for %s: %s", session_id, exc)
    except Exception as exc:  # noqa: BLE001
        log.debug("chat: could not persist the turn for %s: %s", session_id, exc)
