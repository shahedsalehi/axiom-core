"""Morning brief support (features #42/#43).

market_context() pulls a compact pre-open snapshot — indices, VIX, sector
ETFs, and a few of the most-moved names from the cached universe — that gets
injected into the morning research session so the model starts with real
"what happened / what's coming" context instead of a blank slate.

The brief template asks the model to finish its report with a structured
## TRADE PLAN block (JSON) so the UI can render actionable cards (#43). The
runner extracts that block and stores it on the session.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime
from typing import Any

from ..data import http_client

from ..data.fetcher import get_quotes
from .news import fetch_news, market_sentiment

try:
    from ..data.fred import macro_snapshot  # type: ignore
except ImportError:  # pragma: no cover
    macro_snapshot = None  # type: ignore

try:
    from ..data.sentiment_gauge import fear_greed  # type: ignore
except ImportError:  # pragma: no cover
    fear_greed = None  # type: ignore

log = logging.getLogger("axiom.agent.morning")

INDICES = ["^GSPC", "^IXIC", "^DJI", "^VIX", "^RUT"]
SECTOR_ETFS = {
    "XLK": "Tech", "XLF": "Financials", "XLE": "Energy", "XLV": "Health",
    "XLI": "Industrials", "XLY": "Cons Disc", "XLP": "Cons Staples",
    "XLB": "Materials", "XLU": "Utilities", "XLRE": "Real Estate",
    "XLC": "Comm",
}
BONDS = ["TLT", "IEF", "SHY"]
COMMODITIES = ["GLD", "SLV", "USO"]


# --- bounded + self-caching wrapper (stale-while-revalidate) ---------------
# A fresh build runs in a daemon thread with a hard time budget; if it exceeds
# the budget or raises, callers get the last good snapshot instead of hanging.
# The market page polls this endpoint every 60s, so it must always return fast.
_CTX_BUILD_TIMEOUT = 20.0
_CTX_LOCK = threading.Lock()   # guards _LAST_GOOD
_BUILD_LOCK = threading.Lock()  # single-flight: at most one build in flight
_LAST_GOOD: dict[str, Any] | None = None
_LAST_GOOD_TS: float = 0.0


def market_context(universe: list[str] | None = None) -> dict[str, Any]:
    """Compact pre-open market snapshot for the morning brief.

    Bounded + self-caching: never hangs. A fresh build has a hard
    ``_CTX_BUILD_TIMEOUT`` budget; on timeout/failure we serve the last good
    snapshot (flagged ``stale``) or a shaped empty one so the UI can render.
    """
    global _LAST_GOOD, _LAST_GOOD_TS
    fresh = _try_build(universe)
    if fresh is not None:
        with _CTX_LOCK:
            _LAST_GOOD = fresh
            _LAST_GOOD_TS = time.time()
        return fresh
    with _CTX_LOCK:
        cached = _LAST_GOOD
        age = (time.time() - _LAST_GOOD_TS) if _LAST_GOOD_TS else 0.0
    if cached is not None:
        log.warning(
            "market_context serving last-good snapshot (~%.0fs old)", age
        )
        out = dict(cached)
        out["stale"] = True
        return out
    return _degraded_context(
        reason="market data build timed out or failed and no cached snapshot exists"
    )


def _try_build(universe: list[str] | None) -> dict[str, Any] | None:
    """Run one fresh build under a hard time budget (single-flight).

    Returns the built snapshot, or ``None`` when a build is already in flight,
    the budget was exceeded, or the build raised. The lock is released by the
    worker itself so a hung build blocks new builds (not the endpoint) until it
    dies — at most one stuck thread can ever exist.
    """
    if not _BUILD_LOCK.acquire(blocking=False):
        return None

    result: dict[str, Any] = {}

    def worker() -> None:
        try:
            try:
                result["ctx"] = _build_market_context(universe)
            except Exception as exc:  # noqa: BLE001
                log.warning("market_context build failed: %s", exc)
        finally:
            _BUILD_LOCK.release()

    t = threading.Thread(target=worker, daemon=True, name="market-ctx-build")
    t.start()
    t.join(_CTX_BUILD_TIMEOUT)
    if not t.is_alive():
        return result.get("ctx")  # None when the build raised
    log.warning(
        "market_context build exceeded %.0fs budget; serving cached snapshot",
        _CTX_BUILD_TIMEOUT,
    )
    return None


def _degraded_context(reason: str = "") -> dict[str, Any]:
    """Empty-but-shaped snapshot so the UI can render and keep retrying."""
    return {
        "date": date.today().isoformat(),
        "as_of": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "indices": [],
        "sectors": [],
        "bonds": [],
        "commodities": [],
        "top_movers": [],
        "econ_calendar": ECON_CALENDAR,
        "news": [],
        "sentiment": {"score": None},
        "macro": {"error": reason or "unavailable"},
        "fear_greed": {"error": reason or "unavailable"},
        "error": reason or "market data unavailable",
    }


# Per-section time budgets (seconds) for the parallel build below. The whole
# build is additionally bounded by _CTX_BUILD_TIMEOUT in market_context();
# these keep one slow section from eating the budget meant for the others.
_SECTION_BUDGETS = {
    "quotes": 16.0,
    "news": 12.0,
    "sentiment": 12.0,
    "macro": 15.0,
    "fear_greed": 10.0,
}


def _build_market_context(universe: list[str] | None = None) -> dict[str, Any]:
    """Compact pre-open market snapshot for the morning brief.

    All sections run in parallel with per-section time budgets so a slow
    upstream (FRED / CNN / yfinance) degrades only its own section instead of
    hanging the whole build. A section that misses its budget is reported as
    ``{"error": "timed out ..."}``; everything else still returns real data.
    """
    universe = universe or []
    movers = [s for s in universe if s not in INDICES and s not in SECTOR_ETFS and s not in BONDS and s not in COMMODITIES][:20]
    # Dedupe: a symbol may appear in the cached universe (movers) AND in
    # BONDS/COMMODITIES (e.g. GLD). Duplicate quotes would crash the page's
    # keyed #each (duplicate key). Preserve order, keep first occurrence.
    seen: set[str] = set()
    _syms = list(INDICES) + list(SECTOR_ETFS) + BONDS + COMMODITIES + movers
    syms = [s for s in _syms if not (s in seen or seen.add(s))]

    deadline = time.monotonic() + 18.0
    results: dict[str, Any] = {}
    section_errors: dict[str, str] = {}
    threads: list[tuple[str, threading.Thread]] = []

    def _job(name: str, fn) -> None:
        try:
            results[name] = fn()
        except Exception as exc:  # noqa: BLE001
            section_errors[name] = str(exc)

    def _spawn(name: str, fn) -> None:
        th = threading.Thread(target=_job, args=(name, fn), daemon=True, name=f"mkt-{name}")
        th.start()
        threads.append((name, th))

    _spawn("quotes", lambda: get_quotes(syms))
    _spawn("news", lambda: fetch_news("stock market", 10))
    _spawn("sentiment", lambda: market_sentiment(INDICES + list(SECTOR_ETFS)))
    if macro_snapshot is not None:
        _spawn("macro", macro_snapshot)
    else:
        section_errors["macro"] = "macro_snapshot unavailable"
    if fear_greed is not None:
        _spawn("fear_greed", fear_greed)
    else:
        section_errors["fear_greed"] = "fear_greed unavailable"

    # Join in priority order; a section still running past its budget (or the
    # shared deadline) is reported as timed out and its thread is abandoned
    # (daemon — it dies on its own when the upstream call finally gives up).
    for name, th in threads:
        wait = min(_SECTION_BUDGETS.get(name, 10.0), max(0.25, deadline - time.monotonic()))
        th.join(wait)
        if th.is_alive():
            section_errors.setdefault(name, f"timed out after {wait:.0f}s")

    quotes = results.get("quotes") or []
    if "quotes" in section_errors:
        log.warning("market_context quotes failed: %s", section_errors["quotes"])

    # weekly (5 trading day) change for cached symbols, so weekly briefs get
    # real weekly numbers instead of just today's change
    weekly: dict[str, float | None] = {}
    try:
        from ..data.local_cache import LocalCache

        _cache = LocalCache()
        for sym in set(syms) & set(_cache.cached_symbols()):
            df = _cache.load(sym)
            if df is not None and len(df) >= 6:
                weekly[sym] = float(df["Close"].iloc[-1] / df["Close"].iloc[-6] - 1.0)
    except Exception:  # noqa: BLE001
        pass

    rows = []
    for q in quotes:
        sym = q.get("symbol", "")
        label = SECTOR_ETFS.get(sym) or sym
        rows.append(
            {
                "symbol": sym,
                "label": label,
                "price": q.get("price"),
                "change_pct": q.get("change_pct"),
                "change": q.get("change"),
                "change_5d": weekly.get(sym),
            }
        )
    idx = [r for r in rows if r["symbol"] in INDICES]
    sectors = [r for r in rows if r["symbol"] in SECTOR_ETFS]
    bonds = [r for r in rows if r["symbol"] in BONDS]
    commodities = [r for r in rows if r["symbol"] in COMMODITIES]
    stock_movers = sorted(
        (r for r in rows if r["symbol"] in set(movers)),
        key=lambda r: abs(r["change_pct"] or 0),
        reverse=True,
    )[:10]

    # Additive macro + sentiment gauges (W6-C) — never break the snapshot
    news = results.get("news") or []
    sentiment = results.get("sentiment") or {"score": None}
    macro = results.get("macro", {"error": section_errors.get("macro", "unavailable")})
    fg = results.get("fear_greed", {"error": section_errors.get("fear_greed", "unavailable")})

    return {
        "date": date.today().isoformat(),
        "as_of": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "indices": idx,
        "sectors": sectors,
        "bonds": bonds,
        "commodities": commodities,
        "top_movers": stock_movers,
        "econ_calendar": ECON_CALENDAR,
        "news": news,
        "sentiment": sentiment,
        "macro": macro,
        "fear_greed": fg,
        "economy_model": _economy_model_block(),
    }


def _economy_model_block() -> dict[str, Any]:
    """The economic simulator's contribution to the morning snapshot.

    Deliberately bounded and fail-soft, like every other optional block here:

    * **No network.** The simulator reads its cached calibration, so this costs
      milliseconds. An uncached FRED fetch takes 75 seconds and would blow the
      ``_CTX_BUILD_TIMEOUT`` budget for the *whole* snapshot — the user's morning brief
      would then be served stale because of an optional extra section.
    * **No model call.** The markdown is deterministic prose from the anomaly detector, so
      it cannot fail on a missing API key or a provider outage.
    * **Labelled as model output.** Everything here is simulated and the markdown says so
      in its own heading, so the narrator cannot present it as released data.

    Returns ``{}`` on any failure: an absent economy section is a far better outcome than
    a broken morning brief.
    """
    try:
        from ..econ.brief import macro_block
        from ..econ.calibrate import calibrate_cached
        from ..econ.orchestrator import initial_state, to_snapshot

        bloc, market, prov, source = calibrate_cached(allow_network=False)
        snap = to_snapshot(
            initial_state(
                sim_date=date.today(),
                bloc_anchors=bloc,
                market_anchors=market,
                provenance=prov,
            )
        )
        return {
            "regime": snap.current_regime,
            "regime_confidence": round(float(snap.regime_confidence), 4),
            "regime_probabilities": dict(snap.regime_probabilities),
            "calibration_source": source,
            "calibrated": bool(prov.calibrated),
            "epistemic": "simulated",
            # Via the shared builder so the morning brief, the weekly brief, the debate and
            # the research loop all inject byte-identical text. It is cached per day, so
            # this costs nothing after the first caller.
            "markdown": macro_block() or "(economy model unavailable)",
        }
    except Exception as exc:  # noqa: BLE001 - an extra section must never break the brief
        log.warning("economy model block unavailable: %s", exc)
        return {}


# Weekly economic calendar (approx; moves weekly). Live sources need a paid feed.
ECON_CALENDAR = [
    {"day": "Mon", "item": "New home sales"},
    {"day": "Tue", "item": "Consumer confidence, JOLTS job openings"},
    {"day": "Wed", "item": "FOMC decision (meeting weeks), EIA crude"},
    {"day": "Thu", "item": "Initial jobless claims, GDP (quarterly)"},
    {"day": "Fri", "item": "Non-farm payrolls / unemployment (1st Friday), U. Michigan sentiment"},
]


def market_news(query: str = "stock market", limit: int = 12) -> list[dict]:
    """Fetch recent market headlines via Google News RSS (free, no paywall).

    Returns [{source, title, date, link}] so briefs get a qualitative
    narrative layer alongside the quantitative snapshot. Sources include
    Reuters, Bloomberg, WSJ, CNBC, NYT, etc. depending on what Google News
    surfaces for the query.
    """
    url = "https://news.google.com/rss/search"
    params = {"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"}
    try:
        resp = http_client.get(url, params=params, timeout=15)
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        log.warning("market_news fetch failed: %s", exc)
        return []
    try:
        root = ET.fromstring(resp.text)
    except Exception as exc:  # noqa: BLE001
        log.warning("market_news parse failed: %s", exc)
        return []
    out = []
    for item in root.iter("item"):
        if len(out) >= limit:
            break
        title = ""
        source = ""
        pub = ""
        link = ""
        for child in item:
            if child.tag == "title":
                title = (child.text or "").strip()
            elif child.tag == "source":
                source = (child.text or "").strip()
            elif child.tag == "pubDate":
                pub = (child.text or "").strip()
            elif child.tag == "link":
                link = (child.text or "").strip()
        if title:
            out.append({"source": source, "title": title, "date": pub, "link": link})
    return out



EDITORIAL_SYSTEM_PROMPT = """You prepare market research for editorial review.
Explain what has been observed, what remains uncertain, and which evidence would resolve it.
Treat the supplied market snapshot as leads. Use the research tools to verify each material
figure you retain. Match its symbol, metric, units and time, and cite the source. Leave out
figures whose source or timing you cannot establish. Label scenario and backtest output as
simulated, and keep it separate from market observations.
Opening snapshot figures are leads. If you quote an exact index level, request `live_quotes`
for the index itself, such as `^IXIC`, and cite `^IXIC quote 12345.67 points (yfinance
retrieved YYYY-MM-DDTHH:MM:SSZ)` on one line using the actual returned value and retrieval
time. Use points for caret-prefixed indices and the tool's currency for equities and
ETFs. Place the prior close and percentage change on a separate line if material. A
retrieval timestamp records when Axiom received the provider quote. It does not establish
the exchange observation time or official session close.
Use the returned figures at their reported precision. Keep each experiment's ticker,
strategy and date range together. Include a simulation only if it changes the reader's
interpretation of a lead. Cite dated earnings calendars as estimates unless confirmed by
the company, and keep the source list separate from claims in the body.
For a date returned by `earnings_calendar`, write `TICKER earnings estimate for YYYY-MM-DD
(yfinance as of YYYY-MM-DD)` on one line using the event date and lookup date. If the
calendar is unavailable or shows no date, leave the date out.
When citing `parameter_sweep`, put TICKER/strategy and the setting on the same line as
the result, for example `Sharpe 0.42 at fast=50`. For `strategy_significance`, quote the
tested grid as `TICKER/strategy, period ∈ {7, 14, 21}, n_trials=3` only if the result
reports those settings. Distinguish raw significance from the multiple-testing correction.
Write a compact Markdown brief with observations, conditional scenarios, open questions and
sources. Use conditional observations that apply to readers generally. Omit order tickets,
share quantities, portfolio allocations, broker details and structured trade plans."""

EDITORIAL_MORNING_REFERENCE_HEADING = "## Approved morning scenarios for review"
EDITORIAL_MORNING_REFERENCE_LIMIT = 4500

EDITORIAL_TOOLS = frozenset({
    "available_symbols", "live_quotes", "technicals_snapshot", "market_news", "web_search",
    "read_article", "market_sentiment", "search_news_archive", "earnings_calendar", "company_facts",
    "insider_transactions", "get_economy_state", "trace_shock_transmission", "hmm_regimes",
    "correlation", "backtest", "walk_forward", "strategy_compare", "strategy_catalog",
    "strategy_params", "strategy_significance", "parameter_sweep", "monte_carlo",
})

MORNING_BRIEF = """\
You are preparing the user's pre-market briefing. Today's date is {today}.

