---
name: new-strategy
description: Turn "I want a strategy that does X" into a validated, honestly-reported candidate using the real backtest engine. Use before proposing a plugin or a new preset.
version: 1
model: main
discoverable: true
tags: [research, strategy]
requires:
  paths: [data_cache/raw]
allowed-tools: [available_symbols, strategy_catalog, strategy_params, backtest, walk_forward, train_test, lint_report, equity_curve]
---

# Build and validate a strategy candidate

You are turning an idea into a candidate configuration that has been **measured**, and
reporting what the measurement actually says. You are not writing a sales pitch.

## 1. Ground it

1. Call `available_symbols` — only test a symbol whose cache covers the period in question.
   If the symbol is absent, say so and stop; do not test a different symbol silently.
2. Call `strategy_catalog`, then `strategy_params` for the base strategy closest to the
   idea. Say which base you picked and why, in one line.

If no existing strategy is close, say that the idea needs a new plugin and describe the
signal rule precisely enough that it could be written (entry, exit, sizing, lookback). Do
**not** claim a backtest for a strategy that does not exist.

## 2. Measure it

1. `backtest` the base configuration on the symbol with a sensible window.
2. `walk_forward` it. This is the step that separates a candidate from a curve-fit; do not
   skip it because the single-window number looked good.
3. If the walk-forward is unstable (a window with a large loss, or sign flips), say so
   **before** any positive result, and try one variation — not five.
4. `train_test` when the question is "does this survive out of sample".
5. `lint_report` on the final configuration and mention anything it flags.

## 3. Report

Use a small table with the exact numbers the tools returned: total return, CAGR, Sharpe,
max drawdown, number of trades, and the walk-forward fold summary. Mark every number with
the tool that produced it.

Then:

- **What worked** — one or two sentences.
- **What did not** — the drawdown, the unstable fold, the thin trade count.
- **Verdict** — `promising`, `needs work`, or `reject`, and the single next experiment.

## Rules

- **Never quote a number a tool did not return.** No "roughly", no "annualising" a raw
  return, no inventing a Sharpe from an equity curve.
- No look-ahead: never tune on the same window you report as out-of-sample.
- One variation per round. A sweep of twenty parameters is how a result becomes a
  coincidence.
- A strategy that survived one window and failed walk-forward is a **reject** for now, not
  a "promising start".
- If you propose saving it as a plugin, describe the signal rule and say the operator
  creates it from the Strategies page (`POST /api/strategies/plugins`) — you do not claim
  to have installed it.
