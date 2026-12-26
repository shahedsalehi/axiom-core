"""Focused stock/event research: one symbol, one question, one evidence trail.

This is the answer to "why did GOOGL fall today and is it a buy?". The morning brief is market
commentary and the Desk Run is the daily swing deliverable; neither is shaped around a single
user question. This report is: the symbol and the question are the brief, the current quote,
technicals, company news and earnings are pre-fetched, and the model is held to the same
news/backtest/walk-forward/Monte Carlo evidence standard as a Desk Run idea.

It is a session of kind ``stock``, so it appears on the Research page and can publish a
``## TRADE PLAN`` to Plans exactly like the other reports. A daily backtest uses completed bars;
today's live move is the labelled ``partial_bar`` in the technicals snapshot.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any

log = logging.getLogger("axiom.agent.stock")

STOCK_BRIEF = """\
You are the Axiom Research Desk stock analyst. Today is {today}.
The user asked about **{symbol}**: {question}

## What is already fetched (a starting point, not the whole investigation)
{snapshot}

## Data freshness — say this explicitly in the report
Today is {today}. A daily backtest uses **completed** bars through the last close; today's live
quote is the labelled `partial_bar` in the technicals. If the snapshot says `data_through` is
older than the last completed session, say so instead of pretending the levels are fresh. Never
claim a daily backtest includes an unfinished session.

## Policy (the executor's rules — read them, do not restate a different version)
{policy_block}

## Book
{book_block}

{universe_note}

## Research standard — this is an investigation, not a headline scan
Use the full tool set and a large round budget. Batch independent calls into ONE round with the
tool-calls array. Do not stop after one or two calls.
Never output a short progress-update or plan-of-action sentence without attaching tool calls in
the same turn — either emit your tool call(s) now, or write the complete final report.

### 1. News and the catalyst
- `market_news` with the ticker AND the event phrase (e.g. `symbols=["{symbol}"],
  query="Alphabet earnings drop"`), limit 20-30. The pre-fetched list above is a start; call it
  again if the list is thin or the event needs a different phrase.
- `read_article` the 3-5 most relevant items. If the feed returns Google redirects, use
  `web_search` with the headline to find the direct publisher URL, then read it.
- `market_sentiment` for the symbol, and say when n is too small to use.
- Name the actual catalyst and the number that broke the stock. If you cannot source it, say
  "not established" — do not infer a cause from the price move alone.