## Market snapshot (live quotes)
{snapshot}

## Economic simulator state (MODEL OUTPUT, not observed data)
{economy_block}

The block above is Axiom's macro-micro simulator, not released data. It is available to
interrogate directly with five tools: `get_economy_state`, `fork_and_run_scenario`,
`trace_shock_transmission`, `stress_test_portfolio` and `compare_scenarios`. If the
regime or a flagged finding is material to a trade idea, run a scenario rather than
asserting the implication from the headline numbers — and say the numbers are simulated.

## Efficiency — read this first (you have limited tool rounds)
- Run `technicals_snapshot` on each candidate before you write the idea; it returns the regime, 40 indicators with percentiles, and ATR-based levels in one call.
- The snapshot already contains ~10 live `news` headlines with summaries — REUSE them. Do NOT call `market_news` more than 3 times total. Only use targeted `market_news` + `read_article` for your final 1-3 ticker ideas.
- Batch independent calls in ONE round: `{{"tool_calls": [{{"name":"backtest",...}}, {{"name":"market_sentiment",...}}]}}` — this fits more experiments in your budget.
- Run `strategy_compare` or `market_screen` EARLY to find the 1-2 strongest symbols, then deep-dive with backtests. Do NOT spend 8 rounds on overlapping queries like "Fed FOMC Iran gold..." — each wastes a round that should be a backtest.

