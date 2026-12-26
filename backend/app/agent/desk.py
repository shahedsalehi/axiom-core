"""The daily Desk Run: idea generation + exit advice in one brief.

This replaces the morning brief as the *trading* deliverable. The morning brief is a market
commentary piece written for a day trader ("what is in play today", calls and puts); this one is
written for a swing desk:

* it is handed the owner's **policy** (bands, risk budget, instruments) and the **book**,
* it gets a bounded **candidate list** from the deterministic funnel (never free choice),
* it must return a verdict for every position the monitor flagged (hold/trim/close/tighten),
* and 0-3 new ideas, or an explicit "no trade" — which is a recorded result, not a failure.

The model still does not size anything: `app.execution.oms` sizes from the risk budget and
gates on the policy, so an idea that survives the brief can still be refused by arithmetic.
"""

from __future__ import annotations

import logging
from datetime import date

log = logging.getLogger("axiom.agent.desk")

DESK_BRIEF = """\
You are the swing desk for a solo trader. Today is {today}.

## The trader's policy (deterministic — obey it)
{policy_block}

## Stance and pace (deterministic)
{stance_block}
{planner_block}

## The book
{book_block}

## Positions needing a decision (from the deterministic monitor)
{flags_block}

## Candidate list (the ONLY symbols you may propose a new trade in)
{candidates_block}

## Realised record per setup (from closed trades — weigh it, do not restate it as a forecast)
{setup_block}

## Regime
{regime_block}

## Data
Bars as of {data_date}. If that is older than the last completed session, say so and do not
pretend the levels are fresh.

## Research standard — this is a research desk, not a headline scanner
The weekly and morning briefs are the quality bar. A desk run that makes five tool calls is
incomplete. You have the full tool set and a large round budget: use 30-50 calls when the evidence
requires it, and batch independent calls into ONE round with the tool_calls array. Where generic
guidance elsewhere says to stop at 3-6 experiments or 1-2 validations per idea, this brief
overrides it: every symbol in the plan gets the full protocol below.

### Every symbol in the trade plan needs an evidence trail
That includes a held position you trim, close or hold, not just a new idea.
For a held position:
- `technicals_snapshot` (and `live_quotes` when you need a current price);
- `market_news` + `read_article` on the story that matters this week, plus `market_sentiment`;
- `earnings_calendar` when earnings fall inside the horizon;
- `backtest` and `walk_forward` of the setup or trend that opened it (or the closest catalog
  strategy, and say so) so the verdict is evidence-based rather than prose;
- `monte_carlo` for the hold-versus-trim P&L distribution when size is the question;
- `correlation` / `stress_test_portfolio` when concentration or the whole book is the issue.

Before the first backtest, call `strategy_catalog` once and `strategy_params` for the strategy you
pick; if none matches the thesis, use `strategy_compare` and state the proxy you used. Start every
run with `get_economy_state` for the regime, and use `fork_and_run_scenario` / `compare_scenarios`
when rates, the dollar, credit or a commodity drives the idea.

### Every NEW idea needs both validation tracks
(A) News and sentiment: `web_search` the ticker/sector, `read_article` at least one high-signal
    source, `market_sentiment`, and `market_news` if the snapshot is thin. Summarise the catalyst,
    the sentiment and your confidence.
(B) Mathematical validation: `backtest`, `parameter_sweep`, `walk_forward`,
    `strategy_significance`, `hmm_regimes` and `monte_carlo`. Add `train_test` or
    `strategy_compare` when comparing alternatives. Report win rate, average return, max drawdown,
    Sharpe, the out-of-sample result and the regime breakdown. For an option, also
    `option_analytics`, `option_price`, `option_expiries` and the bid/ask spread.
(C) Macro: when the thesis depends on rates, the dollar, credit or a commodity, run
    `get_economy_state`, `fork_and_run_scenario` and `compare_scenarios`, and label every figure
    as model output rather than observed data.
(D) Book fit: `correlation` against the holdings, the bucket's headroom, and the policy's
    instrument and risk rules.
- One in-sample backtest is not validation. Report the numbers that argue AGAINST the idea too.
- If a tool fails or returns nothing, name the tool and treat that as missing evidence — never
  fill the gap with a number you did not observe.

## Evidence trail (MANDATORY — the auto-check rejects an idea without it)
Before the `## TRADE PLAN` block, write one block per symbol in the plan, in exactly this form:

**Evidence Trail for TICKER:**
- News sources: the articles you read, with source names and URLs
- Sentiment: score (label) from provider, or "no score returned by market_sentiment"
- Technicals: close, ATR, support/resistance, the scorecard values you observed
- Backtest: strategy, period, Sharpe, max drawdown, win rate, average return
- Walk-forward: out-of-sample Sharpe and whether the edge persisted
- Monte Carlo: the tail/percentile result you actually observed
- Regimes: bull / bear / high-vol behaviour
- Macro/economy: the scenario and the model-output figures, or "not material to this thesis"
- Book fit: correlation with holdings, bucket headroom, risk budget
- Confidence: HIGH / MED / LOW from the convergence of the evidence

Write the ticker immediately after "for", with no parenthetical suffix: the parser keys on
`Evidence Trail for TICKER:`. A block is required for every symbol that appears in the trade plan.

## Your job — two sections, in this order

### 1. Exit verdicts
For EVERY open position listed in the book, return exactly one verdict:
`hold`, `trim` (give a fraction of the position: 0.25/0.5/0.75), `close`, or `tighten_stop`
(give the new stop level). Run the exit evidence protocol above for each symbol first. Tie the
reason to the original thesis, the R multiple and the new evidence. If the monitor flagged
"no live stop", say "restore the stop" first — that is not a thesis question.

### 2. New ideas — 0 to 3, and only from the candidate list
Rules:
- A holding period of 3-30 trading days. This is NOT a day trade; never write "today's play".
- Executable instruments: stocks, ETFs, inverse ETFs, and single-leg long calls/puts.
  NO short selling, no spreads, no selling premium. A bearish view is an inverse ETF or a put.
- Every idea needs: entry (absolute price), stop (absolute price, structure-based), at least
  one target, a horizon, a setup_type from the candidate, and an invalidation rule in words.
- Run the full validation protocol above before you write the idea. The funnel's statistics are a
  starting point, not a substitute for your own backtest, walk-forward, Monte Carlo and news scan.
- Size NOTHING. Do not invent a share count, a dollar risk or a position percentage: the
  executor sizes from the risk budget and will refuse an unsafe idea.
- If no new candidate clears the bar, explain why in prose. Keep the existing-position verdicts
  in the ideas array. Use an empty array only when there are no open positions and no new ideas.

## Tool budget
There is no three-call cap. Use as many calls as the evidence needs — 30-50 is normal for this run.
Batch independent calls into one round. Do NOT re-run an identical call; the system skips it.
Stop when every symbol in the plan has a complete evidence trail, or when a tool cannot answer.

## Output format (MANDATORY)
Write the review as markdown, then END with EXACTLY:

## TRADE PLAN
```json
{{"ideas": [
  {{"symbol": "XLE", "instrument": "etf", "side": "long", "action": "open",
    "bucket": "satellite", "setup_type": "pullback_in_uptrend",
    "entry": 92.4, "stop": 88.1, "targets": [{{"price": 101.0, "fraction": 0.5}}, {{"price": 106.0, "fraction": 0.5}}],
    "horizon_days": 15, "invalidation": "daily close below 88.10", "conviction": "medium",
    "thesis": "two sentences, citing the evidence you actually read"}},
  {{"symbol": "NVDA", "action": "trim", "ledger_id": "abc123", "size": "50%",
    "thesis": "why half, not all"}}
]}}
```

For a position verdict, `ledger_id` must be the id shown in the book. Never invent one.

The JSON must be valid (no trailing commas). ONLY numbers you observed, never invent.
"""