### 2. Tape and event
- `technicals_snapshot` (today's partial bar is included when the market is open).
- `live_quotes` for the symbol and its sector/benchmark (e.g. XLK, SPY) to separate an
  idiosyncratic move from a market move.
- `earnings_calendar` when the move is post-earnings or earnings are inside the horizon.
- `company_facts` for revenue/earnings as filed (SEC EDGAR for US names) and
  `insider_transactions` when the catalyst is fundamental; label the filing dates.
  For a reported currency figure, name the ticker and metric, give the exact period end,
  and cite the accession from that fact. Use the form `TICKER revenue for PERIOD-END was
  USD AMOUNT (accession ACCESSION)` with the period end formatted as YYYY-MM-DD.
- `event_study` for the current gap vs historical analogs: report n, the forward 1/3/5/10-day
  median and win rate, and the Wilson interval. A small sample is evidence, not a forecast.

### 3. Validation
- `strategy_catalog` once, then `strategy_params` for the setup you pick.
- `backtest`, `parameter_sweep`, `walk_forward`, `strategy_significance`, `hmm_regimes` and
  `monte_carlo` for the setup you are actually testing. Report Sharpe, max drawdown, win rate,
  average return, the out-of-sample result and the regime breakdown.
- If the thesis is macro-driven, `get_economy_state` + `fork_and_run_scenario` /
  `compare_scenarios` and label the output as model data.
- If the symbol is held, `correlation` against the book and the bucket headroom; if it is a new
  idea, the policy's bucket and risk rules still apply.

### 4. Evidence trail (MANDATORY)
Before the trade plan, write exactly one block:

**Evidence Trail for {symbol}:**
- News sources: the articles you read, with source names and URLs
- Catalyst: what the company actually reported/announced, with the numbers
- Sentiment: score (label) and n, or "no score returned"
- Technicals: close, ATR, support/resistance, the scorecard values you observed
- Today vs completed: the partial-bar move and the `data_through` date of the backtest
- Backtest: strategy, period, Sharpe, max drawdown, win rate, average return
- Walk-forward: out-of-sample Sharpe and whether the edge persisted
- Monte Carlo: the tail/percentile result you observed
- Regimes: bull / bear / high-vol behaviour
- Event study: n, forward median/win rate, Wilson interval, or "no analog sample"
- Book fit: correlation, bucket headroom, policy result
- Confidence: HIGH / MED / LOW from the convergence of the evidence

## Your job — answer the question, then give a plan
1. **Answer directly.** Why did it move? Is it a good swing buy *now*? State the entry trigger
   and the invalidation, or say "no trade" and why. Do not bury the verdict.
2. **Distinguish observed from simulated.** Every price/volume/news number is observed; economy
   model output is simulated and must be labelled.
3. **Trade plan — 0 or 1 idea.** A holding period of 3-30 trading days, not a day trade. Stocks,
   ETFs, inverse ETFs and single-leg long calls/puts only; no short selling, no spreads, no
   selling premium. Every idea needs entry, stop, at least one target, a horizon, a setup_type
   and an invalidation rule. **Size nothing** — the OMS sizes from the risk budget and will
   refuse an unsafe idea. If the evidence does not clear the bar, return an empty ideas array
   and say why in prose. "No trade" is a correct answer.
4. **Sources.** List the URLs you actually read.

## Output format (MANDATORY)
Write the report as markdown, then END with EXACTLY:

## TRADE PLAN
```json
{{"ideas": [
  {{"symbol": "{symbol}", "instrument": "stock", "side": "long", "action": "open",
    "bucket": "satellite", "setup_type": "post_earnings_reclaim",
    "entry": 0.0, "stop": 0.0, "targets": [{{"price": 0.0, "fraction": 1.0}}],
    "horizon_days": 15, "invalidation": "daily close below the stop",
    "conviction": "medium", "thesis": "two sentences citing the evidence you read"}}
]}}
```

The JSON must be valid (no trailing commas). ONLY numbers you observed, never invent.
"""


def _json_block(value: Any, limit: int = 6000) -> str:
    try:
        text = json.dumps(value, indent=2, default=str)
    except Exception:  # noqa: BLE001
        text = str(value)
    return text[:limit] + ("…[truncated]" if len(text) > limit else "")


def _news_block(items: list[dict], limit: int = 15) -> str:
    lines = []
    for item in (items or [])[:limit]:
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        source = str(item.get("source") or item.get("provider") or "").strip()
        when = str(item.get("date") or "").strip()
        summary = str(item.get("summary") or "").strip()
        link = str(item.get("link") or "").strip()
        lines.append(
            "- {src}{when}: **{title}**{summary}{link}".format(
                src=f"[{source}] " if source else "",
                when=f" ({when})" if when else "",
                title=title,
                summary=f" — {summary[:500]}" if summary else "",
                link=f" {link}" if link else "",
            )
        )
    return "\n".join(lines) or "(no headlines returned — say so and use web_search)"


def _book_block(symbol: str, held: dict | None) -> str:
    if not held:
        return f"No open position in {symbol}. This is a new-idea question; the policy's bucket and risk rules still apply."
    return _json_block(
        {
            "ledger_id": held.get("id"),
            "symbol": held.get("symbol"),
            "qty": held.get("qty"),
            "avg_entry": held.get("avg_entry"),
            "stop_plan": held.get("stop_plan"),
            "target_plan": held.get("target_plan"),
            "bucket": held.get("bucket"),
            "account_mode": held.get("account_mode"),
        }
    )


def build_stock_brief(symbol: str, question: str = "", *, owner: str = "", mode: str = "paper") -> dict:
    """Fetch the current context and build the `kind="stock"` brief. Never raises for one feed."""
    sym = str(symbol or "").strip().upper()
    q = str(question or "").strip() or f"Why did {sym} move, and is it a good swing trade now?"
    today = date.today().isoformat()

    quote: dict = {}
    try:
        from ..data.fetcher import get_quotes

        quote = (get_quotes([sym]) or [{}])[0]
    except Exception as exc:  # noqa: BLE001
        quote = {"error": f"{type(exc).__name__}: {exc}"}

    technicals: dict = {}
    try:
        from .tools.technicals import technicals_snapshot

        technicals = technicals_snapshot(sym, refresh=True, live=True)
    except Exception as exc:  # noqa: BLE001
        technicals = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    news: list[dict] = []
    try:
        from .news import fetch_news

        news = fetch_news(symbols=[sym], query=q, limit=20, days=7)
    except Exception as exc:  # noqa: BLE001
        log.warning("stock brief news failed for %s: %s", sym, exc)

    earnings: dict = {}
    try:
        from .tools.research import t_earnings_calendar

        earnings = t_earnings_calendar({"symbols": [sym], "days": 8})
    except Exception as exc:  # noqa: BLE001
        earnings = {"error": f"{type(exc).__name__}: {exc}"}

    policy: dict = {}
    try:
        from ..portfolio.policy import describe as describe_policy
        from ..portfolio.policy import load as load_policy

        policy = load_policy(owner)
        policy_block = describe_policy(policy)
    except Exception:  # noqa: BLE001
        policy_block = "(policy unavailable — read it before proposing a trade)"

    held = None
    try:
        from ..portfolio.ledger import ledger_store

        held = next(
            (
                row
                for row in ledger_store().list(status="open", owner=owner or None, limit=1000)
                if str(row.get("symbol") or "").upper() == sym
                and str(row.get("account_mode") or "paper") == str(mode or "paper")
            ),
            None,
        )
    except Exception:  # noqa: BLE001
        held = None

    universe_note = ""
    try:
        from ..swing_universe import symbols as swing_symbols

        if sym not in {s.upper() for s in swing_symbols()}:
            universe_note = (
                f"**Universe note:** {sym} is outside the swing screening universe. The research is "
                "valid, but the funnel would not surface it as a new candidate; the OMS policy gate "
                "still decides whether an order is allowed."
            )
    except Exception:  # noqa: BLE001
        pass

    data_date = ""
    completed_through = ""
    try:
        data_date = str(technicals.get("last_bar") or "")
        completed_through = str(technicals.get("completed_through") or data_date)
    except Exception:  # noqa: BLE001
        data_date = ""

    snapshot = "\n\n".join(
        [
            "### Quote\n" + _json_block(quote, 3000),
            "### Technicals (today's partial bar is labelled)\n" + _json_block(technicals, 12000),
            "### Company news (summaries; read the most relevant 3-5)\n" + _news_block(news),
            "### Earnings\n" + _json_block(earnings, 2500),
            "### Data date\n"
            f"Technicals last bar: {data_date or 'unknown'}; completed bars through: "
            f"{completed_through or 'unknown'}",
        ]
    )

    context = STOCK_BRIEF.format(
        today=today,
        symbol=sym,
        question=q,
        snapshot=snapshot,
        policy_block=policy_block,
        book_block=(
            _book_block(sym, held)
            if held
            else "No open position is held for this symbol. Focus on the research verdict and only "
            "reference policy/bucket rules if proposing a trade idea."
        ),
        universe_note=universe_note,
    )

    return {
        "title": f"Stock Research — {sym} — {today}",
        "objective": q,
        "kind": "stock",
        "symbols": [sym],
        "strategies": ["sma_cross", "rsi", "macd"],
        "candidate_symbols": [sym],
        "ledger_ids": [str(held["id"])] if held and held.get("id") else [],
        "owner_user": owner,
        "mode": str(mode or "paper"),
        "context": context,
    }