## Your job
1. Recap what the market did (indices, sectors, bonds, commodities, movers).
2. Identify what is likely in play TODAY: sector rotation, risk-on/off,
   volatility regime (VIX), divergences between indices/sectors.
3. Propose 1-3 concrete, actionable trade ideas (stocks, ETFs, calls, puts)
   that fit the setup — each with entry, stop, target, approximate size, and
   the reasoning. Prefer ideas you can actually verify with the tools:
   run backtests / option price checks / IV analytics where useful.
4. Use the research tools to validate at least one idea (backtest, sweep,
   option_analytics/option_price, etc.) before recommending it.

## Discipline (read before proposing ANY idea)

**Start with the tape.** Call `technicals_snapshot` for each candidate before you write the
idea. Quote its regime (trending / ranging / transition), ADX, ATR (% of price) and the
20-day support/resistance in the idea. An oscillator reading means something different in a
trend than in a range -- say which one you are in.

**Prices are prices.** Entry, stop and target are absolute levels in the quote currency
(189.50), never percentages or ranges. A stop inside one ATR is noise; if the setup needs
one, either widen it and size down, or skip the idea.

**Size against the book when one is shown.** The snapshot may include a `## Book` section. If it does, state the NAV you are using and the percent at risk, and say add / trim / leave for a position that already exists. If it does not, write for a generic reader -- never assume a position.

**Sentiment is an input, not a forecast.** When you use news/sentiment:
- a 70/30 bullish split is moderately bullish; 90/10 or more may be over-extension and a
  contrarian warning; 50/50 is uncertainty. Read ratios against the sample size.
- a divergence between news framing and retail tone is itself the signal -- name it.
- a headline is an event; a post is an opinion. Weight them differently.
- past sentiment is not predictive. Never turn a sentiment score into a price target.

**Conflict is not a decision.** If the evidence is genuinely balanced, say what would
resolve it (a level, a print, a date) instead of defaulting to Hold. Commit to the stronger
case, sized by how decisively it wins.

**Gaps stay gaps.** If a source is missing, stale, or withheld for the date you are
analysing, write that plainly. Never fill a gap with a plausible number.

## Trade Idea Requirements (MANDATORY — every idea must include both)

### (A) News/Sentiment Scan
For each proposed trade idea, you MUST:
- Run `web_search` for the ticker/sector to find recent catalysts.
- Run `read_article` on at least 1 high-signal source to ground your thesis in full text.
- Run `market_sentiment` for the ticker to get quantitative sentiment scores.
- Summarize: headline catalyst, sentiment direction, confidence level.

### (B) Mathematical Validation
For each proposed trade idea, you MUST:
- Run a `backtest` of the proposed strategy on the ticker.
- Run a `parameter_sweep` to check robustness across parameter ranges.
- Run a `walk_forward` analysis to verify out-of-sample performance.
- Run `strategy_significance` to test whether the edge is statistically real
  (Sharpe t-stat, bootstrap CI, deflated Sharpe).
- Run `hmm_regimes` to check performance across market regimes (bull/bear/high-vol).
- Report: win rate, avg return, max drawdown, Sharpe, and regime breakdown.

### (C) Evidence Trail
For each trade idea, include this block BEFORE the JSON trade plan:
```
**Evidence Trail for [TICKER]:**
- News sources: [URLs or source names]
- Sentiment: {{score}} ({{label}}) from {{provider}}
- Backtest: {{strategy}} over {{period}}, Sharpe={{sharpe}}, maxDD={{dd}}
- Walk-forward: out-of-sample Sharpe={{owf_sharpe}}
- Regimes: {{bull_perf}}% bull, {{bear_perf}}% bear
- Confidence: HIGH/MED/LOW (based on convergence of evidence)
```

## Output format (MANDATORY)
Write the full briefing as markdown, then END the report with EXACTLY:

## TRADE PLAN
```json
{{
  "ideas": [
    {{
      "symbol": "SPY",
      "instrument": "stock | etf | call | put",
      "side": "long | short",
      "entry": 500.0,
      "stop": 490.0,
      "target": 520.0,
      "size": "100 shares or 1 contract",
      "risk_pct": 1.0,
      "expiry": "2026-08-21 or null",
      "strike": 0.0,
      "rationale": "one-two sentences",
      "confidence": "high|medium|low"
    }}
  ]
}}
```

