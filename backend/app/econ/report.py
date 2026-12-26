"""The economy report: an LLM that investigates the simulator with its own tools.

This is a bounded agent loop over the five econ tools, and it exists because the
deterministic briefing in ``econ/brief.py`` and this are answering *different* questions:

* the **briefing** states the facts. It is deterministic, cheap, always available, and
  never wrong about a number. It is what the morning pipeline uses.
* the **report** investigates. It decides which scenarios are worth running, runs them,
  compares them, and writes a case. It costs several LLM calls and a handful of Monte
  Carlo runs, so it is a deliberate act, not something injected into every brief.

Four properties, each because the alternative is worse than not having the feature:

**Bounded.** A hard round cap (``MAX_ROUNDS``) and a per-call timeout budget. The agent
loop in ``runner.py`` is deliberately open-ended; this one is not, because a user is
waiting on a button.

**Auditable.** Every tool call is recorded with its arguments and result summary, and
returned as ``trace``. A report whose workings are invisible is a claim, not evidence.

**Degrading.** No provider, a provider that returns prose instead of JSON, a tool that
raises, and a round budget exhausted with no report — each produces a usable outcome or a
clear error, never an exception and never a silent empty string.

**Honest about provenance.** The prompt requires every figure to be attributed to a tool
call in the trace, and the report carries the prompt version and the tool transcript so a
reader can check it.
"""

from __future__ import annotations

import json
import logging
import time
from threading import Thread as _Thread
from dataclasses import dataclass, field
from typing import Any

from ..capabilities.policy import result_chars_for
from .schemas import json_safe

log = logging.getLogger("axiom.econ.report")

#: The registry id for the report prompt.
PROMPT_ID = "econ.research_report"

#: Hard cap on tool-calling rounds.
#:
#: Ten, not six. Measured against a real local model: with a budget of three it spent
#: every round investigating -- state, two scenarios, a transmission trace, a comparison,
#: a portfolio stress -- and was cut off before writing, producing
#: "the model used all 3 rounds on tool calls without writing a report". The work was
#: correct; the budget was simply smaller than a thorough investigation needs. A round is
#: one model call, so ten is roughly 30-60 seconds on a local server, which is acceptable
#: for a button the user pressed deliberately.
MAX_ROUNDS = 10

#: The round at which the loop starts telling the model to wrap up. It is a nudge, not a
#: hard stop: the model may keep investigating, but it is told the budget is nearly spent
#: so it does not get cut off mid-investigation with nothing written.
WRAP_UP_AT_REMAINING = 3

#: How many tool calls an economy report may make by default. Overridden by the
#: `econ_report_max_tool_calls` setting on the Settings page.
DEFAULT_MAX_TOOL_CALLS = 30

#: Short window granted after the tool-call budget is spent, so the model writes up from the
#: evidence it already has instead of being cut off mid-investigation. "Stop calling tools"
#: on its own can leave a model with a tool call it cannot place and nothing to say.
ROUNDS_AFTER_BUDGET_SPENT = 2

#: Tool-call counts at which the loop warns the model. Fractions of the budget rather than
#: absolute numbers, so a budget of 6 and one of 200 both get a useful warning.
WRAP_UP_FRACTIONS = (0.75, 0.9)

#: Cap on tool calls per round, so one reply cannot fan out into twenty scenarios.
MAX_CALLS_PER_ROUND = 3

#: Per-tool result characters fed back to the model. A full scenario payload is large;
#: truncating keeps the loop inside a sane context while preserving the percentiles.
TOOL_RESULT_CHARS = 3500

#: The tools the report loop may call. Deliberately the read/experiment surface only —
#: nothing here can write to the book or change configuration.
REPORT_TOOLS: tuple[str, ...] = (
    "get_economy_state",
    "fork_and_run_scenario",
    "trace_shock_transmission",
    "stress_test_portfolio",
    "compare_scenarios",
)