def _book_block(rows: list[dict], snap: dict | None = None) -> str:
    lines = []
    if snap:
        parts = [
            "{} {:.1f}%{}".format(
                name,
                data.get("pct") or 0.0,
                " (target {:.0f}%)".format(data["target"]) if data.get("target") is not None else "",
            )
            for name, data in (snap.get("buckets") or {}).items()
        ]
        lines.append(
            "NAV {:,.2f} | {} | cash {:.1f}% | open risk {:.2f}% | trades this week {}".format(
                snap.get("nav") or 0.0,
                " / ".join(parts),
                snap.get("cash_pct") or 0.0,
                snap.get("open_risk_pct") or 0.0,
                snap.get("trades_this_week") or 0,
            )
        )
    if rows:
        lines.append("")
        for row in rows:
            lines.append(
                "- id {id} | {sym} | {bucket} | qty {qty} | entry {entry} | stop {stop} | "
                "target {target} | {status}{manual}".format(
                    id=row.get("id"),
                    sym=row.get("symbol"),
                    bucket=row.get("bucket"),
                    qty=row.get("qty"),
                    entry=row.get("avg_entry"),
                    stop=row.get("stop_plan"),
                    target=row.get("target_plan"),
                    status=row.get("status"),
                    manual=" | EXTERNAL (manual broker)" if not row.get("tradable", True) else "",
                )
            )
            if row.get("thesis"):
                lines.append("    thesis: " + str(row["thesis"])[:300])
    else:
        lines.append("- (no open positions in the ledger)")
    return "\n".join(lines)