The JSON must be valid (no trailing commas). If you have fewer ideas, return
an empty ideas array. ONLY numbers you observed, never invent.
Every trade idea without a complete evidence trail is REJECTED.
"""

EVENING_BRIEF = """\
You are the end-of-day market analyst writing the EVENING BRIEF ("The Closing Tape"). Today is {today}.

## Session close snapshot (live quotes)
{snapshot}

## Economic simulator state (MODEL OUTPUT, not observed data)
{economy_block}

Produce a concise, institutional-grade market-close brief in Markdown covering:
1. **Session Tape & Macro Close**: Index closes (SPY/QQQ/IWM/DIA), VIX, yields, oil, gold, USD/CAD, and breadth/internals.
2. **11-Sector Performance & Rotation**: Leaders vs laggards and why capital rotated today.
3. **Key Movers & After-Hours Catalysts**: Top 3–5 single-stock winners/losers with verified catalyst summaries (call `market_news` + `read_article` before quoting a story) and any after-hours earnings reactions.
4. **Macro Regime & Rates Check**: Note any economic simulator anomalies or cross-asset divergences.
5. **Tomorrow's Watchlist & Setups**: Up to 3 high-conviction watchlist setups for tomorrow's session, each backed by `technicals_snapshot`, `backtest`, and `walk_forward` with an explicit `**Evidence Trail for TICKER:**` block.

## TRADE PLAN
```json
{{
  "ideas": [
    {{
      "symbol": "SPY",
      "instrument": "stock | etf | call | put",
      "side": "long",
      "entry": 500.0,
      "stop": 490.0,
      "target": 520.0,
      "horizon_days": 10,
      "rationale": "one-two sentences",
      "confidence": "high|medium|low"
    }}
  ]
}}
```

The JSON must be valid (no trailing commas). If no setup clears R:R >= 2.0 with evidence, return an empty ideas array. ONLY numbers you observed, never invent.
"""

WEEKLY_BRIEF = """\
You are the weekly research analyst. Today is {today}.

## Market snapshot (live quotes)
{snapshot}

## Economic simulator state (MODEL OUTPUT, not observed data)
{economy_block}

The block above is Axiom's macro-micro simulator, not released data. Over a weekly
horizon its most useful contribution is the regime classification and the credit and
curve signals: use `fork_and_run_scenario` to test a macro thesis against the week's
positioning, and `compare_scenarios` to weigh two competing paths. Cite every figure
from it as model output.

## Efficiency — read this first (you have limited tool rounds)
- The snapshot already contains ~10 live `news` headlines with summaries — REUSE them. Do NOT call `market_news` more than 3 times total; the snapshot's news is your first source. Only use targeted `market_news` + `read_article` for your final 1-3 ticker ideas.
- Batch independent calls in ONE round: `{{"tool_calls": [{{"name":"backtest",...}}, {{"name":"parameter_sweep",...}}, {{"name":"market_sentiment",...}}]}}` — this fits more math validation in your budget.
- Run `strategy_compare` EARLY (e.g. 2023-01-01→today across your universe) to find the leader — e.g. `BTC-USD ema_cross Sharpe 0.697` — then deep-dive with backtest + parameter_sweep + walk_forward for your top 1-2 candidates BEFORE you spend rounds on news. An idea without a backtest is not tradable.

## Your job
1. Summarize the PREVIOUS WEEK: use each symbol's `change_5d` field
   (5-trading-day change) for the weekly move, NOT `change_pct` (which is
   today's daily change). Report indices, sectors, bonds, commodities,
   movers; what led and what lagged.
2. Qualitative layer: use the `news` already in the snapshot first. Only call `market_news`
   for more if needed, and **read_article on the important stories** — CPI, Fed,
   macro, big earnings — so you cite the ACTUAL article content, not the
   headline). Never guess a number or quote; if you can't read the source,
   say so.
3. Outlook for the COMING week: regime, key levels, divergences,
   risks (volatility, calendar).
4. Propose 1-3 concrete trade ideas for the week (stocks, ETFs, calls,
   puts). Verify at least one with the research tools (backtest,
   option_analytics/option_price, IV). Each idea: entry, stop, target,
   size, expected return, reasoning.

## Trade Idea Requirements (MANDATORY — every idea must include both)

### (A) News/Sentiment Scan
For each proposed trade idea, you MUST:
- Run `web_search` for the ticker/sector to find recent catalysts.
- Run `read_article` on at least 1 high-signal source to ground your thesis in full text.
- Run `market_sentiment` for the ticker to get quantitative sentiment scores.
- Summarize: headline catalyst, sentiment direction, confidence level.

### (B) Mathematical Validation
For each proposed trade idea, you MUST:
- Run a `backtest` of the proposed strategy on the ticker.
- Run a `parameter_sweep` to check robustness across parameter ranges.
- Run a `walk_forward` analysis to verify out-of-sample performance.
- Run `strategy_significance` to test whether the edge is statistically real
  (Sharpe t-stat, bootstrap CI, deflated Sharpe).
- Run `hmm_regimes` to check performance across market regimes (bull/bear/high-vol).
- Report: win rate, avg return, max drawdown, Sharpe, and regime breakdown.

### (C) Evidence Trail
For each trade idea, include this block BEFORE the JSON trade plan:
```
**Evidence Trail for [TICKER]:**
- News sources: [URLs or source names]
- Sentiment: {{score}} ({{label}}) from {{provider}}
- Backtest: {{strategy}} over {{period}}, Sharpe={{sharpe}}, maxDD={{dd}}
- Walk-forward: out-of-sample Sharpe={{owf_sharpe}}
- Regimes: {{bull_perf}}% bull, {{bear_perf}}% bear
- Confidence: HIGH/MED/LOW (based on convergence of evidence)
```

## Output format (MANDATORY)
Write the full report in markdown, then END with EXACTLY:

## TRADE PLAN
```json
{{"ideas": [{{"symbol": "GLD", "instrument": "etf", "side": "long",
"entry": 0, "stop": 0, "target": 0, "size": "", "risk_pct": 1.0,
"expiry": null, "strike": 0, "rationale": "", "confidence": "medium"}}]}}
```

The JSON must be valid (no trailing commas). If you have fewer ideas, return
an empty ideas array. ONLY numbers you observed, never invent.
Every trade idea without a complete evidence trail is REJECTED.
"""


CRYPTO_BRIEF = """\
You are the desk's crypto analyst. Today is {today}.

## Objective
Research the current state of the TOP-20 cryptocurrencies (extend to TOP-50
only when the brief explicitly asks): market structure (BTC/ETH leadership,
dominance shift, breadth), per-coin trend/validation for candidates,
funding/risk notes where sources allow, then 0-3 trade ideas as spot-style
tickets (symbol, side long/short, entry zone, stop, target, horizon,
confidence, rationale).

## Universe (ranked, Yahoo symbols)
{symbols}

## Crypto market snapshot (live)
{snapshot}

## Efficiency — read this first (you have limited tool rounds)
- The snapshot above already contains the live crypto market summary (breadth,
  BTC/ETH 24h moves, top movers) — REUSE it. Batch independent calls in ONE
  round: `{{"tool_calls": [{{"name":"backtest",...}}, {{"name":"market_sentiment",...}}]}}`
  — this fits more experiments in your budget.