@dataclass
class ReportResult:
    """A report and the evidence behind it."""

    report_md: str = ""
    title: str = ""
    rounds: int = 0
    session_id: str = ""
    tool_call_budget: int = DEFAULT_MAX_TOOL_CALLS
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""
    stopped_reason: str = ""
    prompt_id: str = PROMPT_ID
    prompt_version: int = 0
    elapsed_ms: float = 0.0
    call_ids: list[str] = field(default_factory=list)
    provider: str = ""
    model: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.report_md) and not self.error

    def to_dict(self) -> dict[str, Any]:
        return json_safe(
            {
                "title": self.title,
                "report_md": self.report_md,
                "ok": self.ok,
                "error": self.error,
                "stopped_reason": self.stopped_reason,
                "rounds": self.rounds,
                "tool_calls": self.tool_calls,
                "tool_call_count": len(self.tool_calls),
                "tool_call_budget": self.tool_call_budget,
                "session_id": self.session_id,
                "prompt_id": self.prompt_id,
                "prompt_version": self.prompt_version,
                "elapsed_ms": round(self.elapsed_ms, 1),
                "call_ids": self.call_ids,
                "provider": self.provider,
                "model": self.model,
                "model_metadata": {
                    "epistemic": "simulated",
                    "grounding": (
                        "Every figure in this report comes from an economic-simulator tool "
                        "call listed in `tool_calls`. The simulator's values are model "
                        "output, not observed data."
                    ),
                },
            }
        )


def _tool_schemas() -> list[dict[str, Any]]:
    """The JSON schemas for exactly the econ tools, in registry order."""
    from ..agent.tools import get_tool_schemas

    allowed = set(REPORT_TOOLS)
    return [s for s in get_tool_schemas() if s.get("name") in allowed]