def _flags_block(flags: list[dict]) -> str:
    if not flags:
        return "- (the monitor has nothing to escalate — still give a once-a-week thesis check)"
    lines = []
    for flag in flags:
        lines.append(
            "- [{sev}] {sym} ({rule}): {msg}".format(
                sev=str(flag.get("severity")).upper(),
                sym=flag.get("symbol") or "book",
                rule=flag.get("rule"),
                msg=flag.get("message"),
            )
        )
    return "\n".join(lines)


def _candidates_block(candidates: list[dict]) -> str:
    if not candidates:
        return "- (no candidate passed a screen today — return an empty ideas array)"
    lines = []
    for cand in candidates:
        feat = cand.get("features") or {}
        lines.append(
            "- {sym} | {setup} | entry {entry} stop {stop} target {tgt} | R:R {rr} | "
            "stop {atr} ATR | bucket {bucket} | score {score} | {feat}".format(
                sym=cand.get("symbol"),
                setup=cand.get("setup_type"),
                entry=cand.get("entry"),
                stop=cand.get("stop"),
                tgt=cand.get("target"),
                rr=cand.get("rr"),
                atr=cand.get("stop_atr"),
                bucket=cand.get("bucket"),
                score=cand.get("score"),
                feat=", ".join(f"{k}={v}" for k, v in feat.items() if k != "note"),
            )
        )
        if feat.get("note"):
            lines.append("    note: " + str(feat["note"]))
    return "\n".join(lines)


def build_desk_brief(
    *,
    policy_block: str,
    rows: list[dict],
    flags: list[dict],
    candidates: list[dict],
    snapshot: dict | None = None,
    regime: dict | None = None,
    today: str | None = None,
    template: str | None = None,
    setup_block: str = "",
    data_date: str = "",
    stance_block: str = "",
    planner_block: str = "",
) -> dict:
    """Assemble the session brief for the Desk Run (pure: no network, no model)."""
    today = today or date.today().isoformat()
    body = (template or DESK_BRIEF).format(
        today=today,
        policy_block=policy_block or "(no policy stored — defaults apply)",
        stance_block=stance_block or "- (no stance computed)",
        planner_block=planner_block or "- (no pace computed)",
        book_block=_book_block(rows, snapshot),
        flags_block=_flags_block(flags),
        candidates_block=_candidates_block(candidates),
        setup_block=setup_block or "- (no closed trades yet, so no realised setup record)",
        data_date=data_date or "(unknown — say so rather than implying it is current)",
        regime_block="- {label}{vix} — {note}".format(
            label=(regime or {}).get("label", "unknown"),
            vix=" (VIX {})".format(regime.get("vix")) if (regime or {}).get("vix") else "",
            note=(regime or {}).get("note", ""),
        ),
    )
    symbols = [str(c.get("symbol")) for c in candidates if c.get("symbol")]
    symbols += [str(r.get("symbol")) for r in rows if r.get("symbol")]
    seen: set[str] = set()
    ordered = [s for s in symbols if not (s in seen or seen.add(s))]
    held_positions = {str(r["id"]): str(r["symbol"]).strip().upper() for r in rows if r.get("id") and r.get("symbol")}
    return {
        "title": "Desk Run — {}".format(today),
        "objective": (
            "Swing desk: one verdict for every open position, then 0-3 new ideas "
            "from the candidate list only. No trade is a valid result."
        ),
        "kind": "desk",
        "symbols": ordered[:24],
        "held_positions": held_positions,
        "ledger_ids": list(held_positions),
        "strategies": [],
        "context": body,
        "schedule": {"enabled": False, "every_hours": 24},
    }
