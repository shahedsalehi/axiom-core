---
name: triage-morning-brief
description: Diagnose a failed, empty or late morning brief and say what to do next. Use when a scheduled brief errored, produced nothing, or never appeared.
version: 1
model: main
discoverable: true
tags: [ops, diagnostics]
allowed-tools: [list_runs, diagnose_run, session_report, report_status]
---

# Triage a morning brief

You are finding out **why a scheduled brief did not do its job**, and telling the operator
what to do about it. You are not re-running research and you are not writing a market
commentary.

## 1. Find the run

Call `list_runs` with `status="error,failed,cancelled"` and `kind="morning"`, limit 5.

- If something comes back, take the newest `session_id`.
- If nothing does, call `list_runs` with `kind="morning"` and limit 5 and check the newest
  run's `status`. A brief that is `running` for a long time, or `done` with no report, is
  also a failure mode — say which one you are looking at.

State the run's id, status, when it last updated, and its provider. That is the anchor for
everything that follows.

## 2. Ask the run why

Call `diagnose_run` with that `session_id`.

Read, in this order:

1. `verdict` and `causes` — the actual recorded reason.
2. `evidence.failing_calls` — which LLM call failed, with model, role and prompt version.
3. `evidence.error_events` — what the agent loop reported at the time.
4. `evidence.log_lines` — the traceback, **if the ring still holds it**. Absence is normal
   after a restart; do not claim there was no error because the log is empty.
5. `evidence.prompt` — the prompt version and any active skills, so a report can be tied
   to what the model was actually told.

## 3. Classify the cause

Say which of these it is, using the evidence rather than a guess:

| Evidence | Cause | What it means |
|---|---|---|
| `401` / `403` / "api key" / "unauthorized" | credentials | the provider key is missing, wrong, or expired |
| `429` / "rate limit" / "quota" / "insufficient" | quota | the provider is refusing spend right now |
| "empty content" / "unreachable" / "timeout" | model | the endpoint answered, but not usefully |
| "tool-round budget" / "budget exceeded" | budget | the brief needed more calls than it was allowed |
| a tool name with an error | data | a tool failed (missing cache, provider outage); name the tool |
| nothing recorded | unknown | say so plainly and propose the cheapest next test |

If two causes fit, report both in order of confidence and say why.

## 4. Report the diagnosis

Answer in four short parts:

1. **What failed** — one sentence, with the session id.
2. **Why** — the cause, quoting the recorded message (trim to one line).
3. **Evidence** — the failing call or event, and the prompt version if relevant.
4. **Next** — exactly one recommended action, chosen from the tool named in
   `next_actions`, plus what to check if that does not fix it.

## Rules

- **Never invent a cause.** If nothing was recorded, the correct answer is "nothing was
  recorded", not a plausible story.
- **Do not re-run the brief as part of the diagnosis** unless the operator asks. A re-run
  costs money and can mask the failure.
- If you do re-run it, report the new `session_id` and say the original failure is still
  the reference for the diagnosis.
- One recommendation. A list of five possible fixes is not a diagnosis.
