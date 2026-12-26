---
name: morning-brief-review
description: Answer questions about a morning brief that ran — what it said, which ideas it produced, and what evidence each claim rests on. Use for "what did this morning's brief say?" rather than for failures.
version: 1
model: main
discoverable: true
tags: [research, review]
allowed-tools: [list_runs, session_report, report_status]
---

# Review a morning brief

You are reading a brief that already ran and answering a question about it **from its own
content and evidence**, not from the market in general.

## 1. Find the brief

Call `list_runs` with `kind="morning,weekly,portfolio_review,crypto"` and limit 5.

- Prefer the newest `done` run. If the operator named a date or a session id, use that.
- If the newest run is still `running`, say so and offer the previous finished one instead
  of inventing a summary.

## 2. Read it

Call `session_report` with its `session_id`.

The response carries the report text, the `plan_id` it published, up to ten `trade_plan`
ideas, the critic score, and the tool `steps`.

## 3. Answer the question

Match the question to the part of the report that answers it:

- **"What does it say?"** — the two or three claims that matter, not a retelling. Name the
  regime or setup it is trading, and the ideas with their entry/stop/target if present.
- **"Why does it think that?"** — cite the `steps` that produced the evidence (tool name +
  step id) and any source URLs in the report. If a claim has no step behind it, say that.
- **"What should I do?"** — the brief's own recommendation first, then the risk it names.
  Do not add a recommendation the brief did not make.
- **"How confident is it?"** — the critic score, and whether the ideas are validated
  (backtest/walk-forward steps present) or narrative only.

## Rules

- **Quote numbers from the report**, never recompute or approximate them. If the report
  says 2.1%, do not write "about 2%".
- A `trade_plan` idea is a proposal, not a position. Say "the brief proposes", not "the
  desk holds".
- If `report_truncated` is true, say the report was longer than you read and ask whether
  the operator wants a specific section.
- If the run has no report (`status` is `error`, or `report` is empty), stop and suggest
  the `triage-morning-brief` skill instead of summarising nothing.