- Run `strategy_compare` or `market_screen` EARLY on your candidate symbols to
  find the 1-2 strongest setups, then deep-dive with backtests. Do NOT spend
  rounds on overlapping news queries like "bitcoin ethereum crypto..." — each
  wasted round is a validation you skipped.

## Your job
1. Recap crypto market structure: BTC/ETH leadership and dominance shift,
   breadth (advancers vs decliners), majors-vs-alts divergence, and what the
   volume share says about where risk is concentrated.
2. For each candidate coin: trend state (from cached daily bars via backtests),
   key levels, and funding/risk notes where sources allow.
3. Propose 0-3 concrete spot-style trade ideas: symbol, side long/short,
   entry zone, stop, target, horizon, confidence, rationale. An EMPTY idea list
   is acceptable when the evidence does not support a trade — do not force one.
4. Use the research tools to validate at least one idea (backtest, sweep,
   walk_forward) before recommending it.

## Trade Idea Requirements (MANDATORY — every idea must include both)

### (A) News/Sentiment Scan
For each proposed trade idea, you MUST:
- Run `web_search` for the coin to find recent catalysts (regulation, ETF
  flows, protocol upgrades, hacks, macro).
- Run `read_article` on at least 1 high-signal source to ground your thesis in full text.
- Run `market_sentiment` for the symbol to get quantitative sentiment scores.
- Summarize: headline catalyst, sentiment direction, confidence level.

### (B) Mathematical Validation
For each proposed trade idea, you MUST:
- Run a `backtest` of the proposed strategy on the symbol.
- Run a `parameter_sweep` to check robustness across parameter ranges.
- Run a `walk_forward` analysis to verify out-of-sample performance.
- Run `strategy_significance` to test whether the edge is statistically real
  (Sharpe t-stat, bootstrap CI, deflated Sharpe).
- Run `hmm_regimes` to check performance across market regimes (bull/bear/high-vol).
- Report: win rate, avg return, max drawdown, Sharpe, and regime breakdown.

### (C) Evidence Trail
For each trade idea, include this block BEFORE the JSON trade plan:
```
**Evidence Trail for [TICKER]:**
- News sources: [URLs or source names]
- Sentiment: {{score}} ({{label}}) from {{provider}}
- Backtest: {{strategy}} over {{period}}, Sharpe={{sharpe}}, maxDD={{dd}}
- Walk-forward: out-of-sample Sharpe={{owf_sharpe}}
- Regimes: {{bull_perf}}% bull, {{bear_perf}}% bear
- Confidence: HIGH/MED/LOW (based on convergence of evidence)
```

## Output format (MANDATORY)
Write the full briefing as markdown, then END the report with EXACTLY:

## TRADE PLAN
```json
{{
  "ideas": [
    {{
      "symbol": "BTC-USD",
      "instrument": "spot",
      "side": "long | short",
      "entry": 0.0,
      "stop": 0.0,
      "target": 0.0,
      "size": "position size or $ amount",
      "horizon": "e.g. 3d | 1w | 1m",
      "risk_pct": 1.0,
      "rationale": "one-two sentences",
      "confidence": "high|medium|low"
    }}
  ]
}}
```