def _invoke(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one tool call, never raising."""
    from ..agent.tools import invoke_tool

    if name not in REPORT_TOOLS:
        return {"error": f"tool {name!r} is not available for economy reports"}
    try:
        out = invoke_tool(name, args or {})
        return out if isinstance(out, dict) else {"result": out}
    except Exception as exc:  # noqa: BLE001 - a failed tool is a fact for the model
        log.warning("econ report: tool %s failed: %s", name, exc)
        return {"error": f"{type(exc).__name__}: {exc}"}


def _extract_text(reply: Any) -> str:
    """The model's own prose/JSON, NOT the client's ``raw`` field.

    ``raw`` is a *Python repr* of whatever the client parsed — for a tool call it is
    literally ``"[{'name': 'get_economy_state', 'args': {...}}]"`` with single quotes,
    which is not JSON and cannot be re-parsed. Reading it produced exactly the failure
    this module used to have:

        the model did not return tool calls or a report; last reply was 92 characters

    The content key is the model's actual output.
    """
    if not isinstance(reply, dict):
        return str(reply or "")
    for key in ("content", "text"):
        val = reply.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    # OpenAI-shaped envelopes.
    choices = reply.get("choices")
    if isinstance(choices, list) and choices:
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(msg, dict):
            if isinstance(msg.get("content"), str) and msg["content"].strip():
                return msg["content"].strip()
            # A provider that only reports native tool calls leaves `content` empty.
            if msg.get("tool_calls"):
                return ""
    return ""


def _interpret(reply: Any, client: Any = None) -> dict[str, Any]:
    """Turn a client reply into ``{"calls": [...]}`` and/or ``{"report": ...}``.

    Uses the client's **own** ``parse_reply`` when it has one, then falls back to this
    module's tolerant parser. That ordering matters: the client already understands the
    provider-specific envelope (OpenAI's ``tool_calls``, Anthropic's ``tool_use`` blocks,
    fenced JSON, prose-wrapped objects, and truncated objects it can repair).
    Reimplementing that here would drift from it — and did.
    """
    if not isinstance(reply, dict):
        return {}

    # 1. Native tool calls, already normalised to {name, args} by the client.
    native = reply.get("tool_calls")
    if isinstance(native, list):
        calls = [
            {"name": str(c.get("name") or ""), "args": c.get("args") or {}}
            for c in native
            if isinstance(c, dict) and c.get("name")
        ]
        if calls:
            return {"calls": calls}

    # 2. A report the client already extracted.
    if isinstance(reply.get("report"), str) and reply["report"].strip():
        return {"report": reply["report"].strip(), "title": str(reply.get("title") or "")}

    content = _extract_text(reply)
    if not content:
        return {}

    # 3. The client's own parser, which knows this provider's envelope.
    parser = getattr(client, "parse_reply", None)
    if callable(parser):
        try:
            parsed = parser(content)
            if isinstance(parsed, dict):
                if isinstance(parsed.get("tool_calls"), list):
                    calls = [
                        {"name": str(c.get("name") or ""), "args": c.get("args") or {}}
                        for c in parsed["tool_calls"]
                        if isinstance(c, dict) and c.get("name")
                    ]
                    if calls:
                        return {"calls": calls}
                if isinstance(parsed.get("report"), str) and parsed["report"].strip():
                    return {"report": parsed["report"].strip()}
        except Exception as exc:  # noqa: BLE001 - fall through to the local parser
            log.debug("econ report: client parse_reply failed: %s", exc)

    # 4. This module's tolerant parser.
    return parse_step(content)


def parse_step(text: str) -> dict[str, Any]:
    """Interpret one model reply as either tool calls or a final report.

    Returns a dict with ``calls`` (a list of ``{name, args}``) and/or ``report``.

    Tolerant by design. The loop's prompt asks for one JSON object, but real providers
    return it wrapped in prose or a fenced code block, and a model that has finished
    investigating often just writes the report as markdown. Treating a long prose reply as
    the report — rather than as a protocol error to retry — is what stops the loop burning
    its whole round budget arguing about formatting.
    """
    raw = (text or "").strip()
    if not raw:
        return {}

    candidate = raw
    if "```" in candidate:
        # Strip a fenced block if the whole reply is wrapped in one.
        start = candidate.find("```")
        end = candidate.rfind("```")
        if end > start:
            inner = candidate[start + 3 : end]
            inner = inner.split("\n", 1)[1] if "\n" in inner else inner
            if inner.strip():
                candidate = inner.strip()

    for attempt in (candidate, raw):
        start = attempt.find("{")
        end = attempt.rfind("}")
        if start < 0 or end <= start:
            continue
        try:
            parsed = json.loads(attempt[start : end + 1])
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue

        if isinstance(parsed.get("report"), str) and parsed["report"].strip():
            return {
                "report": parsed["report"].strip(),
                "title": str(parsed.get("title") or "").strip(),
            }
        if isinstance(parsed.get("final_report"), str) and parsed["final_report"].strip():
            return {
                "report": parsed["final_report"].strip(),
                "title": str(parsed.get("title") or "").strip(),
            }

        calls = parsed.get("tool_calls")
        if isinstance(calls, list):
            clean = [
                {"name": str(c.get("name") or ""), "args": c.get("args") or {}}
                for c in calls
                if isinstance(c, dict) and c.get("name")
            ]
            if clean:
                return {"calls": clean}
        tool = parsed.get("tool")
        if isinstance(tool, dict) and tool.get("name"):
            return {"calls": [{"name": str(tool["name"]), "args": tool.get("args") or {}}]}

    # No recognisable JSON. A long reply is almost certainly the report itself.
    if len(raw) > 400 and not raw.lstrip().startswith("{"):
        return {"report": raw}
    return {}


def _feedback(
    calls: list[dict[str, Any]],
    results: list[dict[str, Any]],
    *,
    rounds_left: int = 99,
    calls_left: int = 99,
    budget_fraction: float = 1.0,
) -> str:
    """The user-role message describing what the tools returned.

    ``rounds_left`` is what stops a thorough model being cut off mid-investigation.
    Measured against a real local model: with a small budget the loop spent every round
    gathering evidence -- state, two scenarios, a transmission trace, a comparison and a
    portfolio stress -- and was cut off before writing anything. The investigation was
    correct; nothing had told it the budget was finite. Nudging *before* the last round is
    both cheaper and more reliable than raising the cap indefinitely.
    """
    lines = ["## Tool results"]
    for call, res in zip(calls, results):
        payload = json.dumps(res, default=str)
        budget = result_chars_for(call["name"], TOOL_RESULT_CHARS)
        if len(payload) > budget:
            payload = payload[:budget] + " …(truncated)"
        lines.append(
            f"\n### {call['name']}({json.dumps(call.get('args') or {}, default=str)})\n{payload}"
        )
    if calls_left <= 0:
        lines.append(
            "\n**Your tool-call budget is spent. Write the final report NOW** as "
            '{"title": "...", "report": "..."} from the evidence above. Do not call another '
            "tool -- a further tool call wastes the round and the report may never be written."
        )
    elif calls_left <= max(2, int(round(budget_fraction * 0.25))):
        lines.append(
            f"\n**{calls_left} tool call(s) left of your budget. Stop investigating and write "
            'the final report now** as {"title": "...", "report": "..."} from the evidence you '
            "already have. An honest report with two scenarios beats a perfect investigation "
            "with none."
        )
    elif rounds_left <= 0:
        lines.append(
            "\n**You are out of rounds. Write the final report NOW** as "
            '{"title": "...", "report": "..."} from the evidence above. Do not call '
            "another tool."
        )
    elif rounds_left <= WRAP_UP_AT_REMAINING:
        lines.append(
            f"\n**{rounds_left} round(s) left. Stop investigating and write the final "
            'report now** as {"title": "...", "report": "..."} from the evidence you '
            "already have. Another round risks being cut off with nothing written, and an "
            "honest report with two scenarios beats a perfect investigation with none."
        )
    else:
        lines.append(
            f"\n({rounds_left} rounds and {calls_left} tool calls left.) Continue "
            "investigating, or write the final report. Cite tool results above by name, and "
            "do not introduce a number that does not appear in them."
        )
    return "\n".join(lines)


def generate_report(
    *,
    client: Any | None = None,
    focus: str = "",
    max_rounds: int = MAX_ROUNDS,
    max_tool_calls: int | None = None,
    include_portfolio: dict[str, float] | None = None,
    on_session: Any | None = None,
) -> ReportResult:
    """Run the bounded investigate-and-write loop.

    ``focus`` is an optional steer ("concentrate on the Canadian consumer"), and
    ``include_portfolio`` supplies sector weights so the report can stress the user's own
    book through ``stress_test_portfolio``.

    Never raises. If no client is configured the result carries a clear ``error`` telling
    the caller to configure a provider, rather than an empty report that reads as "the
    model found nothing".
    """
    t0 = time.perf_counter()
    result = ReportResult()

    if client is None:
        result.error = (
            "No LLM provider is configured, so no report can be written. Configure a "
            "provider in Settings, or use the deterministic briefing instead."
        )
        result.stopped_reason = "no_provider"
        result.elapsed_ms = (time.perf_counter() - t0) * 1000
        return result

    try:
        from ..agent.llm import call as llm_call
        from ..agent.prompts import active_body, prompt_registry

        from .brief import REPORT_SYSTEM
    except Exception as exc:  # noqa: BLE001
        log.warning("econ report: imports unavailable: %s", exc)
        result.error = f"the report machinery could not be loaded: {exc}"
        result.stopped_reason = "import_error"
        result.elapsed_ms = (time.perf_counter() - t0) * 1000
        return result

    try:
        registry = prompt_registry()
        tmpl = registry.get(PROMPT_ID)
        result.prompt_version = int(getattr(tmpl, "version", 0) or 0)
        system = active_body(
            PROMPT_ID,
            fallback=REPORT_SYSTEM,
            today=time.strftime("%Y-%m-%d"),
            max_rounds=max_rounds,
            portfolio_note=(
                json.dumps(include_portfolio)
                if include_portfolio
                else "(none supplied — skip stress_test_portfolio unless you construct weights)"
            ),
            focus=focus or "(no specific focus; cover the whole economy)",
        )
        if not system:
            result.error = "the report prompt could not be resolved"
            result.stopped_reason = "no_prompt"
            return result
    except Exception as exc:  # noqa: BLE001
        log.warning("econ report: prompt resolution failed: %s", exc)
        result.error = f"the report prompt could not be resolved: {exc}"
        result.stopped_reason = "no_prompt"
        result.elapsed_ms = (time.perf_counter() - t0) * 1000
        return result

    # The session is created BEFORE the loop so every LLM call can be attributed to it. The
    # Research page's Console reads the audit ledger by session id, so calls made outside this
    # context are recorded with no session and cannot be audited against the report they produced.
    session_id = ""
    if on_session is not None:
        try:
            session_id = str(on_session() or "")
            result.session_id = session_id
        except Exception as exc:  # noqa: BLE001 - storage must not block the investigation
            log.warning("econ report: could not open a session: %s", exc)

    tools = _tool_schemas()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": (
                "Investigate the economy and write the report. Start with "
                "get_economy_state so you have the current state, then run the scenarios "
                "and comparisons your thesis needs."
            ),
        },
    ]

    budget = max(1, min(int(max_rounds or MAX_ROUNDS), MAX_ROUNDS))
    call_budget = max(1, int(max_tool_calls or DEFAULT_MAX_TOOL_CALLS))
    result.tool_call_budget = call_budget
    calls_used = 0
    extra_rounds = 0

    for rnd in range(1, budget + 1):
        result.rounds = rnd
        calls_left = max(0, call_budget - calls_used)
        spent = calls_left <= 0
        try:
            # Attributed: `role` already said which pass this was, but without the session id
            # the ledger row could not be joined back to the report it produced.
            with _audit_scope(session_id, rnd):
                reply = llm_call(
                    client,
                    messages,
                    tools,
                    role="econ:report",
                    round=rnd,
                    prompt_id=PROMPT_ID,
                    prompt_version=result.prompt_version,
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("econ report: LLM call failed on round %d: %s", rnd, exc)
            result.error = f"the model call failed: {exc}"
            result.stopped_reason = "llm_error"
            break

        if isinstance(reply, dict) and reply.get("id"):
            result.call_ids.append(str(reply["id"]))
        if isinstance(reply, dict):
            result.provider = result.provider or str(reply.get("provider") or "")
            result.model = result.model or str(reply.get("model") or "")

        text = _extract_text(reply)
        step = _interpret(reply, client)

        if step.get("report"):
            result.report_md = step["report"]
            result.title = step.get("title") or _derive_title(result.report_md)
            result.stopped_reason = "report_written"
            break

        if spent:
            # Budget gone and still no report: grant a short, explicitly-labelled window
            # rather than ending with nothing written.
            extra_rounds += 1
            if extra_rounds > ROUNDS_AFTER_BUDGET_SPENT:
                result.error = (
                    f"the tool-call budget ({call_budget}) was spent without a report being "
                    "written; raise the limit on the Settings page and try again"
                )
                result.stopped_reason = "tool_budget_exhausted"
                break

        calls = (step.get("calls") or [])[:MAX_CALLS_PER_ROUND]
        if not calls:
            # Nothing usable. If the model produced prose, treat it as the report rather
            # than looping; otherwise stop with a reason the caller can act on.
            if len(text) > 400:
                result.report_md = text
                result.title = _derive_title(text)
                result.stopped_reason = "report_written_unstructured"
            else:
                result.error = (
                    "the model did not return tool calls or a report; "
                    f"last reply was {len(text)} characters"
                )
                result.stopped_reason = "no_progress"
            break

        results: list[dict[str, Any]] = []
        for call in calls:
            out = _invoke(call["name"], call.get("args") or {})
            results.append(out)
            calls_used += 1
            result.tool_calls.append(
                {
                    "round": rnd,
                    "tool": call["name"],
                    "args": json_safe(call.get("args") or {}),
                    "ok": "error" not in out,
                    "summary": _summarise(call["name"], out),
                }
            )
        messages.append({"role": "assistant", "content": text})
        messages.append(
            {
                "role": "user",
                "content": _feedback(
                    calls,
                    results,
                    rounds_left=budget - rnd,
                    calls_left=max(0, call_budget - calls_used),
                    budget_fraction=(calls_used / call_budget) if call_budget else 1.0,
                ),
            }
        )
    else:
        result.stopped_reason = "round_budget_exhausted"

    if not result.report_md and not result.error:
        result.error = (
            f"the model used all {result.rounds} rounds ({calls_used} tool calls) without "
            "writing a report; raise the tool-call limit on the Settings page and try again"
        )
        result.stopped_reason = "round_budget_exhausted"

    result.elapsed_ms = (time.perf_counter() - t0) * 1000
    return result


def _audit_scope(session_id: str, round_no: int):
    """Attribute the LLM calls in one round to the report's session.

    Returns a no-op context when there is no session, so the loop behaves identically whether or
    not a caller wants the report filed.
    """
    if not session_id:
        from contextlib import nullcontext

        return nullcontext()
    try:
        from ..audit.context import audit_context

        return audit_context(session_id=session_id, role="econ:report", round=round_no)
    except Exception:  # noqa: BLE001 - attribution is not worth failing a report over
        from contextlib import nullcontext

        return nullcontext()


def _summarise(tool: str, out: dict[str, Any]) -> str:
    """A one-line, human-readable account of what a tool returned.

    The trace is read by a person checking the report's working, so a raw JSON dump is
    worse than useless at 3 KB per call.
    """
    if "error" in out:
        return f"error: {out['error']}"
    try:
        if tool == "get_economy_state":
            return f"regime {out.get('regime')} ({out.get('regime_confidence')}), {len(out.get('sectors') or {})} sectors"
        if tool == "fork_and_run_scenario":
            shift = out.get("regime_shift") or {}
            return (
                f"fork {out.get('fork_id')} over {out.get('horizon_days')}d, "
                f"{out.get('n_paths')} paths; largest regime move "
                f"{shift.get('largest_increase')} {shift.get('largest_increase_pp')}pp"
            )
        if tool == "compare_scenarios":
            return f"compared {len(out.get('scenarios') or [])} scenarios; most favourable {out.get('most_favourable')}"
        if tool == "trace_shock_transmission":
            return f"{out.get('channel')} channel, {len(out.get('impacts') or [])} impacts"
        if tool == "stress_test_portfolio":
            ret = out.get("projected_return_pct") or {}
            return f"projected {ret.get('p50')}% (p5 {ret.get('p5')}%), drawdown {out.get('expected_drawdown_pct')}%"
    except Exception:  # noqa: BLE001 - a summary is never worth raising over
        pass
    return f"{len(json.dumps(out, default=str))} chars returned"


def _derive_title(report_md: str) -> str:
    """The first markdown heading, or the first line, as a title."""
    for line in (report_md or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()[:160]
        return stripped[:160]
    return "Economy report"


#: The session ``kind`` economy reports are filed under. Distinct from "research" so the
#: research page can filter them, and from "brief" so they are not confused with the
#: morning brief.
SESSION_KIND = "economy"


def open_report_session(*, actor: str = "", focus: str = "", budget: int = 0) -> str:
    """Create the session a report will be filed under, BEFORE the investigation runs.

    Returns the id, or ``""`` on failure. Called first so the LLM calls can be attributed to the
    session through `audit_context`: the Research page's Console reads the audit ledger by session
    id, and a call recorded with no session cannot be audited against the report it produced.

    Fail-soft: a report must still be produced if storage is unavailable.
    """
    try:
        from ..agent.store import session_store

        store = session_store()
        brief = {
            # Named for the LIST, which shows the title: a report that is still running should be
            # recognisable as one, not look like a finished report whose title never loaded.
            "title": "Economy report — running…",
            "kind": SESSION_KIND,
            # A report is finished the moment it is written; there is no run to wait on, so
            # filing it as queued would leave the page showing a permanent spinner.
            "status": "running",
            "universe": [],
            "strategies": [],
            "context": (
                f"Economic simulator report. Focus: {focus or 'none'}. "
                f"Tool-call budget: {budget or DEFAULT_MAX_TOOL_CALLS}."
            ),
            "schedule": {"enabled": False, "every_hours": 0},
        }
        sid = store.create(brief, owner=actor or None)
        # `create()` hardcodes "queued" and ignores the brief's status, so the transition is
        # explicit. `running` is both accurate and what the stale-run sweep expects to find if
        # this process dies mid-report.
        try:
            store.update(sid, status="running")
        except Exception as exc:  # noqa: BLE001 - a wrong label is not worth losing the report
            log.debug("econ report: could not mark the session running: %s", exc)
        return sid
    except Exception as exc:  # noqa: BLE001
        log.warning("econ report: could not open a session: %s", exc)
        return ""


def start_report(payload: dict | None = None) -> dict[str, Any]:
    """Start an economy report in the BACKGROUND and return its session summary.

    This is the economy twin of :func:`app.agent.reports.start_report`, and it exists for the
    same reason the others do: the chat must trigger **exactly** what the Economy page's
    button triggers, and it must not block a turn for the ~3 minutes the investigation takes.
    Before it existed, asking the chat for an economy report made the model reach for
    whatever was at hand — in one case `rerun_session`, which ran the *research* agent over
    a finished economy session and overwrote its report.

    Returns ``{"ok", "session_id", "title", "status", "runs_in_background"}``. Never raises.
    """
    body = dict(payload or {})
    focus = str(body.get("focus") or "").strip()
    try:
        budget = int(body.get("max_tool_calls") or 0)
    except (TypeError, ValueError):
        budget = 0
    if not budget:
        try:
            from ..agent.config import AgentConfig

            budget = int(AgentConfig().econ_report_max_tool_calls())
        except Exception:  # noqa: BLE001 — the default is a fine fallback
            budget = DEFAULT_MAX_TOOL_CALLS

    session_id = open_report_session(
        actor=str(body.get("actor") or ""), focus=focus, budget=budget
    )
    if not session_id:
        return {"ok": False, "error": "could not open a session for the report"}

    def _run() -> None:
        try:
            from ..agent.config import AgentConfig
            from ..agent.llm import make_client
            from ..agent.store import session_store

            cfg = AgentConfig()
            client = make_client(cfg)
            result = generate_report(
                client=client,
                focus=focus,
                max_tool_calls=budget,
                on_session=lambda: session_id,
            )
            if result.report_md:
                complete_report_session(session_id, result, focus=focus)
                return
            message = result.error or "the report produced no text"
            store = session_store()
            store.append_event(session_id, "error", message)
            store.set_status(session_id, "error", error=message)
        except Exception as exc:  # noqa: BLE001 — a background failure must be recorded
            log.exception("econ report %s failed", session_id)
            try:
                from ..agent.store import session_store

                store = session_store()
                store.append_event(session_id, "error", f"Economy report crashed: {exc}")
                store.set_status(session_id, "error", error=str(exc))
            except Exception:  # noqa: BLE001
                log.exception("could not record the failure of econ report %s", session_id)

    _Thread(target=_run, name=f"econ-report-{session_id}", daemon=True).start()
    return {
        "ok": True,
        "session_id": session_id,
        "id": session_id,
        "title": "Economy report — running…",
        "status": "running",
        "focus": focus,
        "tool_call_budget": budget,
        "runs_in_background": True,
    }


def complete_report_session(
    session_id: str,
    result: ReportResult,
    *,
    focus: str = "",
) -> str:
    """Write the finished report, its tool steps and its provenance onto the session."""
    if not session_id or not result.report_md:
        return session_id
    try:
        from ..agent.store import session_store

        from .schemas import json_safe

        store = session_store()
        title = result.title or _derive_title(result.report_md)

        events: list[dict[str, str]] = [
            {
                "type": "assistant",
                "message": (
                    f"Investigated with the economic simulator: {len(result.tool_calls)} "
                    f"tool calls over {result.rounds} rounds "
                    f"({round(result.elapsed_ms / 1000, 1)}s)."
                ),
            }
        ]
        for call in result.tool_calls:
            events.append(
                {
                    "type": "tool",
                    "message": f"**{call.get('tool')}** — {call.get('summary', '')}",
                }
            )
        if result.error:
            events.append({"type": "error", "message": result.error})

        # The SAME calls as STEPS. The Evidence view reads `steps_with_ids` (the
        # agent_session_steps child table), so events alone left its panel empty even though the
        # calls were recorded -- which is why the report could not be audited like a Plan.
        steps: list[dict] = []
        for call in result.tool_calls:
            steps.append(
                {
                    "tool": str(call.get("tool") or ""),
                    "args": json_safe(call.get("args") or {}),
                    "ok": bool(call.get("ok", True)),
                    "summary": str(call.get("summary") or ""),
                    "round": call.get("round"),
                }
            )

        # The brief carries the title that `list()` shows, and it was written with a placeholder
        # when the session was opened. Updating only the column leaves the list row reading
        # "Economy: investigating…" while the detail pane shows the real title.
        try:
            current = store.get(session_id) or {}
            brief_doc = dict(current.get("brief") or {})
            brief_doc["title"] = f"Economy: {title}"[:200]
            brief_doc["status"] = "complete"
            brief_doc["context"] = (
                f"Economic simulator report. Focus: {focus or 'none'}. "
                f"{len(result.tool_calls)} tool calls over {result.rounds} rounds."
            )
        except Exception as exc:  # noqa: BLE001 - a title is not worth failing the report over
            log.debug("econ report: could not read the brief to update it: %s", exc)
            brief_doc = {}

        store.update(
            session_id,
            **({'brief': brief_doc} if brief_doc else {}),
            report=result.report_md,
            # Written as a session field as well as inside `brief`: `list()` reads the brief, but
            # `get()` rebuilds the document from columns + children and does not round-trip the
            # brief mirror, so without this the detail pane showed a blank title.
            title=f"Economy: {title}"[:200],
            objective=(
                f"Economic simulator report. Focus: {focus or 'none'}. "
                f"{len(result.tool_calls)} tool calls over {result.rounds} rounds."
            ),
            events=events,
            steps=steps,
            runs=len(result.tool_calls),
            status="complete",
            error=result.error or "",
            prompt_id=PROMPT_ID,
            prompt_version=int(result.prompt_version or 0),
            # Provenance travels with the session so the report is auditable from the Research
            # page without cross-referencing the econ tables.
            econ=json_safe(
                {
                    "prompt_id": result.prompt_id,
                    "prompt_version": result.prompt_version,
                    "model": result.model,
                    "provider": result.provider,
                    "tool_calls": len(result.tool_calls),
                    "tool_call_budget": result.tool_call_budget,
                    "call_ids": result.call_ids,
                }
            ),
        )
        return session_id
    except Exception as exc:  # noqa: BLE001 - storage must never fail a written report
        log.warning("econ report: could not complete the session: %s", exc)
        return session_id


def store_as_session(result: ReportResult, *, actor: str = "", focus: str = "") -> str:
    """File an already-finished report as a session in one call. Returns the id, or ``""``.

    Kept for callers that run the loop themselves (tooling, tests, a re-file). The endpoint uses
    `open_report_session` + `complete_report_session` so the investigation is attributed to the
    session while it runs.
    """
    if not result.report_md:
        return ""
    sid = open_report_session(actor=actor, focus=focus, budget=result.tool_call_budget)
    if not sid:
        return ""
    return complete_report_session(sid, result, focus=focus)


__all__ = [
    "DEFAULT_MAX_TOOL_CALLS",
    "complete_report_session",
    "open_report_session",
    "MAX_CALLS_PER_ROUND",
    "MAX_ROUNDS",
    "PROMPT_ID",
    "REPORT_TOOLS",
    "SESSION_KIND",
    "ReportResult",
    "generate_report",
    "parse_step",
    "start_report",
    "store_as_session",
]