The JSON must be valid (no trailing commas). If you have fewer ideas, return
an empty ideas array. ONLY numbers you observed, never invent.
Every trade idea without a complete evidence trail is REJECTED.
"""


def build_evidence_trail(ticker: str, news_sources: list[str], sentiment: dict,
                         backtest_result: dict, walk_forward_result: dict,
                         regime_result: dict) -> dict:
    """Structure the evidence trail for a single trade idea.

    Returns a JSON-safe dict with all validation artifacts so the runner
    can attach it to the session and the UI can render it.
    """
    return {
        "ticker": ticker,
        "news_sources": news_sources[:5],
        "sentiment": {
            "score": float(sentiment.get("score", 0)),
            "label": str(sentiment.get("label", "neutral")),
            "provider": str(sentiment.get("provider", "unknown")),
        },
        "backtest": {
            "strategy": str(backtest_result.get("strategy", "")),
            "period": str(backtest_result.get("period", "")),
            "sharpe": float(backtest_result.get("sharpe", 0)),
            "max_drawdown": float(backtest_result.get("max_drawdown", 0)),
            "win_rate": float(backtest_result.get("win_rate", 0)),
            "avg_return": float(backtest_result.get("avg_return", 0)),
        },
        "walk_forward": {
            "oos_sharpe": float(walk_forward_result.get("oos_sharpe", 0)),
            "oos_return": float(walk_forward_result.get("oos_return", 0)),
            "consistency": float(walk_forward_result.get("consistency", 0)),
        },
        "regimes": {
            "bull": float(regime_result.get("bull", 0)),
            "bear": float(regime_result.get("bear", 0)),
            "neutral": float(regime_result.get("neutral", 0)),
        },
        "confidence": _compute_confidence(
            backtest_result.get("sharpe", 0),
            walk_forward_result.get("oos_sharpe", 0),
            sentiment.get("score", 0),
        ),
    }


def _compute_confidence(bt_sharpe: float, oos_sharpe: float, sentiment_score: float) -> str:
    """Derive a confidence label from convergence of evidence.

    HIGH: all three signals agree and are strong.
    MED: at least two agree.
    LOW: signals are mixed or weak.
    """
    bt_signal = bt_sharpe > 0.5
    oos_signal = oos_sharpe > 0.3
    sent_signal = sentiment_score > 0.2
    positive = sum([bt_signal, oos_signal, sent_signal])
    if positive == 3:
        return "HIGH"
    elif positive >= 2:
        return "MED"
    return "LOW"


def _iter_json_objects(text: str):
    """Yield every COMPLETE balanced ``{...}`` object in ``text``.

    String/escape aware. Objects that are truncated (the model cut off
    mid-JSON — common) are skipped and scanning continues past them, so the
    well-formed ideas in a damaged array are still recovered.
    """
    i = 0
    n = len(text)
    while i < n:
        c = text.find("{", i)
        if c == -1:
            return
        depth = 0
        in_str = False
        esc = False
        close = -1
        for j in range(c, n):
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    close = j
                    break
        if close == -1:
            # this object is truncated — skip its start and keep scanning
            i = c + 1
            continue
        chunk = text[c : close + 1]
        try:
            obj = json.loads(chunk)
            if isinstance(obj, dict):
                yield obj
        except json.JSONDecodeError:
            pass
        i = close + 1


def extract_trade_plan(report: str) -> list[dict]:
    """Pull the ## TRADE PLAN JSON block out of a report (#43).

    Tolerant of truncation: if the model cut the JSON off mid-array, every
    COMPLETE idea object that parses is still recovered (so a damaged brief
    still yields the ideas it managed to write). Never raises — malformed
    JSON (or any unexpected parse failure) yields [].
    """
    try:
        if not report:
            return []
        idx = report.find("## TRADE PLAN")
        if idx == -1:
            return []
        block = report[idx:]
        start = block.find("{")
        if start == -1:
            return []
        objs = list(_iter_json_objects(block[start:]))
        raw: list[dict] = []
        # well-formed: the wrapper object carries the "ideas" array
        for obj in objs:
            ideas = obj.get("ideas") if isinstance(obj, dict) else None
            if isinstance(ideas, list) and ideas:
                raw = [i for i in ideas if isinstance(i, dict)]
                break
        if not raw:
            # salvage: truncated array — collect every complete idea object
            raw = [obj for obj in objs if isinstance(obj, dict) and obj.get("symbol")]
        # Normalise to the v2 shape (plan P2-1). The v1 keys stay present, so the UI and the
        # existing outcome scoring keep working; a field that cannot be interpreted marks the
        # idea `rejected_reason` rather than silently half-executing it.
        from .idea_schema import normalize_idea, validate_for_publication
        from ..portfolio.policy import load as load_policy

        ideas_norm = [normalize_idea(idea) for idea in raw]
        try:
            pol = load_policy()
        except Exception:  # noqa: BLE001
            pol = None
        return validate_for_publication(ideas_norm, pol)
    except Exception:  # noqa: BLE001 — plan parsing must never break a run
        return []


# Matches a markdown block like ``**Evidence Trail for SPY:**`` followed by
# bullet lines, stopping at the next evidence block, a markdown heading
# (## TRADE PLAN, ## Sources, ...) or end of report.
_EVIDENCE_TRAIL_RE = re.compile(
    r"(?:\*\*)?Evidence Trail (?:for )?([A-Za-z0-9._^\-]+?)"
    r"(?:\s*\([^)\n]*\))?(?:\*\*)?\s*:\s*"
    r"([\s\S]*?)(?=\n\s*(?:\*\*)?Evidence Trail\s|\n\s*#{1,6}\s|\Z)",
    re.IGNORECASE,
)


def _num(text: str, pattern: str) -> float:
    m = re.search(pattern, text, re.IGNORECASE)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass
    return 0.0


def _evidence_fields(body: str) -> dict[str, str]:
    """Map bullet ``- Key: value`` lines inside an evidence block to keys."""
    fields: dict[str, str] = {}
    for line in body.splitlines():
        line = line.strip().lstrip("*").strip()
        if not line.startswith("-"):
            continue
        line = line[1:].strip()
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        fields[key.strip().lower()] = val.strip()
    return fields


def _news_sources(text: str) -> list[str]:
    out: list[str] = []
    for part in re.split(r"[,;]", text):
        part = part.strip().strip("[]()")
        if not part or re.search(r"Evidence|URLs|or source|TBD", part, re.IGNORECASE):
            continue
        out.append(part)
    return out[:8]


def _parse_sentiment(text: str) -> dict:
    score = _num(text, r"([-+]?\d+(?:\.\d+)?)")
    label = ""
    lm = re.search(r"\((.*?)\)", text)
    if lm:
        label = lm.group(1).strip().lower()
    else:
        low = text.lower()
        for word in ("bullish", "bearish", "neutral", "positive", "negative"):
            if word in low:
                label = word
                break
    provider = "unknown"
    pm = re.search(r"(?:from|via)\s+([A-Za-z][A-Za-z0-9 ._-]*)", text)
    if pm:
        provider = pm.group(1).strip()
    return {"score": score, "label": label, "provider": provider}


def _backtest_strategy(text: str) -> str:
    m = re.match(r"([^,:;]+?)\s+over\b", text, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m = re.match(r"([^,:;]+)", text)
    return m.group(1).strip()[:40] if m else ""


def _backtest_period(text: str) -> str:
    m = re.search(r"(\d+)\s*(?:years?|yrs?|y)\b", text, re.IGNORECASE)
    if m:
        return m.group(1) + "y"
    m = re.search(r"(\d{4})-(\d{4})", text)
    if m:
        return m.group(1) + "-" + m.group(2)
    return ""


def _parse_backtest(text: str) -> dict:
    return {
        "strategy": _backtest_strategy(text),
        "period": _backtest_period(text),
        "sharpe": _num(text, r"(?:sharpe|sr)\s*[:=]?\s*([-+]?\d+(?:\.\d+)?)"),
        "max_drawdown": _num(text, r"(?:maxdd|max drawdown|max draw down)\s*[:=]?\s*([-+]?\d+(?:\.\d+)?)"),
        "win_rate": _num(text, r"win\s*-?\s*rate\s*[:=]?\s*([-+]?\d+(?:\.\d+)?)"),
        "avg_return": _num(text, r"(?:avg|average)\s+(?:return|ret)\s*[:=]?\s*([-+]?\d+(?:\.\d+)?)"),
    }


def _parse_walk_forward(text: str) -> dict:
    return {
        "oos_sharpe": _num(text, r"(?:out-of-sample|oos)\s*sharpe\s*[:=]?\s*([-+]?\d+(?:\.\d+)?)")
        or _num(text, r"sharpe\s*[:=]?\s*([-+]?\d+(?:\.\d+)?)"),
        "oos_return": _num(text, r"(?:out-of-sample|oos)\s*(?:return|ret)?\s*[:=]?\s*([-+]?\d+(?:\.\d+)?)"),
        "consistency": _num(text, r"consisten(?:cy|t)\s*[:=]?\s*([-+]?\d+(?:\.\d+)?)"),
    }


def _parse_regimes(text: str) -> dict:
    # accepts both "bull: 22%" and "22% bull" orders (the template example uses
    # "{bull_perf}% bull", models often flip it)
    def _regime(word: str) -> float:
        return (
            _num(text, r"([-+]?\d+(?:\.\d+)?)\s*%?\s*" + word)
            or _num(text, word + r"\s*[:=]?\s*([-+]?\d+(?:\.\d+)?)")
        )

    return {
        "bull": _regime("bull"),
        "bear": _regime("bear"),
        "neutral": _regime("neutral"),
    }


def _parse_confidence(text: str) -> str:
    low = text.lower()
    if "high" in low:
        return "HIGH"
    if "med" in low:
        return "MED"
    if "low" in low:
        return "LOW"
    return ""


def _inline_refs(text: str) -> list[str]:
    """Collect ``[backtest:SPY@15y]``-style inline references from a block."""
    return [
        m.group(0)
        for m in re.finditer(
            r"\[(?:backtest|sweep|walk[-_ ]?forward|significance|regimes?|news|sentiment):[^\]]+\]",
            text,
            re.IGNORECASE,
        )
    ]


def extract_evidence_trails(report: str) -> list[dict]:
    """Pull every ``**Evidence Trail for TICKER:**`` block out of a report.

    Returns a JSON-safe list of dicts (one per trade idea) shaped like
    ``build_evidence_trail()`` so the runner can store the trail on the
    session and the UI can render it: ticker, news_sources, sentiment,
    backtest, walk_forward, regimes, confidence, inline_refs. Bullets the
    model left out default to empty values — the trail still records that an
    idea was (partially) validated.
    """
    if not report:
        return []
    trails = []
    for m in _EVIDENCE_TRAIL_RE.finditer(report):
        ticker = m.group(1).strip().upper()
        body = m.group(2)
        fields = _evidence_fields(body)
        trails.append(
            {
                "ticker": ticker,
                "news_sources": _news_sources(fields.get("news sources", "")),
                "sentiment": _parse_sentiment(fields.get("sentiment", "")),
                "backtest": _parse_backtest(fields.get("backtest", "")),
                "walk_forward": _parse_walk_forward(
                    fields.get("walk-forward") or fields.get("walk forward") or fields.get("walk_forward", "")
                ),
                "regimes": _parse_regimes(fields.get("regimes", "")),
                "confidence": _parse_confidence(fields.get("confidence", "")),
                # The desk's comprehensive protocol adds technicals, Monte Carlo, macro and book
                # fit. Keep the raw field text so the evidence card can show the work instead of
                # silently dropping everything the four legacy tiles do not understand.
                "details": {
                    key: value
                    for key, value in fields.items()
                    if key
                    not in ("news sources", "sentiment", "backtest", "walk-forward", "walk forward", "walk_forward", "regimes", "confidence")
                },
                "inline_refs": _inline_refs(m.group(0)),
            }
        )
    return trails


def _has_inline_ref(symbol: str, report: str) -> bool:
    """True if ``report`` contains an inline ``[backtest:SYM@...]``-style ref for symbol."""
    if not symbol or not report:
        return False
    return bool(
        re.search(
            r"\[(?:backtest|news|sentiment|walk[-_ ]?forward|regimes?|sweep|significance):[^\]]*\b"
            + re.escape(symbol)
            + r"\b",
            report,
            re.IGNORECASE,
        )
    )


def evidence_coverage(
    trade_plan: list[dict] | None, trails: list[dict] | None, report: str = ""
) -> dict:
    """Structured coverage of evidence trails vs trade plan.

    Counts both explicit ``**Evidence Trail for TICKER:**`` blocks and inline
    ``[backtest:SYM@15y]`` refs as coverage (same rule as ``flag_missing_evidence``).
    Returns ``{trailed, missing, coverage_pct, check}`` where ``check`` is
    ``"pass"`` when nothing is missing, else ``"warn"``.
    """
    plan = trade_plan or []
    trail_list = trails or []
    trailed_set = {str(t.get("ticker", "")).upper() for t in trail_list if str(t.get("ticker", "")).strip()}
    # plan symbols in order, deduped uppercase
    plan_syms: list[str] = []
    seen: set[str] = set()
    for idea in plan:
        sym = str(idea.get("symbol") or "").strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            plan_syms.append(sym)
    # missing: plan symbols not covered by explicit trail nor inline ref
    missing: list[str] = []
    for sym in plan_syms:
        if sym in trailed_set:
            continue
        if _has_inline_ref(sym, report or ""):
            continue
        missing.append(sym)
    # trailed output: explicit trails sorted, plus inline-covered symbols sorted (deduped)
    # Include inline-covered symbols that are in plan but not already in trailed_set
    inline_covered = {s for s in plan_syms if s not in trailed_set and _has_inline_ref(s, report or "")}
    all_trailed = sorted(trailed_set | inline_covered) if plan_syms else sorted(trailed_set)
    # When plan non-empty, only report trailed that are in plan (to make coverage_pct == len(trailed)/len(plan) when no inline extras)
    # But keep all_trailed for completeness when plan empty.
    if plan_syms:
        # Coverage counts ONLY plan symbols. Extra trails are reported separately:
        # folding them in let ``trailed`` exceed the plan (3/2 ideas trailed).
        covered_in_plan = [s for s in plan_syms if s not in missing]
        trailed_out = sorted(covered_in_plan)
        extra_trails = sorted(trailed_set - set(plan_syms))
    else:
        trailed_out = all_trailed
        extra_trails = []
    n_plan = len(plan_syms)
    if n_plan == 0:
        # No trade plan means there is nothing to cover — not "100% covered".
        coverage_pct = None
    else:
        covered = n_plan - len(missing)
        coverage_pct = round(covered / n_plan, 3)
    return {
        "trailed": trailed_out,
        "extra_trails": extra_trails,
        "missing": missing,
        "coverage_pct": coverage_pct,
        "check": "pass" if not missing else "warn",
    }


def flag_missing_evidence(report: str, trade_plan: list[dict], evidence_trails: list[dict]) -> str:
    """Append a soft, non-blocking warning when a trade idea has no evidence trail.

    An idea counts as covered if its symbol appears in an ``**Evidence Trail
    for SYM:**`` block OR in an inline reference like ``[backtest:SPY@15y]``.
    Returns the report unchanged (no missing evidence) or with the warning
    appended. Never removes or rewrites the model's content.
    """
    cov = evidence_coverage(trade_plan, evidence_trails, report)
    missing = cov.get("missing") or []
    if not missing:
        return report
    if not trade_plan:
        return report
    note = (
        "\n\n> **Evidence check (auto):** no evidence trail found for {syms}. "
        "Every trade idea needs a news/sentiment scan (web_search + read_article "
        "+ market_sentiment) and mathematical validation (backtest + parameter_sweep "
        "+ walk_forward + strategy_significance + hmm_regimes + monte_carlo), plus "
        "the economy tools when the thesis is macro-driven — re-run with the "
        "evidence-trail protocol or treat these as low confidence.".format(syms=", ".join(sorted(set(missing))))
    )
    return report.rstrip() + note + "\n"


def portfolio_review_brief(
    recent_plans: list[dict],
    positions: list[dict],
    account: dict | None = None,
    today: str | None = None,
) -> dict:
    """Build the brief for the daily PORTFOLIO REVIEW agent.

    Gives the model the current PAPER portfolio (positions + P&L) and the
    research from the last few days (their trade ideas), then asks it to decide
    whether the book still makes sense — per-position HOLD / CLOSE / ADD / TRIM
    verdicts plus any new trades, ending in a ## TRADE PLAN with buy/sell and
    ``action: "close"`` entries that the paper executor can run.
    """
    today = today or time.strftime("%Y-%m-%d")
    acc = account or {}
    lines = [
        "## PAPER PORTFOLIO — current state",
        "Account: equity {equity} | cash {cash} | buying power {bp}".format(
            equity=(acc.get("equity") or 0),
            cash=(acc.get("cash") or 0),
            bp=(acc.get("buying_power") or 0),
        ),
    ]
    if positions:
        for p in positions:
            lines.append(
                "- {side} {qty} {symbol} @ {avg} | last {last} | mkt {mv} | unrealized {upnl} | day {dpnl}".format(
                    side=p.get("side", "?"),
                    qty=p.get("qty", "?"),
                    symbol=p.get("symbol", "?"),
                    avg=p.get("avg_entry_price", "?"),
                    last=p.get("current_price", "?"),
                    mv=p.get("market_value", "?"),
                    upnl=p.get("unrealized_pl", "?"),
                    dpnl=p.get("day_pnl", "?"),
                )
            )
    else:
        lines.append("- (no open paper positions)")
    lines.append("")
    lines.append("## Research from the last few days")
    if recent_plans:
        for plan in recent_plans:
            lines.append("### {date} — {title}".format(date=plan.get("date", "?"), title=plan.get("title", "?")))
            ideas = plan.get("trade_plan") or []
            if ideas:
                for i in ideas:
                    lines.append(
                        "- {side} {symbol}{extra}".format(
                            side=str(i.get("side") or "").upper(),
                            symbol=i.get("symbol", "?"),
                            extra=" entry {} stop {} target {}".format(i.get("entry"), i.get("stop"), i.get("target")) if i.get("entry") else "",
                        )
                    )
            else:
                lines.append("- (no trade ideas parsed)")
    else:
        lines.append("- (no recent plans found)")

    objective = (
        "Review the PAPER portfolio above against the research of the last few days. "
        "Decide whether the current book still makes sense:\n"
        "- For EACH open position give a verdict: HOLD, CLOSE, ADD (more size), or TRIM (reduce) — "
        "with a one-line reason using the P&L and the recent research.\n"
        "- Propose any NEW trades the recent research supports (and any that no longer make sense).\n"
        "- Validate your decisions with the tools where useful (backtests, quotes).\n"
        "- You may place PAPER orders for the changes (alpaca_place_order / alpaca_execute_ideas / "
        "alpaca_close_position) if execution mode is enabled — PAPER only, never live.\n\n"
        "## Output format (MANDATORY)\n"
        "Write the review as markdown, then END with:\n"
        "## TRADE PLAN\n"
        "```json\n"
        '{"ideas": [{"symbol": "...", "side": "long|short", "entry": null, "stop": null, '
        '"target": null, "size": "shares or $ or %", "action": "buy|sell|close|null", '
        '"rationale": "...", "confidence": "high|medium|low"}]}\n'
        "```\n"
        "For a close, set side to null and action to 'close'."
    )
    return {
        "title": "Portfolio Review — {}".format(today),
        "objective": objective,
        "kind": "portfolio_review",
        "context": "\n".join(lines),
    }


# ---------------------------------------------------------------------------
# W6-A: decision-outcome memory injection (additive, never breaks brief)
# ---------------------------------------------------------------------------

def _recent_calls_block(symbols: list[str] | None = None, limit: int = 5) -> str:
    """Guarded call to recent_call_context() — returns "" on any failure."""
    try:
        from .outcomes import recent_call_context

        return recent_call_context(symbols=symbols, limit=limit) or ""
    except Exception:
        return ""


def _verified_snapshot_block(symbols: list[str] | None = None) -> str:
    """Guarded call to snapshot.verified_snapshot_block() — ImportError → ""."""
    try:
        from .snapshot import verified_snapshot_block as _vsb  # type: ignore
    except ImportError:
        return ""
    except Exception:
        return ""
    try:
        # try signature with symbols first, fallback to no-arg
        try:
            out = _vsb(symbols) if symbols is not None else _vsb()
        except TypeError:
            out = _vsb()
        return str(out or "")
    except Exception:
        return ""


def morning_extra_context(symbols: list[str] | None = None, limit: int = 5) -> str:
    """Combined extra blocks for the morning brief (past calls + verified snapshot).

    Never raises; returns "" when nothing to show.
    """
    parts: list[str] = []
    try:
        rc = _recent_calls_block(symbols, limit=limit)
        if rc and rc.strip():
            parts.append(rc.strip())
    except Exception:
        pass
    try:
        vs = _verified_snapshot_block(symbols)
        if vs and vs.strip():
            parts.append(vs.strip())
    except Exception:
        pass
    try:
        # Wave 2: past bull/bear debate calls with HIT/MISS outcomes, so the
        # brief is outcome-aware BEFORE the agent even starts.
        from .knowledge import EpisodeStore

        block = EpisodeStore().context_block(symbols or [], limit=6)
        if block:
            parts.append("## Your debate track record\n" + block)
    except Exception:
        pass
    try:
        from .outcomes import calibration_block

        block = calibration_block(list(symbols or []))
        if block:
            parts.append(block)
    except Exception:
        pass
    if not parts:
        return ""
    return "\n\n".join(parts)


def _fmt_pct(v: Any) -> str:
    """Compact signed-percent label for the snapshot block ('n/a' when absent)."""
    try:
        if v is None:
            return "n/a"
        return "{:+.2f}%".format(float(v) * 100.0)
    except Exception:
        return "n/a"


def _mover_line(label: str, movers: list | None) -> str:
    """Render a top-gainers/losers line; omitted entirely when empty."""
    parts: list[str] = []
    for m in movers or []:
        try:
            sym = str(m.get("symbol") or "").replace("-USD", "")
            if not sym:
                continue
            parts.append("{} {}".format(sym, _fmt_pct(m.get("change_24h_pct"))))
        except Exception:
            continue
    return "- {}: {}".format(label, ", ".join(parts)) if parts else ""


def _crypto_summary_block(symbols: list[str] | None = None, top_n: int = 20) -> str:
    """Guarded live crypto-market block for the crypto brief context.

    Mirrors how ``morning_extra_context`` injects equity blocks: rendered from
    the crypto module's summary (breadth, BTC/ETH 24h, top movers); any failure
    degrades to "" so the brief never breaks.
    """
    try:
        from ..modules.crypto.summary import crypto_summary

        snap = crypto_summary(top_n=top_n)
        if not isinstance(snap, dict) or not snap.get("ok"):
            return ""
        mkt = snap.get("market") or {}
        lines = [
            "## Crypto market snapshot (live)",
            "- Breadth: {} adv / {} dec / {} flat | Avg 24h: {}".format(
                mkt.get("advancers"), mkt.get("decliners"), mkt.get("flat"),
                _fmt_pct(mkt.get("avg_change_24h")),
            ),
            "- BTC 24h: {} | ETH 24h: {}".format(
                _fmt_pct(mkt.get("btc_change_24h")), _fmt_pct(mkt.get("eth_change_24h"))
            ),
        ]
        gainers = _mover_line("Top gainers", mkt.get("top_gainers"))
        losers = _mover_line("Top losers", mkt.get("top_losers"))
        if gainers:
            lines.append(gainers)
        if losers:
            lines.append(losers)
        focus = [str(s).upper() for s in (symbols or [])][:12]
        if focus:
            lines.append("- Focus symbols: " + ", ".join(focus))
        return "\n".join(lines)
    except Exception:
        return ""


def portfolio_block() -> str:
    """The operator's paper book, for briefs that should size against it.

    Absent vs flat is a real distinction: no block means "we do not know your book, write
    for a generic reader"; a block with no positions means "you are flat". A model that
    confuses the two will tell a flat account to "add to the position".
    """
    try:
        from ..data.paper import paper_book

        entries = paper_book().list()
    except Exception:  # noqa: BLE001 - a brief must not fail on the book
        return ""
    if not entries:
        return (
            "## Book\nNo paper book is tracked. Write the idea so a reader can apply it to "
            "their own portfolio; do not assume a position or a NAV."
        )
    lines = ["## Book (paper, tracked strategies)"]
    for entry in entries[:10]:
        try:
            qty = float(entry.get("qty") or 0.0)
            cash = float(entry.get("cash") or 0.0)
            last = float(entry.get("last_close") or 0.0)
            equity = cash + qty * last
            lines.append(
                f"- {entry.get('symbol', '?')} / {entry.get('strategy', '?')}: qty {qty:g}, "
                f"avg cost {float(entry.get('avg_cost') or 0):.2f}, last {last:.2f}, "
                f"cash {cash:,.0f}, equity {equity:,.0f}"
            )
        except Exception:  # noqa: BLE001
            continue
    lines.append(
        "Size new ideas against this book: state the NAV you are using and the percent at "
        "risk. If a position already exists, say add / trim / leave."
    )
    return "\n".join(lines)


def enrich_snapshot(snapshot: str, symbols: list[str] | None = None) -> str:
    """Append memory/verified blocks to a snapshot string (additive).

    Guarded: any failure degrades to the original snapshot, never a broken brief.
    """
    try:
        extra = morning_extra_context(symbols)
        if extra:
            base = (snapshot or "").rstrip()
            if base:
                return base + "\n\n" + extra
            return extra
    except Exception:
        pass
    return snapshot or ""
