# Axiom Trading Desk — API Reference

_Auto-generated from the app's OpenAPI spec — do not edit by hand. Regenerate with `python tools/gen_api_docs.py`._

**405 endpoints** · base URL `http://127.0.0.1:8000` · interactive docs at `/docs` (Swagger) and `/redoc`.

## Conventions

- **JSON in / JSON out.** All responses are JSON-safe (NaN/Inf/None, numpy scalars, pandas types and datetimes are converted to native types). Raw DataFrames are never returned.

- **Dates** are `YYYY-MM-DD` strings. Epoch timestamps are float seconds.

- **Errors** are FastAPI `HTTPException`: HTTP status + `{"detail": "..."}`. Common codes: `404` no data for symbol, `400` bad params, `500` engine failure.

- **Auto-fetch**: unless noted, endpoints auto-download a symbol's data from Yahoo Finance on first use and cache it under `backend/data_cache/raw/`.

- **Expensive calls** (large Monte Carlo, wide sweeps, walk-forward refits) can take tens of seconds; the frontend polls, so timeouts should be generous.

- **Secrets**: agent LLM keys and news/sentiment keys live in `backend/data_cache/agent/config.json` (gitignored) or env vars (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `FINNHUB_API_KEY`, `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`). Never commit keys.

- **CORS** is a computed allowlist (`app/core/origins.py`): this machine's loopback, LAN,
  Tailscale and `<name>.local` origins on the app ports, cached for 60 s. A foreign origin
  is still refused (DNS-rebinding defence); `AXIOM_CORS_ORIGINS` adds a tunnel domain.

## Endpoint index

### `activity`

- `GET ` /api/activity — Unified activity log — every persistent activity source aggregated into one chronological feed (newest first). Sources: research sessions (events + tool steps),

### `admin`

- `GET ` /api/admin/users — Admin List Users
- `POST` /api/admin/users — Admin Create User
- `DELETE` /api/admin/users/{user_id} — Admin Delete User
- `PATCH` /api/admin/users/{user_id} — Admin Update User
- `POST` /api/admin/users/{user_id}/password — Admin Reset Password

### `agent`

- `POST` /api/agent/chat — One conversational turn: returns the reply and the tool calls behind it.
- `POST` /api/agent/chat/stream — One conversational turn, streamed as Server-Sent Events.
- `GET ` /api/agent/chat/{sid}/history — The conversation as the model has seen it, newest last.
- `GET ` /api/agent/config — Current research-agent config. Keys: provider, provider_label, api, base_url, model, temperature, max_rounds, hitl, *_api_key_set flags, default_models, alpaca_
- `PUT ` /api/agent/config — Update the agent config JSON (provider, model, keys) and persist it. Body uses config keys like provider, api_key, base_url, model, temperature, max_rounds, hit
- `POST` /api/agent/crypto-brief — Create + run a DAILY CRYPTO BRIEF session: live TOP-N crypto market summary injected as context (breadth, BTC/ETH, movers), report ends with a structured ## TRA
- `POST` /api/agent/dag/plan — Compile a research brief into a Plan-as-Contract DAG (P1-1).
- `GET ` /api/agent/dag/runs/{run_id} — Full DAG run record (status, per-layer task ids, artifacts, hashes, synthesis report, trade plan, evidence coverage); 404 if unknown; 501 while AXIOM_DAG_ENABLE
- `GET ` /api/agent/dag/runs/{run_id}/artifacts/{task_id} — One task's artifact (P1-1): ?format=json (default, capped rows) or csv for dataframe artifacts. 404 on unknown run/task; 501 while disabled.
- `GET ` /api/agent/dag/runs/{run_id}/evidence — Evidence for report synthesis (P1-1): per-idea coverage (which taskIds back each idea), the trade plan and the synthesis report. 404 on unknown run; 501 while A
- `GET ` /api/agent/dag/{plan_id} — Full DAG plan document (contract tasks, status draft|approved, layers for the DAG view); 404 if unknown; 501 while AXIOM_DAG_ENABLED=0.
- `PUT ` /api/agent/dag/{plan_id} — Edit a draft plan's contract (tool_args/checks per task): body {tasks: [...]} or {title?, tasks?}; revalidated by the schema gate (400 on violation, 400 once ap
- `POST` /api/agent/dag/{plan_id}/approve — Approve a draft DAG plan for execution (draft -> approved, idempotent); 404 if unknown; 501 while AXIOM_DAG_ENABLED=0.
- `POST` /api/agent/dag/{plan_id}/run — Start a DAG plan run in the background (async like session runs).
- `POST` /api/agent/desk-run — Run the DAILY DESK RUN: exit verdicts + 0-3 new ideas from the deterministic funnel.
- `POST` /api/agent/eval — Start a decision-level evaluation over a ticker x date grid.
- `GET ` /api/agent/eval/compare — Compare two visible saved grids on matching decisions, evidence and scored outcomes.
- `GET ` /api/agent/eval/runs — Recent evaluation grids, newest first, with their summaries.
- `GET ` /api/agent/eval/runs/{run_id} — One evaluation grid: its config, summary and every cell with its score.
- `POST` /api/agent/eval/runs/{run_id}/settle — Score pending saved decisions with completed bars from the local cache.
- `POST` /api/agent/evening-brief — Create + run an evening market-close brief session ('The Closing Tape').
- `GET ` /api/agent/learnings — Knowledge base (#25, P0-1): list persistent agent learnings. Supports kind/tag/owner filters.
- `POST` /api/agent/learnings — Add a learning to the knowledge base (#25).
- `POST` /api/agent/learnings/teach — Teach button lane (P0-1): human-initiated correction as a tagged learning.
- `DELETE` /api/agent/learnings/{lid} — Delete a knowledge-base learning by id; 404 if not found.
- `POST` /api/agent/learnings/{lid}/promote — Promote a learning into the shared `global` bucket (P1-4).
- `GET ` /api/agent/market-context — Pre-open market snapshot for morning briefs (#42).
- `GET ` /api/agent/models — List models available for a provider (for the Panel page's model picker and the Settings page's model list). Local servers are probed keyless; providers without
- `POST` /api/agent/models — List models for a provider using the caller's API key (for the Settings page's model picker). Body {provider, base_url?, api_key?}; the key travels in the POST 
- `POST` /api/agent/morning-brief — Create + run a morning brief session (#42): market context injected, report ends with a structured ## TRADE PLAN block (#43).
- `POST` /api/agent/panel — Multi-model consensus & bull/bear debate (#4): run the same brief on 2+ models in parallel (any mix of local/cloud), then synthesize.
- `GET ` /api/agent/panels — List saved multi-model panel presets (API keys redacted). Returns {panels: [{name, mode, max_rounds, members, moderator}]}.
- `POST` /api/agent/panels — Save (create or replace) a panel preset by name. Body {name, mode, max_rounds, members: [{provider, role, model, ...}], moderator}; responds with the saved entr
- `DELETE` /api/agent/panels/{name} — Delete a saved panel preset by name; 404 if it doesn't exist.
- `POST` /api/agent/parse-brief — One-line brief parsing (#23): NL request -> structured brief via LLM.
- `POST` /api/agent/portfolio-review — Run (or schedule) the DAILY PORTFOLIO REVIEW agent.
- `GET ` /api/agent/providers — List supported LLM providers and their presets. Returns {providers: {name: {label, api, base_url, model, env_key}}}.
- `GET ` /api/agent/rag — Semantic RAG (#51): retrieve relevant memory (knowledge + journal + past sessions) for a query — char n-gram similarity, no external deps.
- `GET ` /api/agent/rag/search — Leased web-search proxy (P1-3): Tavily → Exa → local keyless fallback.
- `POST` /api/agent/rag/vault — Leased web-search proxy (P1-3, POST form): same providers as `GET /api/agent/rag/search`. Body `{query, top_k=8, symbols=[]}`. No key required; never 500s.
- `GET ` /api/agent/sessions — List research sessions (newest first) as summaries, capped via `limit` (hard ceiling 1000 — ops hardening sweep). Each: {id, status, title, objective, symbols, 
- `POST` /api/agent/sessions — Create a research session with an optional date or zoned `news_as_of` cutoff.
- `DELETE` /api/agent/sessions/{sid} — Delete a research session by id; 404 if not found.
- `GET ` /api/agent/sessions/{sid} — Full session document (brief, report, events, steps, tool_calls, provenance, replay, critique, pending gates, trade_plan) with api_key values redacted. tool_cal
- `POST` /api/agent/sessions/{sid}/approve — Resolve a pending action: a HITL tool gate (#21) or a self-configuration proposal.
- `GET ` /api/agent/sessions/{sid}/diagnose — Why did this run fail? The same payload as the `diagnose_run` tool.
- `GET ` /api/agent/sessions/{sid}/evidence — Evidence trail for a research session (audit view, read-only): every tool step with its stable step_id, truncated args/result summaries and the source URLs it u
- `POST` /api/agent/sessions/{sid}/lint — Tool-grounded claim linter (#73): verify the session report's numbers against the tool results it actually observed.
- `POST` /api/agent/sessions/{sid}/resume — Resume an interrupted (or failed) run, with its existing history.
- `POST` /api/agent/sessions/{sid}/run — Start (or restart) a research session run in the background. Returns the session summary; 409 if the session is already running.
- `POST` /api/agent/sessions/{sid}/share — Create a shareable read-only link for a finished session (#32).
- `GET ` /api/agent/sessions/{sid}/trajectory — The run's trajectory: every step, joined to the tokens and cost of its round.
- `POST` /api/agent/stock-research — Create + run a focused stock/event research session (kind `stock`).
- `POST` /api/agent/weekly-brief — Weekly research brief (added overnight): market recap + this week's outlook + 1-3 trades. Same pipeline as the morning brief but framed weekly.

### `alerts`

- `GET ` /api/alerts — Intraday alerts (#46): list + event log (both capped via ``limit``; newest entries kept) + configured webhooks (#68).
- `POST` /api/alerts — Create an intraday price alert; returns the stored alert document. Body {symbol, condition, value, label?, one_shot?} with condition one of price_above|price_be
- `POST` /api/alerts/check — Force an alert check now.
- `DELETE` /api/alerts/webhooks — Remove a configured alert webhook by URL; 404 if not found.
- `POST` /api/alerts/webhooks — Add a webhook (generic or Discord URL) for fired-alert notifications (#68).
- `DELETE` /api/alerts/{aid} — Delete an alert by id; 404 if not found.

### `alpaca`

- `GET ` /api/alpaca/account — Alpaca account summary for the paper or live account. Keys: account_number, status, currency, equity, cash, portfolio_value, long/short_market_value, buying_pow
- `POST` /api/alpaca/buy-morning-brief — Buy the latest morning brief's trade ideas on the PAPER account.
- `GET ` /api/alpaca/clock — Alpaca market clock: open flag plus next open/close timestamps.
- `POST` /api/alpaca/close-all — Close every open tradable ledger row in this account mode through the OMS.
- `GET ` /api/alpaca/config — Alpaca config flags from agent settings (never the raw keys).
- `PUT ` /api/alpaca/config — Update Alpaca credentials and mode flags in agent config.
- `POST` /api/alpaca/execute-plan — Turn a plan's / panel's trade ideas into Alpaca orders and place them.
- `GET ` /api/alpaca/orders — Alpaca orders filtered by status, limit and optional symbol. Returns {orders: [{id, symbol, qty, filled_qty, side, type, order_class, limit_price, stop_price, s
- `POST` /api/alpaca/orders — Open a long position through the OMS (paper by default).
- `DELETE` /api/alpaca/orders/{order_id} — Cancel an open entry order by id; returns {ok, order_id}.
- `GET ` /api/alpaca/orders/{order_id} — Api Alpaca Order Get
- `PATCH` /api/alpaca/orders/{order_id} — Replace an open order's parameters (e.g. raise a resting limit price to the current market so it fills). Only the provided fields are updated.
- `GET ` /api/alpaca/portfolio-history — Portfolio equity history from Alpaca for a period/timeframe. Returns {period, timeframe, points: [{t, equity}], profit_loss, base_value}.
- `GET ` /api/alpaca/positions — Open Alpaca positions with live mark and P&L. Returns {positions: [{symbol, qty, avg_entry_price, current_price, market_value, unrealized_pl, unrealized_plpc, d
- `DELETE` /api/alpaca/positions/{symbol} — Close one ledger position by symbol through the OMS; returns its close result.
- `GET ` /api/alpaca/quote/{symbol} — Live bid/ask/last for a symbol (Alpaca data API, IEX real-time).
- `GET ` /api/alpaca/status — Alpaca connectivity probe: config state plus account and market clock. `paper` overrides the configured mode. Keys: configured, paper, base_url, account, clock 

### `attribution`

- `GET ` /api/attribution — P&L attribution over actual trade/journal history: realized P&L broken down by symbol, strategy, plan, and sector, plus a plan-vs-ad-hoc split. Returns {by_symb

### `audit`

- `GET ` /api/audit/calls — List LLM calls, newest first, with filters (session, pass, provider, model, prompt, success, free-text, time window, minimum tokens).
- `GET ` /api/audit/calls/{call_id} — One LLM call in full: the exact redacted request that was sent and the response that came back, plus usage, cost, latency and prompt identity.
- `GET ` /api/audit/calls/{call_id}/raw — The stored request and response bodies as plain text.
- `GET ` /api/audit/config — The audit settings actually in force, plus row counts and the time span — everything the Settings page needs to explain what is being recorded.
- `PUT ` /api/audit/config — Persist the mutable audit settings (retention, body capture, mirror).
- `GET ` /api/audit/decisions — The decision ledger: every trade decision with its reason, the evidence behind it, the LLM call that produced it and (later) its realized outcome.
- `GET ` /api/audit/decisions/{decision_id} — One decision, with the calls and tool steps that support it resolved.
- `POST` /api/audit/export — Build a publication audit bundle: one self-describing, hash-verified zip.
- `GET ` /api/audit/exports — Every bundle built, newest first. A row outlives its file on purpose: "a bundle was built and handed over" is part of the audit record. Admin-only.
- `DELETE` /api/audit/exports/{export_id} — Delete a bundle file (the provenance row stays). Admin-only.
- `GET ` /api/audit/exports/{export_id}/download — Download a bundle, verified against the hash recorded when it was built. Admin-only.
- `GET ` /api/audit/http — Every outbound API call Axiom made (news, sentiment, search, crypto, macro, broker, webhook): provider, kind, URL, status, bytes and latency.
- `GET ` /api/audit/http/{row_id} — One outbound call in full (URL, request body, response preview, error).
- `GET ` /api/audit/models — Which models actually ran, with their call/token/cost totals.
- `POST` /api/audit/purge — Delete ledger rows older than a cutoff.
- `GET ` /api/audit/sessions/{sid}/calls — Every LLM call this session made, with its own token/cost roll-up.
- `GET ` /api/audit/sessions/{sid}/conversation — The session as a chat-shaped thread for the Research console.
- `GET ` /api/audit/sessions/{sid}/cost — Tokens and cost for one session, split by model and by pass (brief, critic, debate personas, risk triad, moderator, …).
- `GET ` /api/audit/sessions/{sid}/decisions — The decision rows one session produced.
- `POST` /api/audit/sessions/{sid}/decisions/backfill — Reconstruct decision rows for a session that predates the ledger.
- `GET ` /api/audit/stats — Aggregate the ledger: calls, tokens, cost, latency percentiles and error rate, broken down by provider / model / pass, plus the outbound-HTTP and decision roll-
- `GET ` /api/audit/timeline — The unified harness for one session: LLM calls, decisions and outbound API calls merged into one time-ordered array of typed entries.

### `auth`

- `POST` /api/auth/login — Auth Login
- `POST` /api/auth/logout — Auth Logout
- `GET ` /api/auth/me — Auth Me
- `POST` /api/auth/password — Auth Change Password
- `GET ` /api/auth/tokens — Auth List Tokens
- `POST` /api/auth/tokens — Auth Create Token
- `DELETE` /api/auth/tokens/{pat_id} — Auth Revoke Token

### `backtest`

- `POST` /api/backtest — Full single-symbol backtest: equity curve, trades, monthly/yearly stats. Body is a BacktestRequest (symbol, strategy, strategy_params, date range, capital, comm
- `POST` /api/backtest/curvefit — Curve-fit diagnostics (#13): parameter surface flatness (PBSI-like), spike detection, trade leverage, and OOS train/test verdict.
- `POST` /api/backtest/dividends — Compare raw-price backtest equity with implied dividends held as cash.
- `POST` /api/backtest/ensemble — Multi-strategy ensemble combiner (#12): equal / inverse-vol / consensus.
- `POST` /api/backtest/intraday — Intraday backtest (#9): run a strategy on 1m-1h bars from Yahoo.
- `POST` /api/backtest/kelly — Kelly position sizer + risk of ruin (#23).
- `POST` /api/backtest/ml-signals — Walk-forward ML signal (#11): coverage, long/short split, and the strategy's backtest — the numpy logistic model re-fit on past bars only.
- `POST` /api/backtest/multiframe — Multi-timeframe ensemble (#12).
- `POST` /api/backtest/options — Options strategy backtester (#40) on a synthetic historical surface (#39).
- `POST` /api/backtest/pbo — Backtest overfitting probability (#14), CSCV-lite over the param grid.
- `POST` /api/backtest/recovery — Drawdown recovery distribution (#26): time-to-recover + current drawdown.
- `POST` /api/backtest/regimes — HMM regime detection (#53): Gaussian-HMM states over returns+vol with per-regime strategy performance and a state transition matrix.
- `POST` /api/backtest/scenarios — Scenario replay (#14): historical windows + hypothetical shocks, each diffed against the full-sample baseline.
- `POST` /api/backtest/signal-quality — Signal diagnostics (#13/#15): IC vs forward returns, hit rate by horizon, long/short leg quality, rolling-Sharpe alpha decay.
- `POST` /api/backtest/significance — Statistical significance toolkit (#14): Sharpe t-stat, bootstrap CI, deflated Sharpe, multiple-testing corrected p-values.
- `POST` /api/backtest/stress — Scenario stress sliders (#25): vol/fee/slippage/crash what-if on a backtest.
- `POST` /api/backtest/sweep — Parameter sweep: backtest a strategy across one parameter's values. Body {param_key, values, primary, ...}; returns {param, values, result_column, table: [{para
- `POST` /api/backtest/traintest — Proper out-of-sample protocol: sweep on the train slice, hold-out test. Body {param_key, values, train_frac, primary, ...}; returns best_value, train_ranking, t
- `POST` /api/backtest/walkforward — Walk-forward robustness: run the strategy on n_windows rolling windows. Body {symbol, strategy, strategy_params, n_windows, overlap, ...}; returns {n_windows, w
- `POST` /api/backtest/walkforward-heatmap — Walk-forward × parameter heatmap (#70): Sharpe surface per window.
- `POST` /api/backtest/walkforward-refit — Refit on expanding training data and evaluate on consecutive holdouts.

### `backup`

- `GET ` /api/backup/download — Download a tar.gz of all runtime state + _manifest.json.
- `GET ` /api/backup/manifest — What would be backed up — live file counts per root.
- `POST` /api/backup/restore — Restore a backup archive — extracts only the known runtime-state trees.

### `basket`

- `POST` /api/basket/diversified — Construct a momentum-ranked, low-correlation basket from the cache.

### `blotter`

- `GET ` /api/blotter — Live trade blotter: normalized order log across Alpaca (paper/live) and the PaperBook. Returns {orders: [{id, symbol, side, type, qty, filled_qty, avg_fill_pric
- `GET ` /api/blotter/plan-vs-execution — Plan-vs-execution comparison: intended plan orders vs actual fills. Returns per-idea fill and slippage with account and attribution. Historical estimates are id

### `brokers`

- `GET ` /api/brokers — Unified multi-broker overview: per-broker status probes plus aggregate totals. Returns {brokers: [{name, status: ok|error, note}], totals: {cash, market_value, 
- `GET ` /api/brokers/cash — Per-broker cash plus the summed total. Returns {brokers: [{name, cash, currency}], total}.
- `GET ` /api/brokers/orders — Recent orders across every broker, newest first, normalized to one canonical shape with a broker tag. Returns {orders: [{broker, id, symbol, side, type, qty, fi
- `GET ` /api/brokers/positions — All open positions across every broker, normalized to one canonical shape with a broker tag. Returns {positions: [{broker, symbol, qty, avg_price, market_value,

### `coach`

- `GET ` /api/coach — AI Coach (feature #18): behavioral coaching report from the journal.

### `compare`

- `POST` /api/compare — Compare strategies over symbols: ranked rows, best combo and a matrix. Body {symbols, strategies?, primary, ...}; returns {strategies, symbols, rows, primary, b

### `connectivity`

- `GET ` /api/connectivity — Active market-data connectivity status (reachable, state, latency, per-endpoint breakdown). Re-probes at most every 30s via the monitor.
- `GET ` /api/connectivity/log — Recent connectivity events (newest first) from the monitor's ring log.

### `correlation`

- `POST` /api/correlation — Pairwise correlation matrix of daily returns across cached symbols. Body {symbols, start?, end?}; returns {symbols, matrix, labels, returns}.
- `POST` /api/correlation/rolling — Rolling pair-correlation time series (feature #28).

### `crypto`

- `GET ` /api/crypto/summary — Quick crypto market summary over the top-N coins (default 20). Per coin: symbol/name/rank/price/24h+7d change/volume/last cached bar; market block: breadth, BTC

### `data`

- `POST` /api/data/backfill-history — Backfill deep historical daily data into the local cache from a broader free source (stooq by default). Merges additively — never truncates existing rows. Body 
- `GET ` /api/data/bars — Cross-symbol OHLCV read straight from the parquet cache via DuckDB.
- `GET ` /api/data/catalog — What is actually IN the parquet bar cache, one row per cached symbol.
- `GET ` /api/data/documents — The point-in-time news archive: what was published on or before ``as_of``.
- `GET ` /api/data/documents/backfill — The archive backfill's progress: symbols done, calls made, documents saved, errors.
- `POST` /api/data/documents/backfill — Backfill the news archive from Finnhub company-news (one year max on the free tier).
- `GET ` /api/data/fetches — Recent market-data calls, newest first: provider, symbol, status, rows, latency.
- `GET ` /api/data/providers — Health of the market-data providers: calls, failures, rate limits, latency.
- `POST` /api/data/quality — Quality report for many cached symbols at once.
- `GET ` /api/data/status — Cache freshness status: how many symbols are up-to-date vs stale, the oldest/newest fetch time, which sources were used, and quote-cache hit stats. Computed fro
- `GET ` /api/data/{symbol} — Cached OHLCV bars for a symbol, optionally date-sliced and unadjusted. Query: start, end, limit (capped at 100k rows), adjusted (feature #10). Returns {symbol, 
- `GET ` /api/data/{symbol}/quality — Data gap / quality report for a cached symbol (feature #11).

### `digest`

- `GET ` /api/digest — Daily brief that assembles what happened: events, alerts, movers, runs, plans.
- `GET ` /api/digest/ — Daily brief that assembles what happened: events, alerts, movers, runs, plans.

### `download`

- `POST` /api/download — Download (or refresh) symbols from Yahoo into the local cache.
- `POST` /api/download/seed — Download the CORE universe (~60 symbols: US/CA index ETFs, TSX leaders, megacaps).

### `drawdown`

- `GET ` /api/drawdown — FTMO/Topstep-style drawdown + daily-loss dashboard (Feature #8).

### `earnings`

- `GET ` /api/earnings/{symbol}/news — LLM-graded sentiment over a symbol's recent news (feature #3).
- `GET ` /api/earnings/{symbol}/news/raw — Raw recent news for a symbol (feature #3).
- `GET ` /api/earnings/{symbol}/summary — AI summary of a symbol's latest earnings event (feature #3).

### `econ`

- `GET ` /api/econ/anomalies — Just the detector's findings, ranked. Deterministic — no model involved.
- `GET ` /api/econ/briefing — The daily briefing.
- `GET ` /api/econ/briefings — Api Econ Briefings
- `GET ` /api/econ/counts — Row counts per table, for the diagnostics strip.
- `GET ` /api/econ/estimation — Estimate a Taylor rule and a reduced-form Phillips curve from cached FRED data.
- `GET ` /api/econ/forks — Fork history. Metadata only — results come from the detail route.
- `GET ` /api/econ/forks/{fork_id} — Api Econ Fork
- `GET ` /api/econ/forks/{fork_id}/lineage — Walk a fork back to its canonical root.
- `GET ` /api/econ/library — Named historical and hypothetical scenarios for the sandbox.
- `GET ` /api/econ/library/{scenario_id} — One scenario definition by id.
- `GET ` /api/econ/network — The sector input-output network, for a force/flow visual.
- `POST` /api/econ/outlook — Probability-weighted final outcome across the library (or a selected subset).
- `POST` /api/econ/report — Write an investigative report on the economy using the five econ tools.
- `GET ` /api/econ/report/settings — The report's current budget, so the page can display what it will actually do.
- `GET ` /api/econ/reports — The stored briefings, newest first. Metadata only.
- `POST` /api/econ/scenario — Fork the state, apply shocks, roll Monte Carlo paths, and return percentiles.
- `GET ` /api/econ/scenarios — Api Econ Scenarios
- `POST` /api/econ/scenarios — Api Econ Save Scenario
- `DELETE` /api/econ/scenarios/{scenario_id} — Api Econ Delete Scenario
- `POST` /api/econ/sensitivity — A tornado over the supplied shocks: how much does each lever move the final outcome?
- `GET ` /api/econ/snapshots — Stored states. Metadata only — the payloads come from the detail route.
- `GET ` /api/econ/snapshots/{snapshot_id} — One stored state, validated on read.
- `GET ` /api/econ/state — The canonical economic state with the anomaly detector's findings.
- `POST` /api/econ/state/refresh — Re-derive the state, optionally permitting a live calibration fetch.
- `GET ` /api/econ/targets — Every shock target the engine understands, grouped for a UI picker.
- `GET ` /api/econ/transmission — How a change in one variable propagates, ranked by elasticity.
- `GET ` /api/econ/validation — Directional validation of every library episode plus the coefficient card.

### `events`

- `GET ` /api/events — Forward event calendar + plan/watchlist overlap alerts (feature #23).

### `execution`

- `GET ` /api/execution/approve/{token} — Preview what an approval link would do (no side effects, no state change).
- `POST` /api/execution/approve/{token} — Redeem an approval link (single use) through the OMS.
- `POST` /api/execution/arm — Arm LIVE trading for a bounded window. Body `{account_last4, days?, max_notional?, max_orders?}`.
- `POST` /api/execution/close — Close a ledger position. Body `{ledger_id, mode?, reason?, dry_run?, plan_id?, idea_id?}`.
- `GET ` /api/execution/day-guard — Return active day-trading risk profile, PDT headroom & open day-sleeve auto-flat flags.
- `POST` /api/execution/day-guard/check — Evaluate a proposed day-sleeve trade against PDT, daily loss, consecutive losers & 15:50 ET cutoff.
- `POST` /api/execution/day-replay — Replay one completed equity session from locally cached bars.
- `POST` /api/execution/halt — Kill switch: block every new order until resumed. Body `{reason?}`.
- `GET ` /api/execution/queue — Queued order intents waiting for the 09:35 window.
- `POST` /api/execution/queue/{intent_id}/cancel — Cancel a queued intent before the window sends it.
- `POST` /api/execution/resume — Clear the kill switch (the arming state is untouched).
- `GET ` /api/execution/state — Halt/arm state: `{halted, halt_reason, armed, armed_until, orders_today}`.
- `POST` /api/execution/stop — Move a position's stop. Body `{ledger_id, stop, mode?, dry_run?}`.
- `POST` /api/execution/submit — Size, gate and submit one idea with an optional reduction in its risk budget.
- `POST` /api/execution/trim — Trim a ledger position by a fraction of the held quantity (never of equity).
- `POST` /api/execution/window — Run the order window now: re-gate every queued intent and send what still qualifies.

### `experiments`

- `DELETE` /api/experiments — Bulk-clear the experiment store (optionally only one `source`). Useful to wipe scripted/test runs that land in the 'user' bucket.
- `GET ` /api/experiments — Experiment store (#48): browse recorded results. `source` filters to 'agent' (LLM runs) or 'user' (UI/API runs); `start`/`end` (YYYY-MM-DD) filter by when the e
- `GET ` /api/experiments/stats — Experiment-store aggregates: totals by tool, symbol and source. Returns {n, by_tool, by_symbol, by_source, last_ts}.
- `DELETE` /api/experiments/{eid} — Delete one recorded experiment by id; 404 if not found.

### `explain`

- `GET ` /api/explain — "Why?" explainability panel (#11): every AI recommendation with a has-evidence flag. Returns {items, n, n_with_evidence, n_missing_evidence}; each item carries 
- `GET ` /api/explain/{idea_id} — "Why?" breakdown for one recommendation (#11): the claim text, the ordered reasoning chain (tool steps that produced it), the cited sources with links, and the 

### `export`

- `GET ` /api/export/{kind} — Export Kind

### `ext`

- `DELETE` /api/ext/{slug} — Ext Root Dispatch
- `GET ` /api/ext/{slug} — Ext Root Dispatch
- `PATCH` /api/ext/{slug} — Ext Root Dispatch
- `POST` /api/ext/{slug} — Ext Root Dispatch
- `PUT ` /api/ext/{slug} — Ext Root Dispatch
- `DELETE` /api/ext/{slug}/{path} — Ext Path Dispatch
- `GET ` /api/ext/{slug}/{path} — Ext Path Dispatch
- `PATCH` /api/ext/{slug}/{path} — Ext Path Dispatch
- `POST` /api/ext/{slug}/{path} — Ext Path Dispatch
- `PUT ` /api/ext/{slug}/{path} — Ext Path Dispatch

### `grading`

- `GET ` /api/grading/overview — Plan grading overview: per-strategy hit rate, expectancy, avg R, total R and cumulative-R curves from graded (closed) plan ideas, plus an overall aggregate and 
- `GET ` /api/grading/plan/{plan_id} — Grade a single saved plan's trade ideas: per-idea hit, R-multiple, MAE/MFE and outcome plus a summary. 404 if the plan doesn't exist; otherwise never 500s.

### `health`

- `GET ` /api/health — Server health: status, epoch time, Yahoo connectivity, cached symbol count, plus app version / uptime / data-cache freshness (ops hardening sweep).

### `intraday`

- `GET ` /api/intraday/{symbol} — Recent intraday OHLCV from Yahoo, persisted for replay (feature #59).

### `jobs`

- `GET ` /api/jobs — List scheduled jobs (soonest first) with counts and the latest runs.
- `POST` /api/jobs — Create a job. Validated by `jobs.schemas.build`, so the agent's tool and the UI cannot disagree about what is legal.
- `GET ` /api/jobs/runs — Recent runs across every visible job, newest first. `status` accepts a set.
- `GET ` /api/jobs/runs/{run_id} — One run: status, duration, error, and the session it produced.
- `POST` /api/jobs/seed — Install the default desk schedule (Desk Run, guard check, funnel, weekly review).
- `DELETE` /api/jobs/{job_id} — Soft-delete a job: it stops firing, the row and its runs survive.
- `GET ` /api/jobs/{job_id} — One job plus its run history (newest first).
- `PUT ` /api/jobs/{job_id} — Edit a job. Changing the schedule re-anchors the cadence from now.
- `POST` /api/jobs/{job_id}/pause — Pause a job. Its run history is untouched and `resume` recomputes the next fire.
- `POST` /api/jobs/{job_id}/resume — Resume a paused job, scheduling the next fire from now rather than from the past.
- `POST` /api/jobs/{job_id}/run — Fire a job immediately without moving its cadence. Returns the run id to poll.
- `GET ` /api/jobs/{job_id}/runs — One job's run history, newest first (the append-only table).

### `journal`

- `GET ` /api/journal — Trade journal (#44): list trades (latest first, capped via ``limit``) + stats computed over the full history.
- `POST` /api/journal — Record a closed trade in the journal; pnl and R-multiple are computed. Body {symbol, side, entry, exit, qty, risk?, date?, setup?, notes?}; returns the stored e
- `GET ` /api/journal/insights — Derive knowledge-base insights from the journal, and optionally add them to the agent's knowledge base so future briefs account for what works.
- `DELETE` /api/journal/{tid} — Delete a journal trade by id; 404 if not found.

### `library`

- `GET ` /api/library — List Strategies
- `POST` /api/library — Save Strategy
- `POST` /api/library/compare — Compare Strategies
- `GET ` /api/library/presets — List Presets
- `POST` /api/library/presets/import — Import Preset
- `DELETE` /api/library/{sid} — Delete Strategy
- `GET ` /api/library/{sid} — Get Strategy
- `POST` /api/library/{sid}/record — Record Strategy

### `macro`

- `GET ` /api/macro/snapshot — Macro + sentiment gauges: FRED series + CNN Fear & Greed (cached, never 500).

### `memos`

- `GET ` /api/memos — List the caller's research memos (newest first) — the structured research-memo layer on top of plans/ideas (feature #5). Returns {memos: [{id, symbol, thesis, e
- `POST` /api/memos — Create or update a research memo (idempotent by memo_id). Payload: id (omitted to create a new one), symbol, thesis, evidence_trail (list of citations/sources),
- `GET ` /api/memos/research-health — Research-health dashboard (#5): total memos, counts by status, stale memos (not updated in >= 7 days), and incomplete (pending) memos.
- `GET ` /api/memos/{memo_id} — Get a single research memo by id; 404 JSON when missing or not visible.
- `POST` /api/memos/{memo_id}/status — Transition a memo's status to one of watch|research|active|dropped.

### `meta`

- `GET ` /api/meta — App metadata: version, data source, cache dir, universe/strategy counts. Returns {app, version, data_source, cache_dir, universe_size, strategies, freshness}.

### `metrics`

- `GET ` /api/metrics — Prometheus metrics (text format): uptime, module/plugin counts, request totals.

### `modules`

- `GET ` /api/modules — Return enabled backend modules so the frontend sidebar hides disabled workspaces.

### `montecarlo`

- `POST` /api/montecarlo — Bootstrap Monte Carlo on the strategy's daily returns. Body {n_sims, horizon_days, initial_capital, ...}; returns terminal and drawdown percentiles, mean/median

### `notify`

- `GET ` /api/notify/config — Current channel plus whether its credential is set (never the credential itself).
- `PUT ` /api/notify/config — Update notification settings. Body: `{channel, telegram_bot_token?, telegram_chat_id?, notify_webhook_url?, notify_ntfy_topic?}`.
- `POST` /api/notify/plan/{plan_id} — Send a plan as a notification with **Approve** buttons (plan P3-4).
- `GET ` /api/notify/telegram/chat — Find the chat id from the bot's recent updates (review: setup friction).
- `GET ` /api/notify/telegram/messages — The transport ledger: every inbound and outbound Telegram message (review: bot logging).
- `POST` /api/notify/telegram/poll — Run one Telegram `getUpdates` pass.
- `POST` /api/notify/telegram/webhook — Telegram callback endpoint for the Approve buttons (plan P3-4).
- `POST` /api/notify/test — Send a real test message through the configured channel.

### `options`

- `POST` /api/options/scenario — Options scenario P&L + payoff diagram (#41). Body: {spot, days_to_expiry, legs:[...], rate?}.
- `GET ` /api/options/{symbol}/analytics — IV analytics snapshot: put/call ratios, max pain, IV smile, ATM IV.
- `GET ` /api/options/{symbol}/chain — Call + put chain for one expiry.
- `GET ` /api/options/{symbol}/expiries — Available option expiry dates for a symbol.
- `GET ` /api/options/{symbol}/iv-rank — IV rank vs the symbol's own snapshot history (#58).
- `POST` /api/options/{symbol}/snapshot — Persist a daily IV snapshot for a symbol (#58) — the raw material for IV rank and term structure.
- `GET ` /api/options/{symbol}/term-structure — ATM IV term structure from the latest snapshot (#58).

### `other`

- `GET ` /metrics — Root Metrics

### `paper`

- `GET ` /api/paper — List paper-trading entries (strategy vs live comparison). Returns {entries: [{id, symbol, strategy, cash, qty, avg_cost, paper_equity, unrealized_pnl, drift_vs_
- `POST` /api/paper/sync — Re-sync every paper entry against the latest close / live quotes. Returns {entries} with refreshed paper_equity, unrealized_pnl and backtest drift for each trac
- `POST` /api/paper/track — Paper-trade a strategy (#67): track its intended position, fill signal changes at the close, mark against live quotes, compare vs the backtest.
- `DELETE` /api/paper/{pid} — Untrack (remove) a paper-trading entry; 404 if not found.

### `patterns`

- `GET ` /api/patterns/{symbol} — Pattern recognition (feature #12): swing highs/lows, support/resistance trendlines, head & shoulders, and flags per timeframe, plus cross-timeframe alignment si

### `plans`

- `GET ` /api/plans — List research plans (newest first) with idea counts and latest eval, capped via ``limit`` (default 50, hard ceiling 1000 — ops hardening sweep). Returns {plans:
- `POST` /api/plans — Create a standalone research plan (market report + trade ideas) — the "analyst writes it, app keeps it ready" deliverable.
- `GET ` /api/plans/calibration — Confidence calibration (#8): across all plans' simulated evaluations, measure whether the LLM's `confidence` (high/medium/low) actually predicts outcomes — hit 
- `POST` /api/plans/diff — Brief-diffing (#69): compare two plans and report what changed in the trade ideas and report. If only `a` is given, diff it against the newest.
- `POST` /api/plans/evaluate-history — Run the historical open→close evaluation for every past plan that lacks one.
- `DELETE` /api/plans/{pid} — Delete a saved research plan by id; 404 if not found or not yours.
- `GET ` /api/plans/{pid} — Full saved plan: market_report, trade_plan ideas and evaluations. Returns the whole plan document; 404 if the plan doesn't exist or belongs to another user.
- `GET ` /api/plans/{pid}/evidence — Per-idea evidence trail for a research plan (audit view, read-only): each idea's idea_id + the tool steps that support it (step_id, tool, source URL), plus thos
- `POST` /api/plans/{pid}/simulate — Hypothetical-execution backtest of a plan (the 'would this plan have made money?' check). For each idea: enter at the given date's OPEN, exit at that date's CLO
- `POST` /api/plans/{pid}/validate — Revalidate a saved plan's trade ideas against live prices + trend (the 'does yesterday's plan still make sense?' check). Each idea gets a status: OK / NEAR STOP
- `POST` /api/plans/{plan_id}/evaluate — Evaluate a plan's trade ideas vs realized history (decision-outcome loop).
- `GET ` /api/plans/{plan_id}/outcomes — Get evaluated outcomes for a plan's trade ideas (decision-outcome loop).

### `plugins`

- `GET ` /api/plugins — List installed extension plugins plus registry availability.
- `GET ` /api/plugins/mcp-tools — List read-only plugin tools explicitly opted into dynamic MCP export.
- `POST` /api/plugins/reload — Hot-reload every installed plugin through the ext loader.
- `POST` /api/plugins/sync — Pull plugin packages from the configured registry index.
- `GET ` /api/plugins/ui-nav — Return enabled plugins that expose declarative UI panels for the sidebar.
- `POST` /api/plugins/{slug}/commands/{command} — Invoke a read-only plugin command opted into MCP export (never allows mutating commands).
- `POST` /api/plugins/{slug}/disable — Disable a plugin and unload it from the live process.
- `POST` /api/plugins/{slug}/enable — Enable a plugin: remove it from .disabled.txt and (re)load it live.
- `GET ` /api/plugins/{slug}/routes — List dynamically mounted HTTP routes for an active plugin.
- `GET ` /api/plugins/{slug}/settings — Return a plugin's settings schema and current values (secrets masked).
- `PUT ` /api/plugins/{slug}/settings — Validate and update a plugin's settings (admin-only; secrets redacted in audit).
- `GET ` /api/plugins/{slug}/ui — Return the validated declarative UI specification for an active plugin.
- `POST` /api/plugins/{slug}/verify — Run the isolated subprocess verifier on an installed plugin and record its status.

### `portfolio`

- `GET ` /api/portfolio/allocation — Bucket allocation versus the policy bands, open risk, and manual core suggestions.
- `POST` /api/portfolio/backtest — Multi-symbol portfolio backtest with rebalancing.
- `POST` /api/portfolio/construction — Portfolio construction engine (#24): Markowitz max-Sharpe, risk-parity, inverse-vol and equal weight vectors from strategy/asset return series.
- `GET ` /api/portfolio/graduation — The paper → live graduation checklist (plan P4-3).
- `POST` /api/portfolio/import — Import an external broker's holdings as read-only ledger rows (the Questrade path).
- `PUT ` /api/portfolio/nav/cash-flows/{day} — Record reconciled net cash flows for the interval ending on an existing NAV snapshot.
- `GET ` /api/portfolio/policy — The portfolio policy (buckets, risk budget, cadence, instruments, execution mode).
- `PUT ` /api/portfolio/policy — Patch the portfolio policy. A partial body merges; bands are normalised if inverted.
- `GET ` /api/portfolio/positions — Ledger positions (the link between an idea, its orders and its fills).
- `POST` /api/portfolio/positions-mark — Mark-to-market a manual position book against live quotes (#27, #30).
- `PATCH` /api/portfolio/positions/{ledger_id} — Update a ledger row's metadata (bucket, thesis, invalidation, planned stop/target).
- `GET ` /api/portfolio/readiness — Could this instance actually trade today? (review #2 Q5-5)
- `GET ` /api/portfolio/scoreboard — Household and active-sleeve return versus the policy's benchmark (Q5-1).
- `GET ` /api/portfolio/setups — Realised per-setup scorecard from closed ledger rows (plan P5-1).
- `GET ` /api/portfolio/shadows — Ideas the desk proposed and that were never executed (review #2 Q5-2).
- `POST` /api/portfolio/shadows/evaluate — Mark open shadow ideas against cached bars (no network, no order).
- `POST` /api/portfolio/size — Preview the deterministic size + policy verdict for ONE idea (no order is sent).
- `GET ` /api/portfolio/stance — The current allocation stance (Offense/Neutral/Defense) and its targets (Q2-7).
- `POST` /api/portfolio/sync — Reconcile the ledger with the Alpaca account (read-only; nothing is ordered).
- `GET ` /api/portfolio/tax-report — Compute US FIFO/wash-sale or Canadian ACB/superficial-loss tax report from the ledger.
- `GET ` /api/portfolio/ticker-context/{symbol} — Review dated saved decisions and research memos for one ticker.
- `GET ` /api/portfolio/weekly-review — The deterministic Friday review (review #2 Q4-3): sections plus rendered markdown.

### `profile`

- `GET ` /api/profile/{symbol} — Static profile for a symbol: fundamentals (EPS, revenue, P/E…) + sector/classification.

### `prompts`

- `GET ` /api/prompts — Every prompt the app can send, with its active version and whether a human has edited it (``customized``). Version 0 is always the shipped built-in.
- `GET ` /api/prompts/bundle — The resolved active set and its combined hash.
- `GET ` /api/prompts/export — The whole active prompt set, for a publication appendix or a code review.
- `GET ` /api/prompts/{template_id} — One prompt: the shipped built-in, the active body, both hashes, the declared placeholders and the full version history.
- `POST` /api/prompts/{template_id} — Publish a new version of a prompt (and make it active by default).
- `POST` /api/prompts/{template_id}/activate — Switch which version is in force (``version: 0`` restores the built-in).
- `GET ` /api/prompts/{template_id}/diff — A line-level unified diff between two versions of one prompt.
- `POST` /api/prompts/{template_id}/preview — Render a candidate body **without publishing it**.
- `POST` /api/prompts/{template_id}/reset — Point the template back at the shipped built-in.
- `POST` /api/prompts/{template_id}/test-run — Run the **real pipeline** on a candidate body, against the mock provider.
- `DELETE` /api/prompts/{template_id}/versions — Drop every published version, returning the template to the shipped one.
- `GET ` /api/prompts/{template_id}/versions — Version history, newest first, with the immutable built-in last.
- `GET ` /api/prompts/{template_id}/versions/{version} — One version's body (version 0 is the shipped built-in).

### `quotes`

- `POST` /api/quotes — Live quote board (yfinance fast_info) for arbitrary symbols.

### `report`

- `GET ` /api/report/performance — Investor-style performance report (feature #16): headline returns, CAGR, benchmark vs SPY, trade stats, max drawdown, P&L attribution and a monthly returns tabl

### `retirement`

- `POST` /api/retirement — Retirement goal solver (#15): required return / DCA + bootstrap MC probability using the symbol's long-run return distribution.

### `risk`

- `GET ` /api/risk/correlation — Hedge-fund-style risk monitor (feature #21): correlation heatmap of open positions, net sector exposure, and single-name % concentration caps.
- `POST` /api/risk/precheck — Run the pre-trade risk gate for a proposed trade (#4).
- `GET ` /api/risk/stressbook — Stress-test the CURRENT open book (feature #22): run the built-in default scenarios (broad market -10%, SPY -5%, sector beta hit -8%, risk-off -15%, all stops g
- `POST` /api/risk/stressbook — Evaluate CUSTOM stress scenarios against the CURRENT open book (feature #22). Body ``{paper, scenarios: [...]}`` — each string is parsed best-effort (e.g. "SPY 

### `runs`

- `GET ` /api/runs — List Runs
- `POST` /api/runs — Save Run
- `DELETE` /api/runs/{run_id} — Delete Run
- `GET ` /api/runs/{run_id} — Get Run

### `scores`

- `GET ` /api/scores — AI Stock Score (Kavout-Kai-style composite, 1-99) for one or many symbols. Query: symbols (optional, comma-separated; default = cached universe). Returns {score

### `screener`

- `POST` /api/screener — Factor screen over cached symbols: momentum, trend, RSI, fundamentals. Body {symbols?, lookback}; returns {rows, count} with momentum (1m/3m/1y), volatility, 20

### `search`

- `GET ` /api/search — Global search across plans, experiments, memos, journal and runs.

### `shares`

- `GET ` /api/shares/{share_id} — Fetch a shared read-only research report by share id. Returns {id, ts, title, report, critique, provider}; 404 if not found.

### `shortlocate`

- `POST` /api/shortlocate — Short-locate & borrow check for a list of symbols (#26).
- `GET ` /api/shortlocate/{symbol} — Single-symbol short-locate convenience wrapper around POST /api/shortlocate.

### `skills`

- `GET ` /api/skills — List the skill library: slug, description, source, tags and whether it is enabled.
- `POST` /api/skills/refresh — Rescan both skill roots and reconcile the index (the file is the truth).
- `DELETE` /api/skills/{slug} — Remove a user skill by moving it to `.trash` — recoverable, never unlinked.
- `GET ` /api/skills/{slug} — One skill in full: frontmatter, procedure body, requirements, files, preflight.
- `POST` /api/skills/{slug} — Create or update a skill.
- `POST` /api/skills/{slug}/disable — Disable a skill without deleting it. A disabled skill cannot be activated.
- `POST` /api/skills/{slug}/enable — Enable a skill (including a builtin, whose override lives in the index).
- `GET ` /api/skills/{slug}/files/{path} — Read one bundled reference file (traversal-checked, 200 KB cap).
- `POST` /api/skills/{slug}/rollback — Write an old version back as the new current version (history stays append-only).
- `GET ` /api/skills/{slug}/versions — Version history, newest first (metadata only — bodies are fetched on rollback).

### `strategies`

- `GET ` /api/strategies — List all registered backtest strategies (built-ins + plugin-loaded). Returns {strategies: [...]} with name/params/metadata per strategy.
- `GET ` /api/strategies/plugins — Strategy plugin system (#47): list/load drop-in strategy files.
- `POST` /api/strategies/plugins — Generate a strategy plugin from a template (#47/#50).

### `strategy`

- `POST` /api/strategy/parse — Parse a plain-English strategy description into a machine-readable spec.
- `POST` /api/strategy/run — Parse a strategy description and run a backtest through the engine.

### `surveillance`

- `GET ` /api/surveillance — Behavioral surveillance (feature #25): deterministic rule-based report of trading-behavior leaks from the journal.

### `symbols`

- `GET ` /api/symbols — List symbols that are cached locally (ready to backtest).
- `POST` /api/symbols/resolve — Resolve Symbol

### `system`

- `GET ` /api/system/health — One-call status of the whole desk: uptime, data freshness, connectivity, paper/broker, scheduler.
- `GET ` /api/system/logs — Read the in-process log ring: the traceback behind a failed background run.

### `tca`

- `GET ` /api/tca/orders — Per-order Transaction Cost Analysis rows for recent filled orders.
- `GET ` /api/tca/overview — TCA overview: aggregate slippage across recent filled orders.

### `today`

- `GET ` /api/today — Everything the Today page needs: mode/halt, NAV, bucket allocation, position flags, the pace signal, and the newest desk plan.

### `universe`

- `GET ` /api/universe — The master symbol catalog, keyed by symbol.

### `unusual`

- `GET ` /api/unusual — Unusual activity / smart-money signals (feature #13) for watchlist or cached-universe symbols.

### `voice`

- `GET ` /api/voice/briefing — Voice briefing (#15): latest morning brief read aloud. Returns {ok, audio_url, format, brief_source, brief_date, note, text_preview}; ok=false with a note when 
- `GET ` /api/voice/briefing/audio — Serve the synthesized briefing audio file (MP3/WAV), or 404 with JSON detail when no audio exists yet.
- `GET ` /api/voice/briefing/refresh — Re-synthesize the latest morning brief to audio (#15). Returns the same payload as GET /api/voice/briefing (fresh synthesis each call).
- `POST` /api/voice/briefing/refresh — Re-synthesize the latest morning brief to audio (#15). Returns the same payload as GET /api/voice/briefing (fresh synthesis each call).

### `watchlists`

- `GET ` /api/watchlists — List the caller's watchlists plus shared/heritage ones. Returns {watchlists: [{name, symbols, color, created_at}]}. Never 500s.
- `POST` /api/watchlists — Create a watchlist. Body: {name: str, symbols?: [str], color?: str}. Returns the watchlist. Creating an existing name returns it unchanged. Never 500s.
- `DELETE` /api/watchlists/{name} — Delete a watchlist by name. Returns {deleted: bool}. Never 500s.
- `GET ` /api/watchlists/{name}/alerts — Evaluate AI triggers + scores for every symbol in a watchlist. Returns {name, symbols: [{symbol, price, score, alerts: [trigger...]}]}, where each alert is {tri
- `POST` /api/watchlists/{name}/rename — Rename a watchlist. Body: {new_name: str}. Returns the renamed watchlist. Never 500s.
- `POST` /api/watchlists/{name}/symbols — Add a symbol to a watchlist. Body: {symbol: str}. Returns the updated watchlist. Never 500s.
- `DELETE` /api/watchlists/{name}/symbols/{symbol} — Remove a symbol from a watchlist. Returns the updated watchlist. Never 500s.

## Endpoint reference

### `activity`

#### `GET` /api/activity

_Unified activity log — every persistent activity source aggregated into one chronological feed (newest first). Sources: research sessions (events + tool steps),_

Unified activity log — every persistent activity source aggregated into one
chronological feed (newest first). Sources: research sessions (events + tool
steps), connectivity probes, alert fired/created, experiments (agent+user),
journal trades, research plans, saved runs, live blotter orders, plus a
system generation marker. Each entry: {id, ts, category, type, level, title,
detail, meta, link}. Returns {entries, stats}. All entries are JSON-safe and
the call never 500s — each source is isolated.

Query parameters:
  - `limit` integer  default `500`

### `admin`

#### `GET` /api/admin/users

_Admin List Users_

Every account, admins first — powers the family-admin screen.


#### `POST` /api/admin/users

_Admin Create User_

Create a family-member account with an initial password to share.

Request body — `CreateUserRequest`:
  - `display_name` string default `` — Friendly name shown in the UI
  - `must_change_password` boolean default `True` — Require them to choose their own password at first login
  - `password` string **required** — Initial password; shared with them out of band
  - `role` string default `member` — 'member' for family, 'admin' for another administrator
  - `username` string **required** — Login name for the new family member account

#### `DELETE` /api/admin/users/{user_id}

_Admin Delete User_

Delete a member and end their sessions.

Path parameters: `user_id`

#### `PATCH` /api/admin/users/{user_id}

_Admin Update User_

Rename, re-role, or enable/disable a member.

Path parameters: `user_id`
Request body — `UpdateUserRequest`:
  - `disabled` boolean | null — Disable the account and end its sessions
  - `display_name` string | null — Friendly name shown in the UI
  - `role` string | null — 'member' or 'admin'

#### `POST` /api/admin/users/{user_id}/password

_Admin Reset Password_

Set a new password for a member (they can be asked to change it).

Path parameters: `user_id`
Request body — `ResetPasswordRequest`:
  - `must_change_password` boolean default `True` — Require them to choose their own password at next login
  - `password` string **required** — New password to set for the account

### `agent`

#### `POST` /api/agent/chat

_One conversational turn: returns the reply and the tool calls behind it._

One conversational turn: returns the reply and the tool calls behind it.

Creates a `kind="chat"` session when `session_id` is empty, so a conversation is auditable,
appears on the Research page and exports in a publication bundle like any other session.
The reply is a complete answer, not a report envelope.

Request body — `ChatTurnBody`:
  - `actor` string default ``
  - `max_tool_calls` integer | null
  - `message` string **required**
  - `read_only` boolean default `False`
  - `session_id` string default ``
  - `skills` array<string>
  - `title` string default ``

#### `POST` /api/agent/chat/stream

_One conversational turn, streamed as Server-Sent Events._

One conversational turn, streamed as Server-Sent Events.

Events: `turn`, `tool`, `tool_result`, `error`, `done` (see
`docs/2026-10-17-axiom-cli-and-mcp-design.md` §5.5). Token-level streaming is deliberately not
attempted here: providers differ in whether they can stream tool calls, and losing tool use to
gain partial text would be a bad trade. The status events are what make a terminal session feel
live; the reply arrives in `done`.

Request body — `ChatTurnBody`:
  - `actor` string default ``
  - `max_tool_calls` integer | null
  - `message` string **required**
  - `read_only` boolean default `False`
  - `session_id` string default ``
  - `skills` array<string>
  - `title` string default ``

#### `GET` /api/agent/chat/{sid}/history

_The conversation as the model has seen it, newest last._

Path parameters: `sid`

#### `GET` /api/agent/config

_Current research-agent config. Keys: provider, provider_label, api, base_url, model, temperature, max_rounds, hitl, *_api_key_set flags, default_models, alpaca__

Current research-agent config.
Keys: provider, provider_label, api, base_url, model, temperature,
max_rounds, hitl, *_api_key_set flags, default_models, alpaca_* settings.

**API keys are not returned by default.** ``include_key=true`` returns them, and
exists only so the Settings form can offer an explicit "reveal" — a credential
should not ride along on an ordinary page load, where a proxy log, a devtools
capture or a screenshot would pick it up. The form uses the ``*_api_key_set``
flags to show that a key is configured without ever holding its value. Revealing
the stored keys is an admin action.

Query parameters:
  - `include_key` boolean  default `False`

#### `PUT` /api/agent/config

_Update the agent config JSON (provider, model, keys) and persist it. Body uses config keys like provider, api_key, base_url, model, temperature, max_rounds, hit_

Update the agent config JSON (provider, model, keys) and persist it.
Body uses config keys like provider, api_key, base_url, model, temperature,
max_rounds, hitl and the optional news/Alpaca API keys; responds with the
same public config shape as GET /api/agent/config.

Admin-only: a config write can change the model endpoint (where prompts and tool
results are sent), the Alpaca keys, and the live-trading enable flag.

Request body: free-form JSON object

#### `POST` /api/agent/crypto-brief

_Create + run a DAILY CRYPTO BRIEF session: live TOP-N crypto market summary injected as context (breadth, BTC/ETH, movers), report ends with a structured ## TRA_

Create + run a DAILY CRYPTO BRIEF session: live TOP-N crypto market
summary injected as context (breadth, BTC/ETH, movers), report ends with a
structured ## TRADE PLAN block. Body overrides: {run, top (5..50),
symbols, schedule_enabled, schedule_hours}.

Request body: free-form JSON object

#### `POST` /api/agent/dag/plan

_Compile a research brief into a Plan-as-Contract DAG (P1-1)._

Compile a research brief into a Plan-as-Contract DAG (P1-1).

Body {title, objective, symbols?, strategies?, context?} compiles via the
planner LLM (mock provider yields the deterministic template chain); pass
{tasks: [...]} to submit an explicit contract instead (validated by the
schema gate, 400 on violation). Responds with the saved plan document
(status draft); 501 while AXIOM_DAG_ENABLED=0.

Request body: free-form JSON object

#### `GET` /api/agent/dag/runs/{run_id}

_Full DAG run record (status, per-layer task ids, artifacts, hashes, synthesis report, trade plan, evidence coverage); 404 if unknown; 501 while AXIOM_DAG_ENABLE_

Full DAG run record (status, per-layer task ids, artifacts, hashes,
synthesis report, trade plan, evidence coverage); 404 if unknown; 501
while AXIOM_DAG_ENABLED=0.

Path parameters: `run_id`

#### `GET` /api/agent/dag/runs/{run_id}/artifacts/{task_id}

_One task's artifact (P1-1): ?format=json (default, capped rows) or csv for dataframe artifacts. 404 on unknown run/task; 501 while disabled._

One task's artifact (P1-1): ?format=json (default, capped rows) or csv
for dataframe artifacts. 404 on unknown run/task; 501 while disabled.

Path parameters: `run_id`, `task_id`
Query parameters:
  - `format` string  default `json`

#### `GET` /api/agent/dag/runs/{run_id}/evidence

_Evidence for report synthesis (P1-1): per-idea coverage (which taskIds back each idea), the trade plan and the synthesis report. 404 on unknown run; 501 while A_

Evidence for report synthesis (P1-1): per-idea coverage (which taskIds
back each idea), the trade plan and the synthesis report. 404 on unknown
run; 501 while AXIOM_DAG_ENABLED=0.

Path parameters: `run_id`

#### `GET` /api/agent/dag/{plan_id}

_Full DAG plan document (contract tasks, status draft|approved, layers for the DAG view); 404 if unknown; 501 while AXIOM_DAG_ENABLED=0._

Full DAG plan document (contract tasks, status draft|approved, layers
for the DAG view); 404 if unknown; 501 while AXIOM_DAG_ENABLED=0.

Path parameters: `plan_id`

#### `PUT` /api/agent/dag/{plan_id}

_Edit a draft plan's contract (tool_args/checks per task): body {tasks: [...]} or {title?, tasks?}; revalidated by the schema gate (400 on violation, 400 once ap_

Edit a draft plan's contract (tool_args/checks per task): body {tasks:
[...]} or {title?, tasks?}; revalidated by the schema gate (400 on
violation, 400 once approved); 404 if unknown; 501 while disabled.

Path parameters: `plan_id`
Request body: free-form JSON object

#### `POST` /api/agent/dag/{plan_id}/approve

_Approve a draft DAG plan for execution (draft -> approved, idempotent); 404 if unknown; 501 while AXIOM_DAG_ENABLED=0._

Approve a draft DAG plan for execution (draft -> approved, idempotent);
404 if unknown; 501 while AXIOM_DAG_ENABLED=0.

Path parameters: `plan_id`

#### `POST` /api/agent/dag/{plan_id}/run

_Start a DAG plan run in the background (async like session runs)._

Start a DAG plan run in the background (async like session runs).

Creates the run record (status running) and executes layer by layer;
poll GET runs/{runId}. 400 unless the plan is approved, 404 if unknown,
409 if this plan is already running; 501 while AXIOM_DAG_ENABLED=0.

Path parameters: `plan_id`

#### `POST` /api/agent/desk-run

_Run the DAILY DESK RUN: exit verdicts + 0-3 new ideas from the deterministic funnel._

Run the DAILY DESK RUN: exit verdicts + 0-3 new ideas from the deterministic funnel.

This is the swing-trading deliverable (plan P2-4). Unlike the morning brief it is handed
the owner's policy, the ledger book, the monitor's flags and a bounded candidate list, and
it is explicitly allowed to return no ideas. Body: `{run?, watchlist?, owner_user?}`.

Owner-scoped: a member's desk run reads their policy and book, not the admin's. The
scheduler calls this handler as a plain function (no HTTP request), so `request` is optional
and the job's owner travels in `payload["owner_user"]`.

Request body: free-form JSON object

#### `POST` /api/agent/eval

_Start a decision-level evaluation over a ticker x date grid._

Start a decision-level evaluation over a ticker x date grid.

Runs the debate prompts on a compact, dated evidence pack for each cell, enters at the
first close after the decision date, and scores alpha against the symbol's regional
benchmark. Returns immediately; poll `GET /api/agent/eval/runs/{run_id}`.

This is what makes a prompt change measurable: edit the prompt, rerun the grid, compare
the hit rate and average alpha over the same cells.

Request body — `AgentEvalRequest`:
  - `benchmark` string default ``
  - `end` string **required**
  - `every_days` integer default `7`
  - `horizon_days` integer default `5`
  - `label` string default ``
  - `rounds` integer default `1`
  - `start` string **required**
  - `symbols` array<string>

#### `GET` /api/agent/eval/compare

_Compare two visible saved grids on matching decisions, evidence and scored outcomes._

Query parameters:
  - `baseline` string required
  - `candidate` string required

#### `GET` /api/agent/eval/runs

_Recent evaluation grids, newest first, with their summaries._

Query parameters:
  - `limit` integer  default `20`

#### `GET` /api/agent/eval/runs/{run_id}

_One evaluation grid: its config, summary and every cell with its score._

Path parameters: `run_id`

#### `POST` /api/agent/eval/runs/{run_id}/settle

_Score pending saved decisions with completed bars from the local cache._

Path parameters: `run_id`

#### `POST` /api/agent/evening-brief

_Create + run an evening market-close brief session ('The Closing Tape')._

Request body: free-form JSON object

#### `GET` /api/agent/learnings

_Knowledge base (#25, P0-1): list persistent agent learnings. Supports kind/tag/owner filters._

Knowledge base (#25, P0-1): list persistent agent learnings. Supports kind/tag/owner filters.

`owner` filters provenance (teach/remember/legacy); the memory partition
(P1-4) comes from the caller's session and is applied separately.

Query parameters:
  - `symbols` string  default ``
  - `strategies` string  default ``
  - `kind` string
  - `tag` string
  - `owner` string
  - `limit` integer  default `50`

#### `POST` /api/agent/learnings

_Add a learning to the knowledge base (#25)._

Request body: free-form JSON object

#### `POST` /api/agent/learnings/teach

_Teach button lane (P0-1): human-initiated correction as a tagged learning._

Request body: free-form JSON object

#### `DELETE` /api/agent/learnings/{lid}

_Delete a knowledge-base learning by id; 404 if not found._

Delete a knowledge-base learning by id; 404 if not found.

With auth on this is guarded by the memory partition (P1-4): a caller may only
delete a record in their own bucket unless they are an admin, so one member
cannot remove another's learning (or the shared heritage) -- 403 when refused.

Path parameters: `lid`

#### `POST` /api/agent/learnings/{lid}/promote

_Promote a learning into the shared `global` bucket (P1-4)._

Promote a learning into the shared `global` bucket (P1-4).

Body `{reason?}`. A caller may promote a record they own, a shared one, or
any record when they are an admin; with auth off anyone may (local curation).
Responds `{ok, id, owner: "global"}`; 404 when the id does not exist, 403 when
the guard refuses. This is the counterpart of partitioning a record on the way
in -- without it a bucket would be a one-way door.

Path parameters: `lid`
Request body: free-form JSON object

#### `GET` /api/agent/market-context

_Pre-open market snapshot for morning briefs (#42)._


#### `GET` /api/agent/models

_List models available for a provider (for the Panel page's model picker and the Settings page's model list). Local servers are probed keyless; providers without_

List models available for a provider (for the Panel page's model
picker and the Settings page's model list). Local servers are probed
keyless; providers without a listable catalog yield [].

Query parameters:
  - `provider` string  default `lmstudio`
  - `base_url` string  default ``

#### `POST` /api/agent/models

_List models for a provider using the caller's API key (for the Settings page's model picker). Body {provider, base_url?, api_key?}; the key travels in the POST _

List models for a provider using the caller's API key (for the
Settings page's model picker). Body {provider, base_url?, api_key?};
the key travels in the POST body (never a query string) and is not
stored. Responds {provider, base_url, models: [ids]}.

Request body: free-form JSON object

#### `POST` /api/agent/morning-brief

_Create + run a morning brief session (#42): market context injected, report ends with a structured ## TRADE PLAN block (#43)._

Create + run a morning brief session (#42): market context injected,
report ends with a structured ## TRADE PLAN block (#43).

Request body: free-form JSON object

#### `POST` /api/agent/panel

_Multi-model consensus & bull/bear debate (#4): run the same brief on 2+ models in parallel (any mix of local/cloud), then synthesize._

Multi-model consensus & bull/bear debate (#4): run the same brief on 2+
models in parallel (any mix of local/cloud), then synthesize.

payload: {title, objective, symbols, strategies, context,
          panel: {mode: consensus|debate|auto,
                  max_rounds,
                  members: [{provider, model, base_url?, api_key?, role?, label?, temperature?}],
                  moderator?: {mode: auto|member|separate|none, ...}},
          run: bool}

Request body: free-form JSON object

#### `GET` /api/agent/panels

_List saved multi-model panel presets (API keys redacted). Returns {panels: [{name, mode, max_rounds, members, moderator}]}._

List saved multi-model panel presets (API keys redacted).
Returns {panels: [{name, mode, max_rounds, members, moderator}]}.


#### `POST` /api/agent/panels

_Save (create or replace) a panel preset by name. Body {name, mode, max_rounds, members: [{provider, role, model, ...}], moderator}; responds with the saved entr_

Save (create or replace) a panel preset by name.
Body {name, mode, max_rounds, members: [{provider, role, model, ...}],
moderator}; responds with the saved entry (keys redacted).

Request body: free-form JSON object

#### `DELETE` /api/agent/panels/{name}

_Delete a saved panel preset by name; 404 if it doesn't exist._

Path parameters: `name`

#### `POST` /api/agent/parse-brief

_One-line brief parsing (#23): NL request -> structured brief via LLM._

Request body: free-form JSON object

#### `POST` /api/agent/portfolio-review

_Run (or schedule) the DAILY PORTFOLIO REVIEW agent._

Run (or schedule) the DAILY PORTFOLIO REVIEW agent.

Reviews the last few days of research against the current PAPER portfolio
and decides what to keep, close, buy or trim — ending in a ## TRADE PLAN
that can be executed on paper. Optionally schedules itself to re-run daily.

Request body: free-form JSON object

#### `GET` /api/agent/providers

_List supported LLM providers and their presets. Returns {providers: {name: {label, api, base_url, model, env_key}}}._

List supported LLM providers and their presets.
Returns {providers: {name: {label, api, base_url, model, env_key}}}.


#### `GET` /api/agent/rag

_Semantic RAG (#51): retrieve relevant memory (knowledge + journal + past sessions) for a query — char n-gram similarity, no external deps._

Semantic RAG (#51): retrieve relevant memory (knowledge + journal +
past sessions) for a query — char n-gram similarity, no external deps.

Teach-aware ranking (P0-2): `kind:teach` entries with symbol overlap
(or context/benchmark tags) outrank legacy peers; injection is capped at
800 chars. Pass `explain=1` for scored rows `{hits:[{text, source,
score, why}]}` (verifier triage); the default `{query, results}`
shape is unchanged. `mode` (P1-3: auto|trigram|hybrid, default
`AXIOM_RAG_MODE`) selects the ranking tier; hybrid blends
0.60*embedding + 0.30*trigram + 0.10*recency with the same boosts.

Query parameters:
  - `q` string  default ``
  - `symbols` string  default ``
  - `strategies` string  default ``
  - `top_k` integer  default `8`
  - `explain` integer  default `0`
  - `mode` string  default ``

#### `GET` /api/agent/rag/search

_Leased web-search proxy (P1-3): Tavily → Exa → local keyless fallback._

Leased web-search proxy (P1-3): Tavily → Exa → local keyless fallback.

No key required; absence of keys is not an error — the local
`news.web_search` path serves keyless and the endpoint never 500s.
Returns `{query, results:[{title, url, snippet, provider}]}`.

Query parameters:
  - `q` string  default ``
  - `symbols` string  default ``
  - `top_k` integer  default `8`

#### `POST` /api/agent/rag/vault

_Leased web-search proxy (P1-3, POST form): same providers as `GET /api/agent/rag/search`. Body `{query, top_k=8, symbols=[]}`. No key required; never 500s._

Leased web-search proxy (P1-3, POST form): same providers as
`GET /api/agent/rag/search`. Body `{query, top_k=8, symbols=[]}`.
No key required; never 500s.

Request body: free-form JSON object

#### `GET` /api/agent/sessions

_List research sessions (newest first) as summaries, capped via `limit` (hard ceiling 1000 — ops hardening sweep). Each: {id, status, title, objective, symbols, _

List research sessions (newest first) as summaries, capped via
`limit` (hard ceiling 1000 — ops hardening sweep).
Each: {id, status, title, objective, symbols, strategies, runs,
report_preview, plan_id, schedule, provider, kind, last_error,
last_error_at, active_skills}.

`status` and `kind` filter in SQL and accept a comma-separated set
(`?status=error,failed`, `?kind=morning,weekly`). "Show me the morning briefs
that failed" used to require opening every session to read its error event.

Scoped to the caller's memory partition (P1-4): their own sessions plus the
shared and pre-partition ones. Anonymous or auth-off callers see everything.
Every session written before partitioning reads as `legacy`, so this has no
visible effect until records are actually given a bucket.

Query parameters:
  - `limit` integer  default `200`
  - `status` string  default ``
  - `kind` string  default ``

#### `POST` /api/agent/sessions

_Create a research session with an optional date or zoned `news_as_of` cutoff._

Request body: free-form JSON object

#### `DELETE` /api/agent/sessions/{sid}

_Delete a research session by id; 404 if not found._

Delete a research session by id; 404 if not found.

Owner-scoped: a member may delete their own session, not another member's. Shared/heritage
sessions need an admin, the same `can_manage` policy the knowledge store uses.

Path parameters: `sid`

#### `GET` /api/agent/sessions/{sid}

_Full session document (brief, report, events, steps, tool_calls, provenance, replay, critique, pending gates, trade_plan) with api_key values redacted. tool_cal_

Full session document (brief, report, events, steps, tool_calls,
provenance, replay, critique, pending gates, trade_plan) with api_key
values redacted. tool_calls/provenance (#24) pin every report number to a
captured tool call.

Path parameters: `sid`

#### `POST` /api/agent/sessions/{sid}/approve

_Resolve a pending action: a HITL tool gate (#21) or a self-configuration proposal._

Resolve a pending action: a HITL tool gate (#21) or a self-configuration proposal.

A HITL gate releases the blocked tool call (the runner is polling for the verdict). A
**proposal** (P3) is different: the change was never attempted, so approval *applies*
it here — settings and plugin code wait for a human, while skills and jobs never enter
this path at all. `config_set` additionally requires an admin, because it changes the
instance rather than the session.

Path parameters: `sid`
Request body — `AgentApprovalRequest`:
  - `action` string **required** — 'approve' or 'reject'

#### `GET` /api/agent/sessions/{sid}/diagnose

_Why did this run fail? The same payload as the `diagnose_run` tool._

Why did this run fail? The same payload as the `diagnose_run` tool.

The tool existed and the Research page showed a red status with no explanation; this is
the endpoint behind the page's Diagnose button.

Path parameters: `sid`

#### `GET` /api/agent/sessions/{sid}/evidence

_Evidence trail for a research session (audit view, read-only): every tool step with its stable step_id, truncated args/result summaries and the source URLs it u_

Evidence trail for a research session (audit view, read-only): every
tool step with its stable step_id, truncated args/result summaries and the
source URLs it used; plus each trade-plan idea's idea_id and the steps that
support it. Also returns structured coverage {trailed, missing, coverage_pct}
and check pass|warn computed from trade_plan + evidence trails + inline refs.
Old sessions without stamped ids get them derived from position; 404 if the
session doesn't exist.

Path parameters: `sid`

#### `POST` /api/agent/sessions/{sid}/lint

_Tool-grounded claim linter (#73): verify the session report's numbers against the tool results it actually observed._

Tool-grounded claim linter (#73): verify the session report's numbers
against the tool results it actually observed.

Path parameters: `sid`

#### `POST` /api/agent/sessions/{sid}/resume

_Resume an interrupted (or failed) run, with its existing history._

Resume an interrupted (or failed) run, with its existing history.

A run whose process died is `interrupted` after boot (P5) rather than a phantom
`running`. Resuming restarts the agent on the same session: the ledger already holds
the conversation, so it continues rather than begins. Only a stopped run can resume —
a live one answers 409, which is what stops a double-spend.

Path parameters: `sid`

#### `POST` /api/agent/sessions/{sid}/run

_Start (or restart) a research session run in the background. Returns the session summary; 409 if the session is already running._

Start (or restart) a research session run in the background.
Returns the session summary; 409 if the session is already running.

Path parameters: `sid`

#### `POST` /api/agent/sessions/{sid}/share

_Create a shareable read-only link for a finished session (#32)._

Path parameters: `sid`

#### `GET` /api/agent/sessions/{sid}/trajectory

_The run's trajectory: every step, joined to the tokens and cost of its round._

The run's trajectory: every step, joined to the tokens and cost of its round.

The ledger records each LLM call with its `round` and token/cost totals; the runner
stamps each step with the round that requested it. Joining them on that key answers
"where did this run spend its money and time" without a new table or an estimate.

Path parameters: `sid`

#### `POST` /api/agent/stock-research

_Create + run a focused stock/event research session (kind `stock`)._

Create + run a focused stock/event research session (kind `stock`).

Body `{symbol, question?, run?}`. The handler pre-fetches the live quote, today's technicals
(including the labelled partial bar), company news and the earnings calendar, then hands the
model the full evidence protocol. The report appears on Research and a 0-1 idea plan can be
published to Plans. The scheduler can call this as a plain function (no request).

Request body: free-form JSON object

#### `POST` /api/agent/weekly-brief

_Weekly research brief (added overnight): market recap + this week's outlook + 1-3 trades. Same pipeline as the morning brief but framed weekly._

Weekly research brief (added overnight): market recap + this week's
outlook + 1-3 trades. Same pipeline as the morning brief but framed weekly.

Request body: free-form JSON object

### `alerts`

#### `GET` /api/alerts

_Intraday alerts (#46): list + event log (both capped via ``limit``; newest entries kept) + configured webhooks (#68)._

Intraday alerts (#46): list + event log (both capped via ``limit``;
newest entries kept) + configured webhooks (#68).

Query parameters:
  - `limit` integer  default `200`

#### `POST` /api/alerts

_Create an intraday price alert; returns the stored alert document. Body {symbol, condition, value, label?, one_shot?} with condition one of price_above|price_be_

Create an intraday price alert; returns the stored alert document.
Body {symbol, condition, value, label?, one_shot?} with condition one of
price_above|price_below|pct_above|pct_below; response includes the alert's
id, enabled flag and created_at.

Request body: free-form JSON object

#### `POST` /api/alerts/check

_Force an alert check now._


#### `DELETE` /api/alerts/webhooks

_Remove a configured alert webhook by URL; 404 if not found._

Query parameters:
  - `url` string required

#### `POST` /api/alerts/webhooks

_Add a webhook (generic or Discord URL) for fired-alert notifications (#68)._

Request body: free-form JSON object

#### `DELETE` /api/alerts/{aid}

_Delete an alert by id; 404 if not found._

Path parameters: `aid`

### `alpaca`

#### `GET` /api/alpaca/account

_Alpaca account summary for the paper or live account. Keys: account_number, status, currency, equity, cash, portfolio_value, long/short_market_value, buying_pow_

Alpaca account summary for the paper or live account.
Keys: account_number, status, currency, equity, cash, portfolio_value,
long/short_market_value, buying_power, maintenance_margin, last_equity.

Query parameters:
  - `paper` boolean | null

#### `POST` /api/alpaca/buy-morning-brief

_Buy the latest morning brief's trade ideas on the PAPER account._

Buy the latest morning brief's trade ideas on the PAPER account.

User-initiated: finds the newest morning brief with trade ideas (or the
given plan_id), converts them to orders, and places them on paper. With
``skip_existing`` (default) symbols already held in the same direction are
skipped to avoid doubling up on re-runs. ``dry_run=true`` previews first.

Request body: free-form JSON object

#### `GET` /api/alpaca/clock

_Alpaca market clock: open flag plus next open/close timestamps._

Query parameters:
  - `paper` boolean | null

#### `POST` /api/alpaca/close-all

_Close every open tradable ledger row in this account mode through the OMS._

Close every open tradable ledger row in this account mode through the OMS.

Deliberately not `client.close_all()`: that bypasses the ledger, cancels no protective legs
first, and would close an imported external holding that is meant to be manual.

Query parameters:
  - `paper` boolean | null

#### `GET` /api/alpaca/config

_Alpaca config flags from agent settings (never the raw keys)._

Alpaca config flags from agent settings (never the raw keys).

Returns per-mode `*_set` flags because paper and live use different credentials (P4-1):
`{paper, auto_execute, live_enabled, api_key_set, secret_key_set, paper_key_set,
paper_secret_set, live_key_set, live_secret_set}`. `api_key_set` stays as the paper alias it
has always meant.


#### `PUT` /api/alpaca/config

_Update Alpaca credentials and mode flags in agent config._

Update Alpaca credentials and mode flags in agent config.

Body `{paper_api_key?, paper_secret_key?, live_api_key?, live_secret_key?, paper?,
auto_execute?, live_enabled?, clear_keys?}`. The legacy `api_key`/`secret_key` names map to
the **paper** pair. An empty or absent key keeps the stored value (the settings form blanks
its inputs after a save, and a following toggle used to send "" with it, which
`_stored_or_cleared` reads as "clear", section 2.9). `clear_keys` may be true (both), "paper"
or "live".

Admin-only: this is where the live-trading flag and both credential pairs are set.

Request body: free-form JSON object

#### `POST` /api/alpaca/execute-plan

_Turn a plan's / panel's trade ideas into Alpaca orders and place them._

Turn a plan's / panel's trade ideas into Alpaca orders and place them.

Every idea goes through the execution service (`app.execution.oms`): sized from the risk
budget, gated on the portfolio policy, idempotent, ledgered before sending. ``dry_run=true``
returns the same computed orders without sending anything.

Query parameters:
  - `paper` boolean | null
Request body: free-form JSON object

#### `GET` /api/alpaca/orders

_Alpaca orders filtered by status, limit and optional symbol. Returns {orders: [{id, symbol, qty, filled_qty, side, type, order_class, limit_price, stop_price, s_

Alpaca orders filtered by status, limit and optional symbol.
Returns {orders: [{id, symbol, qty, filled_qty, side, type, order_class,
limit_price, stop_price, status, time_in_force, filled_avg_price, timestamps}]}.

Query parameters:
  - `status` string  default `all`
  - `limit` integer  default `50`
  - `symbol` string  default ``
  - `paper` boolean | null

#### `POST` /api/alpaca/orders

_Open a long position through the OMS (paper by default)._

Open a long position through the OMS (paper by default).

This route used to call `client.place_order` directly from the portfolio page — a second
order path with no risk budget, no policy gate, no ledger row and no idempotency key. It now
maps the ticket onto an idea and delegates to `oms.submit`, so the sizing shown on Today is
the sizing that is sent. Exits need a ledger id: use `/api/execution/close|trim`.

Query parameters:
  - `paper` boolean | null
Request body: free-form JSON object

#### `DELETE` /api/alpaca/orders/{order_id}

_Cancel an open entry order by id; returns {ok, order_id}._

Cancel an open entry order by id; returns {ok, order_id}.

Cancelling a protective SELL leg from this generic endpoint would leave the position naked
(and an OCO sibling may be cancelled with it). Stops are removed by closing/trimming through
the OMS, which re-arms or closes deliberately.

Path parameters: `order_id`
Query parameters:
  - `paper` boolean | null

#### `GET` /api/alpaca/orders/{order_id}

_Api Alpaca Order Get_

Path parameters: `order_id`
Query parameters:
  - `paper` boolean | null

#### `PATCH` /api/alpaca/orders/{order_id}

_Replace an open order's parameters (e.g. raise a resting limit price to the current market so it fills). Only the provided fields are updated._

Replace an open order's parameters (e.g. raise a resting limit price to
the current market so it fills). Only the provided fields are updated.

A stop_price change is refused here: moving a protective stop is `oms.modify_stop`, which
enforces tighten-only and the risk budget.

Path parameters: `order_id`
Query parameters:
  - `paper` boolean | null
Request body: free-form JSON object

#### `GET` /api/alpaca/portfolio-history

_Portfolio equity history from Alpaca for a period/timeframe. Returns {period, timeframe, points: [{t, equity}], profit_loss, base_value}._

Portfolio equity history from Alpaca for a period/timeframe.
Returns {period, timeframe, points: [{t, equity}], profit_loss, base_value}.

Query parameters:
  - `period` string  default `1M`
  - `timeframe` string  default `1D`
  - `paper` boolean | null

#### `GET` /api/alpaca/positions

_Open Alpaca positions with live mark and P&L. Returns {positions: [{symbol, qty, avg_entry_price, current_price, market_value, unrealized_pl, unrealized_plpc, d_

Open Alpaca positions with live mark and P&L.
Returns {positions: [{symbol, qty, avg_entry_price, current_price,
market_value, unrealized_pl, unrealized_plpc, day_pnl, cost_basis, side}]}.

Query parameters:
  - `paper` boolean | null

#### `DELETE` /api/alpaca/positions/{symbol}

_Close one ledger position by symbol through the OMS; returns its close result._

Close one ledger position by symbol through the OMS; returns its close result.

`DELETE /v2/positions/{symbol}` liquidates every share of the symbol, including a second
ledger row that happens to hold the same ticker. The OMS sells exactly the row's quantity
after cancelling and (on failure) restoring its protective legs.

Path parameters: `symbol`
Query parameters:
  - `paper` boolean | null

#### `GET` /api/alpaca/quote/{symbol}

_Live bid/ask/last for a symbol (Alpaca data API, IEX real-time)._

Live bid/ask/last for a symbol (Alpaca data API, IEX real-time).

Falls back to the yfinance quote (last price only) if the data API is
unreachable or the plan doesn't include it.

Path parameters: `symbol`
Query parameters:
  - `paper` boolean | null

#### `GET` /api/alpaca/status

_Alpaca connectivity probe: config state plus account and market clock. `paper` overrides the configured mode. Keys: configured, paper, base_url, account, clock _

Alpaca connectivity probe: config state plus account and market clock.
`paper` overrides the configured mode. Keys: configured, paper, base_url,
account, clock — or error when the configured account is unreachable.

Query parameters:
  - `paper` boolean | null

### `attribution`

#### `GET` /api/attribution

_P&L attribution over actual trade/journal history: realized P&L broken down by symbol, strategy, plan, and sector, plus a plan-vs-ad-hoc split. Returns {by_symb_

P&L attribution over actual trade/journal history: realized P&L broken
down by symbol, strategy, plan, and sector, plus a plan-vs-ad-hoc split.
Returns {by_symbol, by_plan, by_strategy, by_sector, plan_vs_adhoc,
totals, generated_at}. Never 500s — returns an empty structure when there
is no data.

Query parameters:
  - `days` integer  default `30`

### `audit`

#### `GET` /api/audit/calls

_List LLM calls, newest first, with filters (session, pass, provider, model, prompt, success, free-text, time window, minimum tokens)._

List LLM calls, newest first, with filters (session, pass, provider, model,
prompt, success, free-text, time window, minimum tokens).

Deliberately returns **metadata only** — never a request or response body — so
a filtered list over a year of research stays cheap. Fetch one call by id for
the bodies.

Query parameters:
  - `session_id` string  default ``
  - `role` string  default ``
  - `provider` string  default ``
  - `model` string  default ``
  - `prompt_id` string  default ``
  - `ok` boolean | null
  - `q` string  default ``
  - `since` string  default ``
  - `until` string  default ``
  - `days` integer | null
  - `min_tokens` integer | null
  - `limit` integer  default `100`
  - `offset` integer  default `0`

#### `GET` /api/audit/calls/{call_id}

_One LLM call in full: the exact redacted request that was sent and the response that came back, plus usage, cost, latency and prompt identity._

One LLM call in full: the exact redacted request that was sent and the
response that came back, plus usage, cost, latency and prompt identity.

Path parameters: `call_id`
Query parameters:
  - `body` boolean  default `True` — include request/response

#### `GET` /api/audit/calls/{call_id}/raw

_The stored request and response bodies as plain text._

The stored request and response bodies as plain text.

A separate endpoint because the useful action here is copy/paste or a diff
against another call — which JSON escaping makes harder, not easier.

Path parameters: `call_id`

#### `GET` /api/audit/config

_The audit settings actually in force, plus row counts and the time span — everything the Settings page needs to explain what is being recorded._

The audit settings actually in force, plus row counts and the time span —
everything the Settings page needs to explain what is being recorded.


#### `PUT` /api/audit/config

_Persist the mutable audit settings (retention, body capture, mirror)._

Persist the mutable audit settings (retention, body capture, mirror).

Environment variables still win at read time — this writes the stored default
a deployment without those vars will use, which is what a UI toggle means.
Admin-only: turning body capture off is a change to the evidence record.

Request body: free-form JSON object

#### `GET` /api/audit/decisions

_The decision ledger: every trade decision with its reason, the evidence behind it, the LLM call that produced it and (later) its realized outcome._

The decision ledger: every trade decision with its reason, the evidence
behind it, the LLM call that produced it and (later) its realized outcome.

Query parameters:
  - `session_id` string  default ``
  - `plan_id` string  default ``
  - `subject` string  default ``
  - `kind` string  default ``
  - `outcome` string  default ``
  - `actor` string  default ``
  - `since` string  default ``
  - `until` string  default ``
  - `days` integer | null
  - `limit` integer  default `200`
  - `offset` integer  default `0`

#### `GET` /api/audit/decisions/{decision_id}

_One decision, with the calls and tool steps that support it resolved._

Path parameters: `decision_id`

#### `POST` /api/audit/export

_Build a publication audit bundle: one self-describing, hash-verified zip._

Build a publication audit bundle: one self-describing, hash-verified zip.

This is the artifact a reviewer or a journal gets. It contains the report, every
LLM call with its exact redacted request and response, every outbound API call,
the decision rows, the tool steps, the prompt versions **actually used** with
their bodies, a config snapshot, a `manifest.json` with a SHA-256 per file, and
a `README.md` written for someone who has never seen Axiom.

Request body: ``{scope?: session|plan|range|all, scope_id?, since?, until?,
days?, include_bodies?(default true)}``. Admin-only: a bundle is the full evidence pack.

Request body: free-form JSON object

#### `GET` /api/audit/exports

_Every bundle built, newest first. A row outlives its file on purpose: "a bundle was built and handed over" is part of the audit record. Admin-only._

Every bundle built, newest first. A row outlives its file on purpose: "a
bundle was built and handed over" is part of the audit record. Admin-only.

Query parameters:
  - `limit` integer  default `100`

#### `DELETE` /api/audit/exports/{export_id}

_Delete a bundle file (the provenance row stays). Admin-only._

Path parameters: `export_id`

#### `GET` /api/audit/exports/{export_id}/download

_Download a bundle, verified against the hash recorded when it was built. Admin-only._

Path parameters: `export_id`

#### `GET` /api/audit/http

_Every outbound API call Axiom made (news, sentiment, search, crypto, macro, broker, webhook): provider, kind, URL, status, bytes and latency._

Every outbound API call Axiom made (news, sentiment, search, crypto, macro,
broker, webhook): provider, kind, URL, status, bytes and latency.

Query parameters:
  - `session_id` string  default ``
  - `provider` string  default ``
  - `kind` string  default ``
  - `method` string  default ``
  - `ok` boolean | null
  - `q` string  default ``
  - `since` string  default ``
  - `until` string  default ``
  - `days` integer | null
  - `limit` integer  default `100`
  - `offset` integer  default `0`

#### `GET` /api/audit/http/{row_id}

_One outbound call in full (URL, request body, response preview, error)._

Path parameters: `row_id`

#### `GET` /api/audit/models

_Which models actually ran, with their call/token/cost totals._

Which models actually ran, with their call/token/cost totals.

A thin projection of `/audit/stats` because "what did this cost me, per
model" is the question asked most often and deserves a stable shape.

Query parameters:
  - `since` string  default ``
  - `until` string  default ``
  - `days` integer | null

#### `POST` /api/audit/purge

_Delete ledger rows older than a cutoff._

Delete ledger rows older than a cutoff.

``before`` (epoch or ISO) or ``days`` is required — there is deliberately no
"purge everything" shortcut, because the ledger is the record of what the desk
did and losing it silently is the failure this feature exists to prevent.
``scope`` limits the sweep to one table (default: all). Admin-only.

Request body: free-form JSON object

#### `GET` /api/audit/sessions/{sid}/calls

_Every LLM call this session made, with its own token/cost roll-up._

Path parameters: `sid`
Query parameters:
  - `limit` integer  default `500`

#### `GET` /api/audit/sessions/{sid}/conversation

_The session as a chat-shaped thread for the Research console._

The session as a chat-shaped thread for the Research console.

Built from the ledger (authoritative, untruncated) with the session's tool
steps and decisions woven in at their real timestamps, so the reader sees the
actual sequence: system prompt → user turn → model tool call → tool result →
decision. Falls back to the session's legacy `replay` when no ledger rows exist
(a session that ran before the audit feature, or with auditing disabled), so the
console is never empty for an old session.

Path parameters: `sid`
Query parameters:
  - `limit` integer  default `500`

#### `GET` /api/audit/sessions/{sid}/cost

_Tokens and cost for one session, split by model and by pass (brief, critic, debate personas, risk triad, moderator, …)._

Tokens and cost for one session, split by model and by pass (brief, critic,
debate personas, risk triad, moderator, …).

Path parameters: `sid`

#### `GET` /api/audit/sessions/{sid}/decisions

_The decision rows one session produced._

Path parameters: `sid`
Query parameters:
  - `limit` integer  default `200`

#### `POST` /api/audit/sessions/{sid}/decisions/backfill

_Reconstruct decision rows for a session that predates the ledger._

Reconstruct decision rows for a session that predates the ledger.

Sessions run before feature #94 have a ``trade_plan`` on the session document but
no decision rows. This converts one on demand, stamped ``actor="backfill"`` so a
reconstruction is never mistaken for a contemporaneous record.

Path parameters: `sid`

#### `GET` /api/audit/stats

_Aggregate the ledger: calls, tokens, cost, latency percentiles and error rate, broken down by provider / model / pass, plus the outbound-HTTP and decision roll-_

Aggregate the ledger: calls, tokens, cost, latency percentiles and error
rate, broken down by provider / model / pass, plus the outbound-HTTP and
decision roll-ups. Scoped by `since`/`until` (ISO or epoch) or `days`.

Query parameters:
  - `since` string  default ``
  - `until` string  default ``
  - `days` integer | null

#### `GET` /api/audit/timeline

_The unified harness for one session: LLM calls, decisions and outbound API calls merged into one time-ordered array of typed entries._

The unified harness for one session: LLM calls, decisions and outbound API
calls merged into one time-ordered array of typed entries.

This is the console's data source — building it server-side means the UI never
has to join four lists and guess at ordering.

Query parameters:
  - `session_id` string required
  - `limit` integer  default `2000`

### `auth`

#### `POST` /api/auth/login

_Auth Login_

Verify credentials against the SQLite user store; sets an HttpOnly cookie.

Verifies the password even when the identity is locked: a correct password is
allowed through and clears the counters. Locking before verification let an
unauthenticated caller who knows only the admin's username keep the real owner
out indefinitely. A wrong password on a locked identity still gets HTTP 429.
Active only when auth is enabled.

Request body — `LoginRequest`:
  - `password` string **required** — Account password
  - `username` string **required** — Account username (see python -m app.core.create_user)

#### `POST` /api/auth/logout

_Auth Logout_

Revoke the presented session server-side and clear the cookie.


#### `GET` /api/auth/me

_Auth Me_

Auth state probe: always 200 so the SPA can decide which screen to render.


#### `POST` /api/auth/password

_Auth Change Password_

Change your own password; also clears a pending forced change.

Request body — `PasswordChangeRequest`:
  - `current_password` string **required** — The account's existing password
  - `new_password` string **required** — The replacement password

#### `GET` /api/auth/tokens

_Auth List Tokens_

List Personal Access Tokens belonging to the signed-in user.


#### `POST` /api/auth/tokens

_Auth Create Token_

Create a scoped Personal Access Token (`ax_pat_...`) for CLI or remote MCP use.

Request body: free-form JSON object

#### `DELETE` /api/auth/tokens/{pat_id}

_Auth Revoke Token_

Revoke one of the current user's Personal Access Tokens.

Path parameters: `pat_id`

### `backtest`

#### `POST` /api/backtest

_Full single-symbol backtest: equity curve, trades, monthly/yearly stats. Body is a BacktestRequest (symbol, strategy, strategy_params, date range, capital, comm_

Full single-symbol backtest: equity curve, trades, monthly/yearly stats.
Body is a BacktestRequest (symbol, strategy, strategy_params, date range,
capital, commissions, slippage, sizing/risk, benchmark, rf).
An explicit benchmark must have a valid daily close for every strategy session.
Invalid strategy closes or opens required by next-open mode return HTTP 400.
Returns {symbol, benchmark_symbol, data_coverage, strategy, metrics,
equity_curve, trades, monthly, yearly, underwater, regimes, signals, log}.

Request body — `BacktestRequest`:
  - `ann_factor` number default `252.0` — bars per year (252 daily; intraday set automatically)
  - `benchmark` string default `` — Benchmark ticker for POST /api/backtest. Leave blank to compare against the traded symbol.
  - `commission` number default `0.0`
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `execution` string default `close`
  - `initial_capital` number default `100000.0` — > 0
  - `rf` number default `0.0` — annual risk-free rate for Sharpe/Sortino
  - `risk_params` object
  - `sizing_mode` string default `fixed_fraction`
  - `sizing_params` object
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required** — strategy name from /api/strategies
  - `strategy_params` object
  - `symbol` string **required** — Yahoo symbol, e.g. SPY, RY.TO

#### `POST` /api/backtest/curvefit

_Curve-fit diagnostics (#13): parameter surface flatness (PBSI-like), spike detection, trade leverage, and OOS train/test verdict._

Curve-fit diagnostics (#13): parameter surface flatness (PBSI-like),
spike detection, trade leverage, and OOS train/test verdict.

Request body — `TrainTestRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `param_key` string **required**
  - `primary` string default `sharpe`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**
  - `train_frac` number default `0.6`
  - `values` array<number> **required**

#### `POST` /api/backtest/dividends

_Compare raw-price backtest equity with implied dividends held as cash._

Request body — `BacktestRequest`:
  - `ann_factor` number default `252.0` — bars per year (252 daily; intraday set automatically)
  - `benchmark` string default `` — Benchmark ticker for POST /api/backtest. Leave blank to compare against the traded symbol.
  - `commission` number default `0.0`
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `execution` string default `close`
  - `initial_capital` number default `100000.0` — > 0
  - `rf` number default `0.0` — annual risk-free rate for Sharpe/Sortino
  - `risk_params` object
  - `sizing_mode` string default `fixed_fraction`
  - `sizing_params` object
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required** — strategy name from /api/strategies
  - `strategy_params` object
  - `symbol` string **required** — Yahoo symbol, e.g. SPY, RY.TO

#### `POST` /api/backtest/ensemble

_Multi-strategy ensemble combiner (#12): equal / inverse-vol / consensus._

Request body — `EnsembleRequest`:
  - `ann_factor` number default `252.0`
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `method` string default `inverse_vol` — equal | inverse_vol | consensus
  - `rf` number default `0.0`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategies` array<object> **required** — [{"strategy": "...", "strategy_params": {...}}, ...]
  - `symbol` string **required**

#### `POST` /api/backtest/intraday

_Intraday backtest (#9): run a strategy on 1m-1h bars from Yahoo._

Request body — `IntradayBacktestRequest`:
  - `commission_pct` number default `0.0`
  - `initial_capital` number default `100000.0`
  - `interval` string default `15m`
  - `max_rows` integer | null
  - `period` string default `5d`
  - `slippage_bps` number default `0.0`
  - `strategy` string default `sma_cross`
  - `strategy_params` object
  - `symbol` string **required**

#### `POST` /api/backtest/kelly

_Kelly position sizer + risk of ruin (#23)._

Request body — `BacktestRequest`:
  - `ann_factor` number default `252.0` — bars per year (252 daily; intraday set automatically)
  - `benchmark` string default `` — Benchmark ticker for POST /api/backtest. Leave blank to compare against the traded symbol.
  - `commission` number default `0.0`
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `execution` string default `close`
  - `initial_capital` number default `100000.0` — > 0
  - `rf` number default `0.0` — annual risk-free rate for Sharpe/Sortino
  - `risk_params` object
  - `sizing_mode` string default `fixed_fraction`
  - `sizing_params` object
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required** — strategy name from /api/strategies
  - `strategy_params` object
  - `symbol` string **required** — Yahoo symbol, e.g. SPY, RY.TO

#### `POST` /api/backtest/ml-signals

_Walk-forward ML signal (#11): coverage, long/short split, and the strategy's backtest — the numpy logistic model re-fit on past bars only._

Walk-forward ML signal (#11): coverage, long/short split, and the
strategy's backtest — the numpy logistic model re-fit on past bars only.

Request body — `BacktestRequest`:
  - `ann_factor` number default `252.0` — bars per year (252 daily; intraday set automatically)
  - `benchmark` string default `` — Benchmark ticker for POST /api/backtest. Leave blank to compare against the traded symbol.
  - `commission` number default `0.0`
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `execution` string default `close`
  - `initial_capital` number default `100000.0` — > 0
  - `rf` number default `0.0` — annual risk-free rate for Sharpe/Sortino
  - `risk_params` object
  - `sizing_mode` string default `fixed_fraction`
  - `sizing_params` object
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required** — strategy name from /api/strategies
  - `strategy_params` object
  - `symbol` string **required** — Yahoo symbol, e.g. SPY, RY.TO

#### `POST` /api/backtest/multiframe

_Multi-timeframe ensemble (#12)._

Request body — `WalkForwardRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `n_windows` integer default `4`
  - `overlap` number default `0.0`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**

#### `POST` /api/backtest/options

_Options strategy backtester (#40) on a synthetic historical surface (#39)._

Request body — `OptionsBacktestRequest`:
  - `allocation_pct` number default `10.0`
  - `capital` number default `100000.0`
  - `end` string | null
  - `spread_width_pct` number default `0.1`
  - `start` string | null
  - `strategy` string default `covered_call`
  - `symbol` string **required**
  - `target_delta` number default `0.3`
  - `tenor_dte` integer default `30`

#### `POST` /api/backtest/pbo

_Backtest overfitting probability (#14), CSCV-lite over the param grid._

Request body — `TrainTestRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `param_key` string **required**
  - `primary` string default `sharpe`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**
  - `train_frac` number default `0.6`
  - `values` array<number> **required**

#### `POST` /api/backtest/recovery

_Drawdown recovery distribution (#26): time-to-recover + current drawdown._

Request body — `BacktestRequest`:
  - `ann_factor` number default `252.0` — bars per year (252 daily; intraday set automatically)
  - `benchmark` string default `` — Benchmark ticker for POST /api/backtest. Leave blank to compare against the traded symbol.
  - `commission` number default `0.0`
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `execution` string default `close`
  - `initial_capital` number default `100000.0` — > 0
  - `rf` number default `0.0` — annual risk-free rate for Sharpe/Sortino
  - `risk_params` object
  - `sizing_mode` string default `fixed_fraction`
  - `sizing_params` object
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required** — strategy name from /api/strategies
  - `strategy_params` object
  - `symbol` string **required** — Yahoo symbol, e.g. SPY, RY.TO

#### `POST` /api/backtest/regimes

_HMM regime detection (#53): Gaussian-HMM states over returns+vol with per-regime strategy performance and a state transition matrix._

HMM regime detection (#53): Gaussian-HMM states over returns+vol with
per-regime strategy performance and a state transition matrix.

Request body — `RegimesRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `lookback` integer default `20`
  - `n_states` integer default `3`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**

#### `POST` /api/backtest/scenarios

_Scenario replay (#14): historical windows + hypothetical shocks, each diffed against the full-sample baseline._

Scenario replay (#14): historical windows + hypothetical shocks,
each diffed against the full-sample baseline.

Request body — `ScenarioReplayRequest`:
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `scenarios` array<object> | null
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**

#### `POST` /api/backtest/signal-quality

_Signal diagnostics (#13/#15): IC vs forward returns, hit rate by horizon, long/short leg quality, rolling-Sharpe alpha decay._

Signal diagnostics (#13/#15): IC vs forward returns, hit rate by horizon,
long/short leg quality, rolling-Sharpe alpha decay.

Request body — `BacktestRequest`:
  - `ann_factor` number default `252.0` — bars per year (252 daily; intraday set automatically)
  - `benchmark` string default `` — Benchmark ticker for POST /api/backtest. Leave blank to compare against the traded symbol.
  - `commission` number default `0.0`
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `execution` string default `close`
  - `initial_capital` number default `100000.0` — > 0
  - `rf` number default `0.0` — annual risk-free rate for Sharpe/Sortino
  - `risk_params` object
  - `sizing_mode` string default `fixed_fraction`
  - `sizing_params` object
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required** — strategy name from /api/strategies
  - `strategy_params` object
  - `symbol` string **required** — Yahoo symbol, e.g. SPY, RY.TO

#### `POST` /api/backtest/significance

_Statistical significance toolkit (#14): Sharpe t-stat, bootstrap CI, deflated Sharpe, multiple-testing corrected p-values._

Statistical significance toolkit (#14): Sharpe t-stat, bootstrap CI,
deflated Sharpe, multiple-testing corrected p-values.

Request body — `SignificanceRequest`:
  - `ann_factor` number default `252.0`
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `n_boot` integer default `500`
  - `n_trials` integer default `1` — total backtests/configs tried before picking this one
  - `rf` number default `0.0`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**

#### `POST` /api/backtest/stress

_Scenario stress sliders (#25): vol/fee/slippage/crash what-if on a backtest._

Request body — `StressTestRequest`:
  - `commission_pct` number default `0.0`
  - `crash_days` integer default `0`
  - `crash_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `fee_multiplier` number default `1.0`
  - `initial_capital` number default `100000.0`
  - `slippage_bps` number default `0.0`
  - `slippage_multiplier` number default `1.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**
  - `vol_multiplier` number default `1.0`

#### `POST` /api/backtest/sweep

_Parameter sweep: backtest a strategy across one parameter's values. Body {param_key, values, primary, ...}; returns {param, values, result_column, table: [{para_

Parameter sweep: backtest a strategy across one parameter's values.
Body {param_key, values, primary, ...}; returns {param, values,
result_column, table: [{param_key, ...metrics}], best}.

Request body — `ParamSweepRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `param_key` string **required**
  - `primary` string default `sharpe`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**
  - `values` array<number> **required**

#### `POST` /api/backtest/traintest

_Proper out-of-sample protocol: sweep on the train slice, hold-out test. Body {param_key, values, train_frac, primary, ...}; returns best_value, train_ranking, t_

Proper out-of-sample protocol: sweep on the train slice, hold-out test.
Body {param_key, values, train_frac, primary, ...}; returns best_value,
train_ranking, test_metrics, oos_ratio, stable and an overfit verdict.

Request body — `TrainTestRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `param_key` string **required**
  - `primary` string default `sharpe`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**
  - `train_frac` number default `0.6`
  - `values` array<number> **required**

#### `POST` /api/backtest/walkforward

_Walk-forward robustness: run the strategy on n_windows rolling windows. Body {symbol, strategy, strategy_params, n_windows, overlap, ...}; returns {n_windows, w_

Walk-forward robustness: run the strategy on n_windows rolling windows.
Body {symbol, strategy, strategy_params, n_windows, overlap, ...};
returns {n_windows, windows: [{start, end, metric}], summary}.

Request body — `WalkForwardRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `n_windows` integer default `4`
  - `overlap` number default `0.0`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**

#### `POST` /api/backtest/walkforward-heatmap

_Walk-forward × parameter heatmap (#70): Sharpe surface per window._

Request body — `WalkForwardHeatmapRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `n_windows` integer default `4`
  - `param_key` string **required**
  - `primary` string default `sharpe`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**
  - `values` array<number> **required**

#### `POST` /api/backtest/walkforward-refit

_Refit on expanding training data and evaluate on consecutive holdouts._

Refit on expanding training data and evaluate on consecutive holdouts.

The initial fit uses train_frac of the bars. Holdouts use at least 20 bars.
The summary reports requested, planned and completed holdout counts.

Request body — `WalkForwardRefitRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `n_windows` integer default `4`
  - `param_key` string **required**
  - `primary` string default `sharpe`
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**
  - `train_frac` number default `0.6` — Fraction reserved for the initial training period
  - `values` array<number> **required**

### `backup`

#### `GET` /api/backup/download

_Download a tar.gz of all runtime state + _manifest.json._

Query parameters:
  - `filename` string | null

#### `GET` /api/backup/manifest

_What would be backed up — live file counts per root._


#### `POST` /api/backup/restore

_Restore a backup archive — extracts only the known runtime-state trees._

Request body: free-form JSON object

### `basket`

#### `POST` /api/basket/diversified

_Construct a momentum-ranked, low-correlation basket from the cache._

Request body — `BasketRequest`:
  - `count` integer default `5`
  - `lookback` integer default `252`
  - `momentum_window` integer default `252`
  - `symbols` array<string>

### `blotter`

#### `GET` /api/blotter

_Live trade blotter: normalized order log across Alpaca (paper/live) and the PaperBook. Returns {orders: [{id, symbol, side, type, qty, filled_qty, avg_fill_pric_

Live trade blotter: normalized order log across Alpaca (paper/live) and
the PaperBook. Returns {orders: [{id, symbol, side, type, qty, filled_qty,
avg_fill_price, limit_price, status, commission, created, working, partial,
source, account}], count, working_count, filled_count, partial_count,
sources, note}. `paper` selects the account mode (None = both).

Query parameters:
  - `limit` integer  default `100`
  - `paper` boolean | null

#### `GET` /api/blotter/plan-vs-execution

_Plan-vs-execution comparison: intended plan orders vs actual fills. Returns per-idea fill and slippage with account and attribution. Historical estimates are id_

Plan-vs-execution comparison: intended plan orders vs actual fills.
Returns per-idea fill and slippage with account and attribution. Historical
estimates are identified on each row and excluded from the summary metrics.

Query parameters:
  - `paper` boolean | null

### `brokers`

#### `GET` /api/brokers

_Unified multi-broker overview: per-broker status probes plus aggregate totals. Returns {brokers: [{name, status: ok|error, note}], totals: {cash, market_value, _

Unified multi-broker overview: per-broker status probes plus aggregate
totals. Returns {brokers: [{name, status: ok|error, note}], totals:
{cash, market_value, positions, orders}}. Never raises — graceful empty
when no brokers are available.

Query parameters:
  - `paper` boolean | null

#### `GET` /api/brokers/cash

_Per-broker cash plus the summed total. Returns {brokers: [{name, cash, currency}], total}._

Per-broker cash plus the summed total. Returns {brokers: [{name, cash,
currency}], total}.

Query parameters:
  - `paper` boolean | null

#### `GET` /api/brokers/orders

_Recent orders across every broker, newest first, normalized to one canonical shape with a broker tag. Returns {orders: [{broker, id, symbol, side, type, qty, fi_

Recent orders across every broker, newest first, normalized to one
canonical shape with a broker tag. Returns {orders: [{broker, id, symbol,
side, type, qty, filled_qty, avg_fill_price, limit_price, status, created,
commission}], count}.

Query parameters:
  - `limit` integer  default `50`
  - `paper` boolean | null

#### `GET` /api/brokers/positions

_All open positions across every broker, normalized to one canonical shape with a broker tag. Returns {positions: [{broker, symbol, qty, avg_price, market_value,_

All open positions across every broker, normalized to one canonical
shape with a broker tag. Returns {positions: [{broker, symbol, qty,
avg_price, market_value, unrealized_pl, currency, updated_at}], totals:
{market_value, unrealized_pl, positions}}.

Query parameters:
  - `paper` boolean | null

### `coach`

#### `GET` /api/coach

_AI Coach (feature #18): behavioral coaching report from the journal._

AI Coach (feature #18): behavioral coaching report from the journal.

Reads the user's trade journal and reports behavioral leaks (revenge
trading, early exits, overtrading, weak hours) with concrete evidence,
then narrates the top findings in a supportive coach_note when an LLM is
available. Returns {stats, findings, coach_note, note, generated_at}.
Never 500s — returns empty/rule-based output when there is no data or the
live model is unavailable.

Query parameters:
  - `days` integer  default `30`

### `compare`

#### `POST` /api/compare

_Compare strategies over symbols: ranked rows, best combo and a matrix. Body {symbols, strategies?, primary, ...}; returns {strategies, symbols, rows, primary, b_

Compare strategies over symbols: ranked rows, best combo and a matrix.
Body {symbols, strategies?, primary, ...}; returns {strategies, symbols,
rows, primary, best, matrix}.

Request body — `CompareRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `primary` string default `sharpe`
  - `risk_params` object
  - `sizing_mode` string default `fixed_fraction`
  - `sizing_params` object
  - `slippage_bps` number default `0.0`
  - `start` string default `2010-01-01`
  - `strategies` array<string>
  - `symbols` array<string> **required**

### `connectivity`

#### `GET` /api/connectivity

_Active market-data connectivity status (reachable, state, latency, per-endpoint breakdown). Re-probes at most every 30s via the monitor._

Active market-data connectivity status (reachable, state, latency,
per-endpoint breakdown). Re-probes at most every 30s via the monitor.


#### `GET` /api/connectivity/log

_Recent connectivity events (newest first) from the monitor's ring log._

Query parameters:
  - `n` integer  default `20`

### `correlation`

#### `POST` /api/correlation

_Pairwise correlation matrix of daily returns across cached symbols. Body {symbols, start?, end?}; returns {symbols, matrix, labels, returns}._

Pairwise correlation matrix of daily returns across cached symbols.
Body {symbols, start?, end?}; returns {symbols, matrix, labels, returns}.

Request body — `CorrelationRequest`:
  - `end` string default `2026-12-31`
  - `start` string default `2000-01-01`
  - `symbols` array<string> **required**

#### `POST` /api/correlation/rolling

_Rolling pair-correlation time series (feature #28)._

Query parameters:
  - `window` integer  default `63`
  - `step` integer  default `5`
Request body — `CorrelationRequest`:
  - `end` string default `2026-12-31`
  - `start` string default `2000-01-01`
  - `symbols` array<string> **required**

### `crypto`

#### `GET` /api/crypto/summary

_Quick crypto market summary over the top-N coins (default 20). Per coin: symbol/name/rank/price/24h+7d change/volume/last cached bar; market block: breadth, BTC_

Quick crypto market summary over the top-N coins (default 20).
Per coin: symbol/name/rank/price/24h+7d change/volume/last cached bar;
market block: breadth, BTC+ETH 24h, BTC volume share, top movers.
Degrades to {ok: false} (HTTP 200) when no data is available.

Query parameters:
  - `top` integer  default `20`

### `data`

#### `POST` /api/data/backfill-history

_Backfill deep historical daily data into the local cache from a broader free source (stooq by default). Merges additively — never truncates existing rows. Body _

Backfill deep historical daily data into the local cache from a broader
free source (stooq by default). Merges additively — never truncates
existing rows. Body {symbol, years=20, source='stooq'}; returns
{symbol, ok, source, added_start, rows_before, rows_after, added_rows}.

Request body — `BackfillHistoryRequest`:
  - `source` string default `stooq`
  - `symbol` string **required**
  - `years` integer default `20`

#### `GET` /api/data/bars

_Cross-symbol OHLCV read straight from the parquet cache via DuckDB._

Cross-symbol OHLCV read straight from the parquet cache via DuckDB.

`/api/data/{symbol}` serves one symbol through the pandas cache. This reads a
whole set — or every cached symbol — in ONE query, which is what a
universe-wide screen or correlation needs. Returns {symbols, rows, start, end,
data}, with `data` capped to the newest `limit` rows.

Query parameters:
  - `symbols` string  default `` — Comma-separated symbols; empty means every cached symbol
  - `start` string  — Inclusive start date (YYYY-MM-DD)
  - `end` string  — Inclusive end date (YYYY-MM-DD)
  - `limit` integer  default `2000` — Max rows returned (newest kept)

#### `GET` /api/data/catalog

_What is actually IN the parquet bar cache, one row per cached symbol._

What is actually IN the parquet bar cache, one row per cached symbol.

`/api/data/status` reports *freshness* from the fetch metadata and needs no
symbol; `/api/data/{symbol}` needs a symbol up front. Neither answers "what do
I have, and how much of it?". This does, for every cached symbol in a single
DuckDB query, instead of loading each parquet file to find out.

Returns `available: false` rather than an error when the optional `duckdb`
package is not installed, so the UI can degrade instead of 500ing.


#### `GET` /api/data/documents

_The point-in-time news archive: what was published on or before ``as_of``._

The point-in-time news archive: what was published on or before ``as_of``.

Every fetched headline is stored with the feed's own publication date, so a dated run can
read what was public then instead of being told "withheld". Undated items are not stored.

Query parameters:
  - `symbol` string  default ``
  - `as_of` string  default ``
  - `limit` integer  default `50`

#### `GET` /api/data/documents/backfill

_The archive backfill's progress: symbols done, calls made, documents saved, errors._


#### `POST` /api/data/documents/backfill

_Backfill the news archive from Finnhub company-news (one year max on the free tier)._

Backfill the news archive from Finnhub company-news (one year max on the free tier).

Body: ``{symbols: [...], start: YYYY-MM-DD, end: YYYY-MM-DD, chunk_days: 90}``. Starts a
background run - a year across a dozen symbols is hundreds of paced calls - and returns the
shared status document. Poll POST-less ``GET`` on the same path.

Request body: free-form JSON object

#### `GET` /api/data/fetches

_Recent market-data calls, newest first: provider, symbol, status, rows, latency._

Recent market-data calls, newest first: provider, symbol, status, rows, latency.

The raw rows behind `/api/data/providers`. ``failures_only=true`` is the useful
filter when something is wrong.

Query parameters:
  - `limit` integer  default `100`
  - `provider` string  default ``
  - `symbol` string  default ``
  - `failures_only` boolean  default `False`

#### `GET` /api/data/providers

_Health of the market-data providers: calls, failures, rate limits, latency._

Health of the market-data providers: calls, failures, rate limits, latency.

`GET /api/data/status` says what is in the *cache*. This says what happened when we
went to the network — the question an operator asks when one symbol will not backtest.
Aggregates come from `data_fetch_log` (per attempt, pruned after 30 days), which is
the only place a **yfinance** failure is visible: `yfinance` does not pass through
`http_client`, so the HTTP audit ledger never sees those calls.

``hours`` is the window for the aggregates; ``failures`` is how many recent failures
to return inline so a UI needs one request.

Query parameters:
  - `hours` number  default `24.0`
  - `failures` integer  default `10`

#### `POST` /api/data/quality

_Quality report for many cached symbols at once._

Request body: free-form JSON object

#### `GET` /api/data/status

_Cache freshness status: how many symbols are up-to-date vs stale, the oldest/newest fetch time, which sources were used, and quote-cache hit stats. Computed fro_

Cache freshness status: how many symbols are up-to-date vs stale, the
oldest/newest fetch time, which sources were used, and quote-cache hit
stats. Computed from the local meta store — no network calls.


#### `GET` /api/data/{symbol}

_Cached OHLCV bars for a symbol, optionally date-sliced and unadjusted. Query: start, end, limit (capped at 100k rows), adjusted (feature #10). Returns {symbol, _

Cached OHLCV bars for a symbol, optionally date-sliced and unadjusted.
Query: start, end, limit (capped at 100k rows), adjusted (feature #10).
Returns {symbol, rows, start, end, adjusted, data}.

Path parameters: `symbol`
Query parameters:
  - `start` string
  - `end` string
  - `limit` integer
  - `adjusted` boolean  default `True` — adjusted prices (feature #10)

#### `GET` /api/data/{symbol}/quality

_Data gap / quality report for a cached symbol (feature #11)._

Path parameters: `symbol`

### `digest`

#### `GET` /api/digest

_Daily brief that assembles what happened: events, alerts, movers, runs, plans._

Query parameters:
  - `days` integer  default `1`

#### `GET` /api/digest/

_Daily brief that assembles what happened: events, alerts, movers, runs, plans._

Query parameters:
  - `days` integer  default `1`

### `download`

#### `POST` /api/download

_Download (or refresh) symbols from Yahoo into the local cache._

Request body — `DownloadRequest`:
  - `end` string default `2026-12-31`
  - `force` boolean default `False`
  - `start` string default `1990-01-01`
  - `symbols` array<string> **required** — Symbols to download & cache

#### `POST` /api/download/seed

_Download the CORE universe (~60 symbols: US/CA index ETFs, TSX leaders, megacaps)._

Download the CORE universe (~60 symbols: US/CA index ETFs, TSX leaders, megacaps).

The extended catalog is not seeded — each of those symbols is fetched the first time a
strategy, screen or backtest asks for it, so first boot stays ~60 network calls rather
than ~215.


### `drawdown`

#### `GET` /api/drawdown

_FTMO/Topstep-style drawdown + daily-loss dashboard (Feature #8)._

FTMO/Topstep-style drawdown + daily-loss dashboard (Feature #8).

Reuses the existing Alpaca portfolio_history equity source (no parallel
fetch path) over a rolling window. Query: ``days`` (7..365, default 90) and
``paper`` (defaults to the configured account). Returns
``{metrics, alerts, curve, thresholds, generated_at}``; when Alpaca is not
configured, returns a graceful ``metrics: null`` payload with an explanatory
alert instead of erroring.

Query parameters:
  - `days` integer  default `90`
  - `paper` boolean | null

### `earnings`

#### `GET` /api/earnings/{symbol}/news

_LLM-graded sentiment over a symbol's recent news (feature #3)._

LLM-graded sentiment over a symbol's recent news (feature #3).

Returns {symbol, sentiment, score, headline, top_articles, generated_at}.
Falls back to a heuristic label when the LLM is unavailable.

Path parameters: `symbol`

#### `GET` /api/earnings/{symbol}/news/raw

_Raw recent news for a symbol (feature #3)._

Raw recent news for a symbol (feature #3).

Returns a JSON-safe list of {title, source, published_at, url, summary};
an empty list when no news is available.

Path parameters: `symbol`
Query parameters:
  - `limit` integer  default `10`

#### `GET` /api/earnings/{symbol}/summary

_AI summary of a symbol's latest earnings event (feature #3)._

AI summary of a symbol's latest earnings event (feature #3).

Reuses the research agent's news fetch + LLM client. Always returns a
JSON-safe dict; degrades to a partial result on LLM failure / no news.

Path parameters: `symbol`

### `econ`

#### `GET` /api/econ/anomalies

_Just the detector's findings, ranked. Deterministic — no model involved._

Query parameters:
  - `limit` integer  default `12`

#### `GET` /api/econ/briefing

_The daily briefing._

The daily briefing.

``narrate=false`` (the default) returns the deterministic briefing, which needs no
model and cannot fail. ``narrate=true`` asks the configured provider to write it —
and still falls back to the deterministic text if that fails.

Query parameters:
  - `narrate` boolean  default `False`
  - `store_briefing` boolean  default `False`

#### `GET` /api/econ/briefings

_Api Econ Briefings_

Query parameters:
  - `limit` integer  default `50`

#### `GET` /api/econ/counts

_Row counts per table, for the diagnostics strip._


#### `GET` /api/econ/estimation

_Estimate a Taylor rule and a reduced-form Phillips curve from cached FRED data._

Estimate a Taylor rule and a reduced-form Phillips curve from cached FRED data.

Cache-only by default: no page request triggers the 75-second FRED fetch. `refresh=true` is an
explicit operator action and fetches the three series first. This is a diagnostic, not a
structural DSGE estimate.

Query parameters:
  - `refresh` boolean  default `False`

#### `GET` /api/econ/forks

_Fork history. Metadata only — results come from the detail route._

Query parameters:
  - `limit` integer  default `50`
  - `session_id` string  default ``

#### `GET` /api/econ/forks/{fork_id}

_Api Econ Fork_

Path parameters: `fork_id`

#### `GET` /api/econ/forks/{fork_id}/lineage

_Walk a fork back to its canonical root._

Path parameters: `fork_id`

#### `GET` /api/econ/library

_Named historical and hypothetical scenarios for the sandbox._

Named historical and hypothetical scenarios for the sandbox.

Each entry is a set of shocks in the engine's own vocabulary plus a narrative and the
channels it exercises. The page can load one into the shock builder or run it directly;
nothing here is persisted until the user runs it.


#### `GET` /api/econ/library/{scenario_id}

_One scenario definition by id._

Path parameters: `scenario_id`

#### `GET` /api/econ/network

_The sector input-output network, for a force/flow visual._

The sector input-output network, for a force/flow visual.

Direct requirements are edges (who buys from whom); node size is the sector's total
requirement weight. This is the same matrix the simulator propagates costs through, exposed
read-only so a chart cannot drift from the model.


#### `POST` /api/econ/outlook

_Probability-weighted final outcome across the library (or a selected subset)._

Probability-weighted final outcome across the library (or a selected subset).

The weights are explicit subjective priors; the per-scenario rows are returned so the
weighted number can be challenged, not just consumed.

Request body — `OutlookBody`:
  - `horizon_days` integer default `20`
  - `ids` array<string>
  - `monte_carlo_paths` integer default `10`
  - `seed` integer default `17`

#### `POST` /api/econ/report

_Write an investigative report on the economy using the five econ tools._

Write an investigative report on the economy using the five econ tools.

This is a *bounded agent loop*, not a single completion: the model sees the tool
schemas, calls them, reads the results, runs scenarios, and only then writes. That is
why it can take a minute or two — the response carries ``rounds`` and ``tool_calls`` so
the caller can see the working, and ``elapsed_ms``.

Two modes, deliberately distinct:

* ``deterministic_only=true`` returns the anomaly-detector briefing. No provider, no
  cost, instant. This is what the daily pipeline uses.
* the default runs the LLM loop, and *degrades* to a clear error when no provider is
  configured rather than returning an empty report that reads as "nothing to report".

Request body — `ReportBody`:
  - `actor` string default ``
  - `deterministic_only` boolean default `False`
  - `focus` string default ``
  - `max_rounds` integer default `220`
  - `max_tool_calls` integer | null
  - `portfolio_weights` object
  - `store_session` boolean default `True`

#### `GET` /api/econ/report/settings

_The report's current budget, so the page can display what it will actually do._


#### `GET` /api/econ/reports

_The stored briefings, newest first. Metadata only._

Query parameters:
  - `limit` integer  default `25`

#### `POST` /api/econ/scenario

_Fork the state, apply shocks, roll Monte Carlo paths, and return percentiles._

Fork the state, apply shocks, roll Monte Carlo paths, and return percentiles.

Never mutates the canonical state: the fork is a copy by construction. Results are
persisted with the fork id so a scenario can be reproduced and cited later.

Request body — `ScenarioBody`:
  - `horizon_days` integer default `30`
  - `include_paths` boolean default `False`
  - `monte_carlo_paths` integer default `200`
  - `persist` boolean default `True`
  - `scenario_name` string default `scenario`
  - `seed` integer default `0`
  - `shocks` array<ShockBody>

#### `GET` /api/econ/scenarios

_Api Econ Scenarios_

Query parameters:
  - `kind` string  default ``
  - `scope` string  default ``
  - `limit` integer  default `100`

#### `POST` /api/econ/scenarios

_Api Econ Save Scenario_

Request body — `ScenarioDefBody`:
  - `description` string default ``
  - `horizon_days` integer default `30`
  - `id` string default ``
  - `is_template` boolean default `False`
  - `kind` string default `custom`
  - `n_paths` integer default `200`
  - `name` string **required**
  - `seed` integer default `0`
  - `shocks` array<ShockBody>

#### `DELETE` /api/econ/scenarios/{scenario_id}

_Api Econ Delete Scenario_

Path parameters: `scenario_id`

#### `POST` /api/econ/sensitivity

_A tornado over the supplied shocks: how much does each lever move the final outcome?_

Request body — `SensitivityBody`:
  - `horizon_days` integer default `20`
  - `metric` string default `output_gap_us`
  - `mode` string default `shocks`
  - `monte_carlo_paths` integer default `30`
  - `seed` integer default `17`
  - `shocks` array<ShockBody>

#### `GET` /api/econ/snapshots

_Stored states. Metadata only — the payloads come from the detail route._

Query parameters:
  - `limit` integer  default `50`
  - `regime` string  default ``

#### `GET` /api/econ/snapshots/{snapshot_id}

_One stored state, validated on read._

Path parameters: `snapshot_id`

#### `GET` /api/econ/state

_The canonical economic state with the anomaly detector's findings._

The canonical economic state with the anomaly detector's findings.

``refresh=true`` permits a live FRED fetch and **can take over a minute**; leave it
false unless the calibration is known to be stale.

Query parameters:
  - `detail_level` string  default `summary`
  - `refresh` boolean  default `False`

#### `POST` /api/econ/state/refresh

_Re-derive the state, optionally permitting a live calibration fetch._

Request body: free-form JSON object

#### `GET` /api/econ/targets

_Every shock target the engine understands, grouped for a UI picker._

Every shock target the engine understands, grouped for a UI picker.

Exposed so the page can build a shock editor from the engine's own list rather than
hardcoding one that drifts the moment a field is added.


#### `GET` /api/econ/transmission

_How a change in one variable propagates, ranked by elasticity._

Query parameters:
  - `source_variable` string required
  - `delta_pct` number required
  - `max_order` integer  default `3`

#### `GET` /api/econ/validation

_Directional validation of every library episode plus the coefficient card._

Directional validation of every library episode plus the coefficient card.

This is a sign test against an unshocked simulation, not a forecast-error backtest. It is the
regression test that catches a dead channel (a credit shock that does not widen spreads, a
recession that lowers unemployment) and the audit surface for the assumptions.


### `events`

#### `GET` /api/events

_Forward event calendar + plan/watchlist overlap alerts (feature #23)._

Forward event calendar + plan/watchlist overlap alerts (feature #23).

A Bloomberg-CAL-style forward calendar of market-moving events: earnings
dates (yfinance + news inference reusing app.earnings), a curated macro
calendar (Fed/CPI/NFP/claims, approx dates), and projected ex-dividend
dates — with highlighted alerts when an OPEN plan or a watchlist symbol
holds through an event, so a trade thesis isn't blindsided by an earnings
print. Query: ``days`` (1..90, default 30), ``past_days`` (0..365, default 90) and ``paper`` (defaults to the
configured Alpaca mode for position symbols). Returns
{events: [{date, type, symbol?, name, note, source}], alerts: [{event,
plans, watchlists, message}], generated_at, window_days, past_days, note}. Every
source degrades to empty lists + a note — never a 500.

Query parameters:
  - `days` integer  default `30`
  - `paper` boolean | null
  - `past_days` integer  default `90`

### `execution`

#### `GET` /api/execution/approve/{token}

_Preview what an approval link would do (no side effects, no state change)._

Preview what an approval link would do (no side effects, no state change).

A GET must never place an order, so this only decodes the signed token: action, symbol,
quantity, expiry. The button posts to the same token URL.

Path parameters: `token`

#### `POST` /api/execution/approve/{token}

_Redeem an approval link (single use) through the OMS._

Redeem an approval link (single use) through the OMS.

This is what a Telegram inline button calls. `mode` comes from the token, so a paper link
cannot place a live order, and live links additionally need an active arm.

Path parameters: `token`
Request body: free-form JSON object

#### `POST` /api/execution/arm

_Arm LIVE trading for a bounded window. Body `{account_last4, days?, max_notional?, max_orders?}`._

Arm LIVE trading for a bounded window. Body `{account_last4, days?, max_notional?, max_orders?}`.

Deliberately awkward: it needs the live account's last four digits, it expires (30 days
maximum), and it is refused when the config has not enabled live trading at all.

Request body: free-form JSON object

#### `POST` /api/execution/close

_Close a ledger position. Body `{ledger_id, mode?, reason?, dry_run?, plan_id?, idea_id?}`._

Request body: free-form JSON object

#### `GET` /api/execution/day-guard

_Return active day-trading risk profile, PDT headroom & open day-sleeve auto-flat flags._


#### `POST` /api/execution/day-guard/check

_Evaluate a proposed day-sleeve trade against PDT, daily loss, consecutive losers & 15:50 ET cutoff._

Request body: free-form JSON object

#### `POST` /api/execution/day-replay

_Replay one completed equity session from locally cached bars._

Request body — `DayReplayRequest`:
  - `equity` number **required**
  - `interval` enum: `1m`, `5m` default `5m`
  - `latency_bars` integer default `0`
  - `participation_pct` number default `1`
  - `session_date` string **required**
  - `setup` enum: `orb`, `vwap` default `orb`
  - `slippage_bps` number default `2`
  - `spread_bps` number default `4`
  - `symbol` string **required**

#### `POST` /api/execution/halt

_Kill switch: block every new order until resumed. Body `{reason?}`._

Kill switch: block every new order until resumed. Body `{reason?}`.

Cancels **entry orders only** — buys without a stop leg — on every configured mode. It never
touches a sell leg: cancelling one OCO leg can cancel its sibling stop (review #2 F11), and a
halt must never strip a position of its protection.

Request body: free-form JSON object

#### `GET` /api/execution/queue

_Queued order intents waiting for the 09:35 window._

Queued order intents waiting for the 09:35 window.

Each row is `{id, action, mode, status, created_at, expires_at, payload, sized}`; a tap in a
notification created it. Nothing here has been sent.


#### `POST` /api/execution/queue/{intent_id}/cancel

_Cancel a queued intent before the window sends it._

Path parameters: `intent_id`

#### `POST` /api/execution/resume

_Clear the kill switch (the arming state is untouched)._


#### `GET` /api/execution/state

_Halt/arm state: `{halted, halt_reason, armed, armed_until, orders_today}`._

Halt/arm state: `{halted, halt_reason, armed, armed_until, orders_today}`.

The Today page renders the kill switch and the PAPER/LIVE badge from this, and
`halted` is read by every submission, so the UI cannot disagree with the gate.


#### `POST` /api/execution/stop

_Move a position's stop. Body `{ledger_id, stop, mode?, dry_run?}`._

Request body: free-form JSON object

#### `POST` /api/execution/submit

_Size, gate and submit one idea with an optional reduction in its risk budget._

Size, gate and submit one idea with an optional reduction in its risk budget.

Returns `{status: placed|dry_run|refused|already_submitted}` with the computed size, the
policy checks and the exact order. A refusal carries `reason`, `stage` and `checks` — no
500s, because "why won't it place" is the question being asked.

Request body: free-form JSON object

#### `POST` /api/execution/trim

_Trim a ledger position by a fraction of the held quantity (never of equity)._

Trim a ledger position by a fraction of the held quantity (never of equity).

Body `{ledger_id, fraction, mode?, dry_run?, plan_id?, idea_id?}`. Resizes a live stop leg to the remainder
and reports `legs_resized`.

Request body: free-form JSON object

#### `POST` /api/execution/window

_Run the order window now: re-gate every queued intent and send what still qualifies._

Run the order window now: re-gate every queued intent and send what still qualifies.

The 09:35 job calls the same function, so "run it now" and the schedule cannot disagree.
Body `{dry_run?}`: a dry run reports what it *would* send without sending.

Request body: free-form JSON object

### `experiments`

#### `DELETE` /api/experiments

_Bulk-clear the experiment store (optionally only one `source`). Useful to wipe scripted/test runs that land in the 'user' bucket._

Bulk-clear the experiment store (optionally only one `source`). Useful
to wipe scripted/test runs that land in the 'user' bucket.

Query parameters:
  - `source` string  default ``

#### `GET` /api/experiments

_Experiment store (#48): browse recorded results. `source` filters to 'agent' (LLM runs) or 'user' (UI/API runs); `start`/`end` (YYYY-MM-DD) filter by when the e_

Experiment store (#48): browse recorded results. `source` filters to
'agent' (LLM runs) or 'user' (UI/API runs); `start`/`end` (YYYY-MM-DD)
filter by when the experiment was recorded; ``limit`` is capped (hard
ceiling 1000 — ops hardening sweep). Scoped to the caller's partition.

Query parameters:
  - `symbol` string  default ``
  - `strategy` string  default ``
  - `metric` string  default `sharpe`
  - `limit` integer  default `200`
  - `source` string  default ``
  - `start` string  default ``
  - `end` string  default ``

#### `GET` /api/experiments/stats

_Experiment-store aggregates: totals by tool, symbol and source. Returns {n, by_tool, by_symbol, by_source, last_ts}._

Experiment-store aggregates: totals by tool, symbol and source.
Returns {n, by_tool, by_symbol, by_source, last_ts}.


#### `DELETE` /api/experiments/{eid}

_Delete one recorded experiment by id; 404 if not found._

Path parameters: `eid`

### `explain`

#### `GET` /api/explain

_"Why?" explainability panel (#11): every AI recommendation with a has-evidence flag. Returns {items, n, n_with_evidence, n_missing_evidence}; each item carries _

"Why?" explainability panel (#11): every AI recommendation with a
has-evidence flag. Returns {items, n, n_with_evidence, n_missing_evidence};
each item carries the idea id, symbol, side, confidence, rationale preview
and where it lives (plan/session). Empty stores return an empty list.


#### `GET` /api/explain/{idea_id}

_"Why?" breakdown for one recommendation (#11): the claim text, the ordered reasoning chain (tool steps that produced it), the cited sources with links, and the _

"Why?" breakdown for one recommendation (#11): the claim text, the
ordered reasoning chain (tool steps that produced it), the cited sources
with links, and the data snapshot (what was known / when). Missing ids
return a graceful `found: false` structure instead of an error.

Path parameters: `idea_id`

### `export`

#### `GET` /api/export/{kind}

_Export Kind_

Export a data store as CSV or JSON.

kind: plans | runs | journal | watchlists | events
format: csv (default, StreamingResponse text/csv) or json (list of row dicts)

Path parameters: `kind`
Query parameters:
  - `format` string  default `csv` — csv|json

### `ext`

#### `DELETE` /api/ext/{slug}

_Ext Root Dispatch_

Dispatch requests to an active plugin's root route.

Path parameters: `slug`

#### `GET` /api/ext/{slug}

_Ext Root Dispatch_

Dispatch requests to an active plugin's root route.

Path parameters: `slug`

#### `PATCH` /api/ext/{slug}

_Ext Root Dispatch_

Dispatch requests to an active plugin's root route.

Path parameters: `slug`

#### `POST` /api/ext/{slug}

_Ext Root Dispatch_

Dispatch requests to an active plugin's root route.

Path parameters: `slug`

#### `PUT` /api/ext/{slug}

_Ext Root Dispatch_

Dispatch requests to an active plugin's root route.

Path parameters: `slug`

#### `DELETE` /api/ext/{slug}/{path}

_Ext Path Dispatch_

Dispatch requests to an active plugin's dynamic HTTP router.

Path parameters: `slug`, `path`

#### `GET` /api/ext/{slug}/{path}

_Ext Path Dispatch_

Dispatch requests to an active plugin's dynamic HTTP router.

Path parameters: `slug`, `path`

#### `PATCH` /api/ext/{slug}/{path}

_Ext Path Dispatch_

Dispatch requests to an active plugin's dynamic HTTP router.

Path parameters: `slug`, `path`

#### `POST` /api/ext/{slug}/{path}

_Ext Path Dispatch_

Dispatch requests to an active plugin's dynamic HTTP router.

Path parameters: `slug`, `path`

#### `PUT` /api/ext/{slug}/{path}

_Ext Path Dispatch_

Dispatch requests to an active plugin's dynamic HTTP router.

Path parameters: `slug`, `path`

### `grading`

#### `GET` /api/grading/overview

_Plan grading overview: per-strategy hit rate, expectancy, avg R, total R and cumulative-R curves from graded (closed) plan ideas, plus an overall aggregate and _

Plan grading overview: per-strategy hit rate, expectancy, avg R, total R
and cumulative-R curves from graded (closed) plan ideas, plus an overall
aggregate and a per-plan rollup. Returns {strategies, plans, overall,
generated_at}. Never 500s — on any failure it returns empty analytics with
an error field.


#### `GET` /api/grading/plan/{plan_id}

_Grade a single saved plan's trade ideas: per-idea hit, R-multiple, MAE/MFE and outcome plus a summary. 404 if the plan doesn't exist; otherwise never 500s._

Grade a single saved plan's trade ideas: per-idea hit, R-multiple,
MAE/MFE and outcome plus a summary. 404 if the plan doesn't exist;
otherwise never 500s.

Path parameters: `plan_id`

### `health`

#### `GET` /api/health

_Server health: status, epoch time, Yahoo connectivity, cached symbol count, plus app version / uptime / data-cache freshness (ops hardening sweep)._

Server health: status, epoch time, Yahoo connectivity, cached symbol count,
plus app version / uptime / data-cache freshness (ops hardening sweep).


### `intraday`

#### `GET` /api/intraday/{symbol}

_Recent intraday OHLCV from Yahoo, persisted for replay (feature #59)._

Path parameters: `symbol`
Query parameters:
  - `period` string  default `5d`
  - `interval` string  default `15m`
  - `limit` integer

### `jobs`

#### `GET` /api/jobs

_List scheduled jobs (soonest first) with counts and the latest runs._

List scheduled jobs (soonest first) with counts and the latest runs.

Scoped to the caller's partition: their own jobs plus shared ones. The admin sees
everything. `recent_runs` is the page's activity feed and is capped at 20.

Query parameters:
  - `include_disabled` boolean  default `True`

#### `POST` /api/jobs

_Create a job. Validated by `jobs.schemas.build`, so the agent's tool and the UI cannot disagree about what is legal._

Create a job. Validated by `jobs.schemas.build`, so the agent's tool and the UI
cannot disagree about what is legal.

A `command` job executes plugin code on a timer and is therefore admin-only.

Request body — `JobWriteBody`:
  - `catch_up` boolean default `False`
  - `enabled` boolean default `True`
  - `job_kind` string default `report`
  - `max_runtime_s` integer default `1800`
  - `model` string default ``
  - `name` string default ``
  - `payload` object
  - `schedule_expr` string default `24h` — NYSE close example: week_end+30m.
  - `schedule_kind` string default `interval` — One of interval, cron, once, or market_close.
  - `skills` array<string>
  - `timezone` string default ``
  - `tool_allowlist` array<string>

#### `GET` /api/jobs/runs

_Recent runs across every visible job, newest first. `status` accepts a set._

Query parameters:
  - `limit` integer  default `50`
  - `status` string  default ``

#### `GET` /api/jobs/runs/{run_id}

_One run: status, duration, error, and the session it produced._

Path parameters: `run_id`

#### `POST` /api/jobs/seed

_Install the default desk schedule (Desk Run, guard check, funnel, weekly review)._

Install the default desk schedule (Desk Run, guard check, funnel, weekly review).

Body `{enabled?}` — created **disabled** unless enabled is true, because a fresh install
should not start spending model runs before the broker and policy are set up. Idempotent:
a job whose name already exists is left alone. (plan P2-7)

Request body: free-form JSON object

#### `DELETE` /api/jobs/{job_id}

_Soft-delete a job: it stops firing, the row and its runs survive._

Path parameters: `job_id`

#### `GET` /api/jobs/{job_id}

_One job plus its run history (newest first)._

Path parameters: `job_id`

#### `PUT` /api/jobs/{job_id}

_Edit a job. Changing the schedule re-anchors the cadence from now._

Path parameters: `job_id`
Request body — `JobWriteBody`:
  - `catch_up` boolean default `False`
  - `enabled` boolean default `True`
  - `job_kind` string default `report`
  - `max_runtime_s` integer default `1800`
  - `model` string default ``
  - `name` string default ``
  - `payload` object
  - `schedule_expr` string default `24h` — NYSE close example: week_end+30m.
  - `schedule_kind` string default `interval` — One of interval, cron, once, or market_close.
  - `skills` array<string>
  - `timezone` string default ``
  - `tool_allowlist` array<string>

#### `POST` /api/jobs/{job_id}/pause

_Pause a job. Its run history is untouched and `resume` recomputes the next fire._

Path parameters: `job_id`

#### `POST` /api/jobs/{job_id}/resume

_Resume a paused job, scheduling the next fire from now rather than from the past._

Path parameters: `job_id`

#### `POST` /api/jobs/{job_id}/run

_Fire a job immediately without moving its cadence. Returns the run id to poll._

Path parameters: `job_id`

#### `GET` /api/jobs/{job_id}/runs

_One job's run history, newest first (the append-only table)._

Path parameters: `job_id`
Query parameters:
  - `limit` integer  default `50`

### `journal`

#### `GET` /api/journal

_Trade journal (#44): list trades (latest first, capped via ``limit``) + stats computed over the full history._

Trade journal (#44): list trades (latest first, capped via ``limit``)
+ stats computed over the full history.

Query parameters:
  - `limit` integer  default `200`

#### `POST` /api/journal

_Record a closed trade in the journal; pnl and R-multiple are computed. Body {symbol, side, entry, exit, qty, risk?, date?, setup?, notes?}; returns the stored e_

Record a closed trade in the journal; pnl and R-multiple are computed.
Body {symbol, side, entry, exit, qty, risk?, date?, setup?, notes?};
returns the stored entry incl. the computed pnl and r_multiple.

Request body: free-form JSON object

#### `GET` /api/journal/insights

_Derive knowledge-base insights from the journal, and optionally add them to the agent's knowledge base so future briefs account for what works._

Derive knowledge-base insights from the journal, and optionally add them
to the agent's knowledge base so future briefs account for what works.


#### `DELETE` /api/journal/{tid}

_Delete a journal trade by id; 404 if not found._

Path parameters: `tid`

### `library`

#### `GET` /api/library

_List Strategies_


#### `POST` /api/library

_Save Strategy_

Create a saved strategy definition; optionally attach a performance
snapshot from metrics/equity provided by the caller.

Request body — `StrategySaveRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default ``
  - `equity` array<object>
  - `initial_capital` number default `100000.0`
  - `kind` string default `single`
  - `metrics` object
  - `name` string default ``
  - `rebalance` string default `monthly`
  - `slippage_bps` number default `0.0`
  - `snapshot` boolean default `True`
  - `start` string default ``
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string | null
  - `symbols` array<string>
  - `weights` object

#### `POST` /api/library/compare

_Compare Strategies_

Request body: free-form JSON object

#### `GET` /api/library/presets

_List Presets_

One-click strategy presets gallery (#16).


#### `POST` /api/library/presets/import

_Import Preset_

Import a preset as a named library entry (optionally with a live
backtest snapshot so the new entry starts with a track record).

Request body — `PresetImportRequest`:
  - `end` string default `2026-12-31`
  - `preset_id` string **required** — Preset id from GET /api/library/presets
  - `symbol` string default ``
  - `with_snapshot` boolean default `False`

#### `DELETE` /api/library/{sid}

_Delete Strategy_

Path parameters: `sid`

#### `GET` /api/library/{sid}

_Get Strategy_

Path parameters: `sid`

#### `POST` /api/library/{sid}/record

_Record Strategy_

Append a new performance snapshot to a saved strategy.

Path parameters: `sid`
Request body: free-form JSON object

### `macro`

#### `GET` /api/macro/snapshot

_Macro + sentiment gauges: FRED series + CNN Fear & Greed (cached, never 500)._


### `memos`

#### `GET` /api/memos

_List the caller's research memos (newest first) — the structured research-memo layer on top of plans/ideas (feature #5). Returns {memos: [{id, symbol, thesis, e_

List the caller's research memos (newest first) — the structured
research-memo layer on top of plans/ideas (feature #5). Returns
{memos: [{id, symbol, thesis, evidence_trail, catalysts, risks, sizing,
status, notes, plan_id, created_at, updated_at}]}.


#### `POST` /api/memos

_Create or update a research memo (idempotent by memo_id). Payload: id (omitted to create a new one), symbol, thesis, evidence_trail (list of citations/sources),_

Create or update a research memo (idempotent by memo_id). Payload: id
(omitted to create a new one), symbol, thesis, evidence_trail (list of
citations/sources), catalysts, risks, sizing, status, notes, plan_id.

Request body: free-form JSON object

#### `GET` /api/memos/research-health

_Research-health dashboard (#5): total memos, counts by status, stale memos (not updated in >= 7 days), and incomplete (pending) memos._

Research-health dashboard (#5): total memos, counts by status, stale
memos (not updated in >= 7 days), and incomplete (pending) memos.


#### `GET` /api/memos/{memo_id}

_Get a single research memo by id; 404 JSON when missing or not visible._

Path parameters: `memo_id`

#### `POST` /api/memos/{memo_id}/status

_Transition a memo's status to one of watch|research|active|dropped._

Path parameters: `memo_id`
Request body: free-form JSON object

### `meta`

#### `GET` /api/meta

_App metadata: version, data source, cache dir, universe/strategy counts. Returns {app, version, data_source, cache_dir, universe_size, strategies, freshness}._

App metadata: version, data source, cache dir, universe/strategy counts.
Returns {app, version, data_source, cache_dir, universe_size, strategies,
freshness}.


### `metrics`

#### `GET` /api/metrics

_Prometheus metrics (text format): uptime, module/plugin counts, request totals._


### `modules`

#### `GET` /api/modules

_Return enabled backend modules so the frontend sidebar hides disabled workspaces._


### `montecarlo`

#### `POST` /api/montecarlo

_Bootstrap Monte Carlo on the strategy's daily returns. Body {n_sims, horizon_days, initial_capital, ...}; returns terminal and drawdown percentiles, mean/median_

Bootstrap Monte Carlo on the strategy's daily returns.
Body {n_sims, horizon_days, initial_capital, ...}; returns terminal and
drawdown percentiles, mean/median/std final equity, prob_profit and
prob_loss_gt_20pct.

Request body — `MonteCarloRequest`:
  - `end` string default `2026-12-31`
  - `horizon_days` integer default `252`
  - `initial_capital` number default `100000.0`
  - `n_sims` integer default `200`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**

### `notify`

#### `GET` /api/notify/config

_Current channel plus whether its credential is set (never the credential itself)._


#### `PUT` /api/notify/config

_Update notification settings. Body: `{channel, telegram_bot_token?, telegram_chat_id?, notify_webhook_url?, notify_ntfy_topic?}`._

Update notification settings. Body: `{channel, telegram_bot_token?, telegram_chat_id?,
notify_webhook_url?, notify_ntfy_topic?}`.

An absent or empty secret keeps the stored value (same rule as the Alpaca keys) so switching
channel cannot erase a token.

Request body: free-form JSON object

#### `POST` /api/notify/plan/{plan_id}

_Send a plan as a notification with **Approve** buttons (plan P3-4)._

Send a plan as a notification with **Approve** buttons (plan P3-4).

Each executable idea gets a signed, single-use, 2-hour token that names the exact idea and
quantity; the button posts to `/api/execution/approve/{token}`. Non-executable ideas are
listed with their rejection reason and get no button.

Body `{mode?: "paper"|"live", dry_run?: boolean}` — dry_run renders the digest but sends
nothing (useful from the CLI).

Path parameters: `plan_id`
Request body: free-form JSON object

#### `GET` /api/notify/telegram/chat

_Find the chat id from the bot's recent updates (review: setup friction)._

Find the chat id from the bot's recent updates (review: setup friction).

Telegram's `chat not found` is almost always "the bot was never started", and the id copied
from somewhere else looks just as plausible. This reads the newest chat that has messaged the
bot, so the wizard can fill the id it has actually seen. It returns chat metadata only — never
message text — and it does not confirm (offset) the updates.


#### `GET` /api/notify/telegram/messages

_The transport ledger: every inbound and outbound Telegram message (review: bot logging)._

The transport ledger: every inbound and outbound Telegram message (review: bot logging).

Newest first. This is the audit view for "what did the bot receive and what did it send"; the
conversation itself lives on the Research session. Intended for the operator and tests, and it
never returns the bot token.

Query parameters:
  - `chat_id` string  default ``
  - `limit` integer  default `100`

#### `POST` /api/notify/telegram/poll

_Run one Telegram `getUpdates` pass._

Run one Telegram `getUpdates` pass.

This is the no-public-URL transport: a home box behind NAT cannot receive a webhook, so the
app can pull updates instead. Messages are queued for the per-chat worker and approvals are
handled inline. The background loop starts automatically when a token + chat id are set
(disable with `AXIOM_TELEGRAM_POLLING=0`).

Body `{timeout_s?}`. A missing bot token is a 400, not an empty success.

Request body: free-form JSON object

#### `POST` /api/notify/telegram/webhook

_Telegram callback endpoint for the Approve buttons (plan P3-4)._

Telegram callback endpoint for the Approve buttons (plan P3-4).

Fails closed: the `X-Telegram-Bot-Api-Secret-Token` header must match the configured
`telegram_webhook_secret`, and the chat must be the configured one. Anything else is a 403 —
an open callback URL would be an unauthenticated trading endpoint.

Request body: free-form JSON object

#### `POST` /api/notify/test

_Send a real test message through the configured channel._


### `options`

#### `POST` /api/options/scenario

_Options scenario P&L + payoff diagram (#41). Body: {spot, days_to_expiry, legs:[...], rate?}._

Request body: free-form JSON object

#### `GET` /api/options/{symbol}/analytics

_IV analytics snapshot: put/call ratios, max pain, IV smile, ATM IV._

Path parameters: `symbol`
Query parameters:
  - `expiry` string required
  - `spot` number
  - `force` boolean  default `False`

#### `GET` /api/options/{symbol}/chain

_Call + put chain for one expiry._

Path parameters: `symbol`
Query parameters:
  - `expiry` string required
  - `force` boolean  default `False`

#### `GET` /api/options/{symbol}/expiries

_Available option expiry dates for a symbol._

Path parameters: `symbol`

#### `GET` /api/options/{symbol}/iv-rank

_IV rank vs the symbol's own snapshot history (#58)._

Path parameters: `symbol`
Query parameters:
  - `lookback` integer  default `365`

#### `POST` /api/options/{symbol}/snapshot

_Persist a daily IV snapshot for a symbol (#58) — the raw material for IV rank and term structure._

Persist a daily IV snapshot for a symbol (#58) — the raw material for
IV rank and term structure.

Path parameters: `symbol`

#### `GET` /api/options/{symbol}/term-structure

_ATM IV term structure from the latest snapshot (#58)._

Path parameters: `symbol`

### `other`

#### `GET` /metrics

_Root Metrics_

Loopback Prometheus scrape endpoint outside /api/* (Nginx blocks /metrics externally).


### `paper`

#### `GET` /api/paper

_List paper-trading entries (strategy vs live comparison). Returns {entries: [{id, symbol, strategy, cash, qty, avg_cost, paper_equity, unrealized_pnl, drift_vs__

List paper-trading entries (strategy vs live comparison).
Returns {entries: [{id, symbol, strategy, cash, qty, avg_cost,
paper_equity, unrealized_pnl, drift_vs_backtest, ...}]}.


#### `POST` /api/paper/sync

_Re-sync every paper entry against the latest close / live quotes. Returns {entries} with refreshed paper_equity, unrealized_pnl and backtest drift for each trac_

Re-sync every paper entry against the latest close / live quotes.
Returns {entries} with refreshed paper_equity, unrealized_pnl and
backtest drift for each tracked strategy.


#### `POST` /api/paper/track

_Paper-trade a strategy (#67): track its intended position, fill signal changes at the close, mark against live quotes, compare vs the backtest._

Paper-trade a strategy (#67): track its intended position, fill signal
changes at the close, mark against live quotes, compare vs the backtest.

Request body: free-form JSON object

#### `DELETE` /api/paper/{pid}

_Untrack (remove) a paper-trading entry; 404 if not found._

Path parameters: `pid`

### `patterns`

#### `GET` /api/patterns/{symbol}

_Pattern recognition (feature #12): swing highs/lows, support/resistance trendlines, head & shoulders, and flags per timeframe, plus cross-timeframe alignment si_

Pattern recognition (feature #12): swing highs/lows, support/resistance
trendlines, head & shoulders, and flags per timeframe, plus cross-timeframe
alignment signals. Fetch via the cached data layer (no network).
Query: timeframes (1d,1w,1mo), limit (max bars per tf, capped at 2000).
Returns analyze_symbol output; graceful empty dict when data is missing.

Path parameters: `symbol`
Query parameters:
  - `timeframes` string  default `1d,1w` — comma-separated: 1d,1w,1mo
  - `limit` integer  default `800` — max bars per timeframe

### `plans`

#### `GET` /api/plans

_List research plans (newest first) with idea counts and latest eval, capped via ``limit`` (default 50, hard ceiling 1000 — ops hardening sweep). Returns {plans:_

List research plans (newest first) with idea counts and latest eval,
capped via ``limit`` (default 50, hard ceiling 1000 — ops hardening sweep).
Returns {plans: [{id, date, kind, title, symbol, n_ideas, report_preview,
session_id, latest_evaluation}]}.

Scoped to the caller's memory partition (P1-4): their own plans plus the shared
and pre-partition ones. Anonymous or auth-off callers see everything, and every
plan written before partitioning reads as ``legacy``, so nothing is hidden
until records are actually given a bucket.

Query parameters:
  - `limit` integer  default `50`

#### `POST` /api/plans

_Create a standalone research plan (market report + trade ideas) — the "analyst writes it, app keeps it ready" deliverable._

Create a standalone research plan (market report + trade ideas) — the
"analyst writes it, app keeps it ready" deliverable.

Request body: free-form JSON object

#### `GET` /api/plans/calibration

_Confidence calibration (#8): across all plans' simulated evaluations, measure whether the LLM's `confidence` (high/medium/low) actually predicts outcomes — hit _

Confidence calibration (#8): across all plans' simulated evaluations,
measure whether the LLM's `confidence` (high/medium/low) actually predicts
outcomes — hit rate + avg return per confidence bucket.


#### `POST` /api/plans/diff

_Brief-diffing (#69): compare two plans and report what changed in the trade ideas and report. If only `a` is given, diff it against the newest._

Brief-diffing (#69): compare two plans and report what changed in the
trade ideas and report. If only `a` is given, diff it against the newest.

Request body: free-form JSON object

#### `POST` /api/plans/evaluate-history

_Run the historical open→close evaluation for every past plan that lacks one._

Run the historical open→close evaluation for every past plan that lacks one.

"Past" means the plan's own date is before today; today's plans are left for
the live path. A plan counts as evaluated when it already has an evaluation
for its plan date, so re-running is idempotent. Cached bars are used (no
network), which is what makes a backfill of hundreds of plans practical.

Body: ``{limit?: int, dry_run?: bool}``. Returns per-plan results.

Request body: free-form JSON object

#### `DELETE` /api/plans/{pid}

_Delete a saved research plan by id; 404 if not found or not yours._

Delete a saved research plan by id; 404 if not found or not yours.

Same `can_manage` policy as sessions and learnings: own bucket or admin.

Path parameters: `pid`

#### `GET` /api/plans/{pid}

_Full saved plan: market_report, trade_plan ideas and evaluations. Returns the whole plan document; 404 if the plan doesn't exist or belongs to another user._

Full saved plan: market_report, trade_plan ideas and evaluations.
Returns the whole plan document; 404 if the plan doesn't exist or belongs to another user.

Path parameters: `pid`
Query parameters:
  - `research_export` boolean  default `False`

#### `GET` /api/plans/{pid}/evidence

_Per-idea evidence trail for a research plan (audit view, read-only): each idea's idea_id + the tool steps that support it (step_id, tool, source URL), plus thos_

Per-idea evidence trail for a research plan (audit view, read-only):
each idea's idea_id + the tool steps that support it (step_id, tool, source
URL), plus those resolved steps. Also returns structured coverage
{trailed, missing, coverage_pct} and check pass|warn. Old plans without
stamped ids get them derived from position; 404 if the plan doesn't exist.

Path parameters: `pid`

#### `POST` /api/plans/{pid}/simulate

_Hypothetical-execution backtest of a plan (the 'would this plan have made money?' check). For each idea: enter at the given date's OPEN, exit at that date's CLO_

Hypothetical-execution backtest of a plan (the 'would this plan have
made money?' check). For each idea: enter at the given date's OPEN, exit at
that date's CLOSE (live quote if date=today, cached OHLC otherwise). Reports
per-idea return, stop/target hits (intraday), vs SPY, and stores the result
on the plan as an evaluation for later lookback.

Path parameters: `pid`
Request body: free-form JSON object

#### `POST` /api/plans/{pid}/validate

_Revalidate a saved plan's trade ideas against live prices + trend (the 'does yesterday's plan still make sense?' check). Each idea gets a status: OK / NEAR STOP_

Revalidate a saved plan's trade ideas against live prices + trend
(the 'does yesterday's plan still make sense?' check). Each idea gets a
status: OK / NEAR STOP / STOPPED / NEAR TARGET / NO QUOTE, plus distance
from entry/stop/target and a 20-day EMA trend read.

Path parameters: `pid`

#### `POST` /api/plans/{plan_id}/evaluate

_Evaluate a plan's trade ideas vs realized history (decision-outcome loop)._

Evaluate a plan's trade ideas vs realized history (decision-outcome loop).

Body optional {min_age_days}. Runs evaluate_plan_outcomes + reflect_on_outcome
per outcome; returns the updated outcomes. 404 if plan missing; 500 JSON on
failure (never a traceback). Lazy imports inside the function.

Path parameters: `plan_id`
Request body: free-form JSON object

#### `GET` /api/plans/{plan_id}/outcomes

_Get evaluated outcomes for a plan's trade ideas (decision-outcome loop)._

Get evaluated outcomes for a plan's trade ideas (decision-outcome loop).

Returns {plan_id, outcomes: [...]}; 404 JSON if the plan doesn't exist.
Lazy imports so missing deps never break import time.

Path parameters: `plan_id`

### `plugins`

#### `GET` /api/plugins

_List installed extension plugins plus registry availability._

List installed extension plugins plus registry availability.

Merges the on-disk inventory (``plugin.json`` per package) with the live
loader registry: when the loader has loaded anything, ``enabled`` reflects
actual liveness; otherwise it falls back to the ``.disabled.txt`` state.
Registry status is served from the last sync verdict or a cheap HEAD probe
(never heavy network work).


#### `GET` /api/plugins/mcp-tools

_List read-only plugin tools explicitly opted into dynamic MCP export._


#### `POST` /api/plugins/reload

_Hot-reload every installed plugin through the ext loader._

Hot-reload every installed plugin through the ext loader.

Runs a fresh ``loader.load_all`` over ``plugins/`` (disabled entries are
skipped by the loader itself). Individual load failures land in ``failed``
while the rest still reload.


#### `POST` /api/plugins/sync

_Pull plugin packages from the configured registry index._

Pull plugin packages from the configured registry index.

No-op returning ``ok: true`` when no remote registry is configured;
otherwise downloads + extracts new/updated packages into ``plugins/``.
Per-entry failures are reported in ``failed`` (by slug), not raised.

Query parameters:
  - `force` boolean  default `False`

#### `GET` /api/plugins/ui-nav

_Return enabled plugins that expose declarative UI panels for the sidebar._


#### `POST` /api/plugins/{slug}/commands/{command}

_Invoke a read-only plugin command opted into MCP export (never allows mutating commands)._

Path parameters: `slug`, `command`

#### `POST` /api/plugins/{slug}/disable

_Disable a plugin and unload it from the live process._

Path parameters: `slug`

#### `POST` /api/plugins/{slug}/enable

_Enable a plugin: remove it from .disabled.txt and (re)load it live._

Path parameters: `slug`

#### `GET` /api/plugins/{slug}/routes

_List dynamically mounted HTTP routes for an active plugin._

Path parameters: `slug`

#### `GET` /api/plugins/{slug}/settings

_Return a plugin's settings schema and current values (secrets masked)._

Path parameters: `slug`

#### `PUT` /api/plugins/{slug}/settings

_Validate and update a plugin's settings (admin-only; secrets redacted in audit)._

Path parameters: `slug`

#### `GET` /api/plugins/{slug}/ui

_Return the validated declarative UI specification for an active plugin._

Path parameters: `slug`
Query parameters:
  - `view` string | null

#### `POST` /api/plugins/{slug}/verify

_Run the isolated subprocess verifier on an installed plugin and record its status._

Path parameters: `slug`
Query parameters:
  - `strict` boolean  default `False`

### `portfolio`

#### `GET` /api/portfolio/allocation

_Bucket allocation versus the policy bands, open risk, and manual core suggestions._

Bucket allocation versus the policy bands, open risk, and manual core suggestions.

`equity` is the account NAV (defaults to ledger value + cash); `fx_cad_usd` converts the
CAD external rows; `trades_this_week` feeds the soft pace signal.

Query parameters:
  - `equity` number | null
  - `fx_cad_usd` number  default `1.0`
  - `trades_this_week` integer  default `0`

#### `POST` /api/portfolio/backtest

_Multi-symbol portfolio backtest with rebalancing._

Request body — `PortfolioRequest`:
  - `commission_pct` number default `0.0`
  - `end` string default `2026-12-31`
  - `initial_capital` number default `100000.0`
  - `rebalance` string default `monthly`
  - `risk_params` object
  - `sizing_mode` string default `fixed_fraction`
  - `sizing_params` object
  - `slippage_bps` number default `0.0`
  - `start` string default `2000-01-01`
  - `strategy` string **required**
  - `strategy_params` object
  - `symbols` array<string> **required**
  - `weights` object

#### `POST` /api/portfolio/construction

_Portfolio construction engine (#24): Markowitz max-Sharpe, risk-parity, inverse-vol and equal weight vectors from strategy/asset return series._

Portfolio construction engine (#24): Markowitz max-Sharpe, risk-parity,
inverse-vol and equal weight vectors from strategy/asset return series.

Request body — `PortfolioConstructionRequest`:
  - `end` string default `2026-12-31`
  - `l2_gamma` number default `0.1` — covariance shrinkage intensity (0 = raw cov, 1 = diagonal)
  - `rf` number default `0.0`
  - `start` string default `2000-01-01`
  - `symbols` array<string> **required**

#### `GET` /api/portfolio/graduation

_The paper → live graduation checklist (plan P4-3)._

The paper → live graduation checklist (plan P4-3).

Returns `{ready_for_live, items: [{key, label, ok, detail}], manual: [...]}`. The manual
items (a restart tested mid-session, a backup restored) are not machine-checkable and are
listed rather than faked.


#### `POST` /api/portfolio/import

_Import an external broker's holdings as read-only ledger rows (the Questrade path)._

Import an external broker's holdings as read-only ledger rows (the Questrade path).

Body `{broker?, positions: [{symbol, qty, avg_cost?, currency?, bucket?}]}` — also
accepts a raw CSV string in `csv` (headers are matched case-insensitively, so a Questrade
positions export can be pasted as-is). Imported rows count toward NAV and the bucket
bands and are never ordered.

Request body: free-form JSON object

#### `PUT` /api/portfolio/nav/cash-flows/{day}

_Record reconciled net cash flows for the interval ending on an existing NAV snapshot._

Path parameters: `day`
Request body — `NavCashFlows`:
  - `active_flow` number **required**
  - `household_flow` number **required**
  - `reference` string **required**

#### `GET` /api/portfolio/policy

_The portfolio policy (buckets, risk budget, cadence, instruments, execution mode)._

The portfolio policy (buckets, risk budget, cadence, instruments, execution mode).

Returns the stored policy for the caller, merged over the shipped defaults, plus the
prompt-ready `description` a brief embeds.


#### `PUT` /api/portfolio/policy

_Patch the portfolio policy. A partial body merges; bands are normalised if inverted._

Patch the portfolio policy. A partial body merges; bands are normalised if inverted.

Body is any subset of the policy document (e.g. `{"risk": {"max_open_risk_pct": 3}}`).
Returns the stored policy and its prompt description.

Request body: free-form JSON object

#### `GET` /api/portfolio/positions

_Ledger positions (the link between an idea, its orders and its fills)._

Ledger positions (the link between an idea, its orders and its fills).

`status=all` returns closed rows too. Each row carries the bucket, thesis, planned stop
and target, realised P&L and R multiple, plus `tradable` (false = imported external
holding, e.g. the Questrade core sleeve, which is never ordered).

Query parameters:
  - `status` string  default `open`
  - `symbol` string  default ``
  - `limit` integer  default `200`

#### `POST` /api/portfolio/positions-mark

_Mark-to-market a manual position book against live quotes (#27, #30)._

Mark-to-market a manual position book against live quotes (#27, #30).

Body: {"positions": [{"symbol", "qty", "avg_cost"}], "base_currency": "USD"}
Positions quoted in other currencies (e.g. CAD for .TO) are converted to
the base currency with a live FX rate, so a multi-currency book sums to a
single number.

Request body: free-form JSON object

#### `PATCH` /api/portfolio/positions/{ledger_id}

_Update a ledger row's metadata (bucket, thesis, invalidation, planned stop/target)._

Update a ledger row's metadata (bucket, thesis, invalidation, planned stop/target).

Not a way to edit quantities or prices: those are facts from the broker. A `bucket` that
is not core/satellite/speculative is refused.

Path parameters: `ledger_id`
Request body: free-form JSON object

#### `GET` /api/portfolio/readiness

_Could this instance actually trade today? (review #2 Q5-5)_

Could this instance actually trade today? (review #2 Q5-5)

Separate from `/api/health` (is the process alive): keys per mode, broker reachability,
options approval, bar freshness, the desk schedule and open reconciliation issues. A check that
cannot be evaluated reports `ok: null` with the reason, never a pass.


#### `GET` /api/portfolio/scoreboard

_Household and active-sleeve return versus the policy's benchmark (Q5-1)._

Household and active-sleeve return versus the policy's benchmark (Q5-1).

Every rate carries its `n` and the window length; a short window is labelled, not presented as
skill. The active sleeve is only split out when the NAV snapshots carry bucket values.


#### `GET` /api/portfolio/setups

_Realised per-setup scorecard from closed ledger rows (plan P5-1)._

Realised per-setup scorecard from closed ledger rows (plan P5-1).

`win_rate` always comes with a Wilson 95% interval and its `n`; a setup with n < 20 is marked
`small_sample`, and one with n >= 20 and negative expectancy is `demoted` (the funnel stops
proposing it).

Query parameters:
  - `days` integer  default `365`

#### `GET` /api/portfolio/shadows

_Ideas the desk proposed and that were never executed (review #2 Q5-2)._

Ideas the desk proposed and that were never executed (review #2 Q5-2).

A scoreboard over taken trades alone cannot say whether the funnel's filters earn their keep.
Each shadow is later marked against real bars with the OMS's own stop/target/horizon rules, so
the comparison is like-for-like. `summary` carries the aggregate; `items` the rows.

Query parameters:
  - `status` string | null  — open|evaluated
  - `limit` integer  default `200`

#### `POST` /api/portfolio/shadows/evaluate

_Mark open shadow ideas against cached bars (no network, no order)._

Mark open shadow ideas against cached bars (no network, no order).

Body `{limit?}`. Ideas whose entry/stop/target are missing or whose symbol has no cached bars
are left open rather than guessed at.

Request body: free-form JSON object

#### `POST` /api/portfolio/size

_Preview the deterministic size + policy verdict for ONE idea (no order is sent)._

Preview the deterministic size + policy verdict for ONE idea (no order is sent).

Body `{idea: {...}, equity?, price?, premium?}`. Returns the computed size, the risk in
dollars and % of NAV, and every policy check, so the UI can show "qty 35, $375 at risk,
R:R 2.1" before anything is approved.

Request body: free-form JSON object

#### `GET` /api/portfolio/stance

_The current allocation stance (Offense/Neutral/Defense) and its targets (Q2-7)._

The current allocation stance (Offense/Neutral/Defense) and its targets (Q2-7).

Read-only: it reports the stored stance and today's evidence, without advancing the
three-session confirmation (the Desk Run does that).


#### `POST` /api/portfolio/sync

_Reconcile the ledger with the Alpaca account (read-only; nothing is ordered)._

Reconcile the ledger with the Alpaca account (read-only; nothing is ordered).

Body `{mode?: "paper"|"live"}`. Returns the summary plus `unprotected` symbols (a
tradable position with a planned stop and no live stop leg) and
`ledger_missing_at_broker`, so a mismatch is visible rather than silently repaired.

Request body: free-form JSON object

#### `GET` /api/portfolio/tax-report

_Compute US FIFO/wash-sale or Canadian ACB/superficial-loss tax report from the ledger._

Query parameters:
  - `jurisdiction` string  default `us` — us|ca
  - `year` integer | null
  - `fx_rate` number  default `1.38`

#### `GET` /api/portfolio/ticker-context/{symbol}

_Review dated saved decisions and research memos for one ticker._

Path parameters: `symbol`
Query parameters:
  - `plan_id` string | null
  - `idea_id` string | null

#### `GET` /api/portfolio/weekly-review

_The deterministic Friday review (review #2 Q4-3): sections plus rendered markdown._

The deterministic Friday review (review #2 Q4-3): sections plus rendered markdown.

Trades against budget, P&L by bucket and setup, the scoreboard, the shadow comparison,
reconciliation issues and order-intent refusals. An LLM may add interpretation, but these
numbers are computed — a review whose arithmetic came from prose is not a review.


### `profile`

#### `GET` /api/profile/{symbol}

_Static profile for a symbol: fundamentals (EPS, revenue, P/E…) + sector/classification._

Path parameters: `symbol`
Query parameters:
  - `fundamentals` boolean  default `True`
  - `sector` boolean  default `True`

### `prompts`

#### `GET` /api/prompts

_Every prompt the app can send, with its active version and whether a human has edited it (``customized``). Version 0 is always the shipped built-in._

Every prompt the app can send, with its active version and whether a human
has edited it (``customized``). Version 0 is always the shipped built-in.


#### `GET` /api/prompts/bundle

_The resolved active set and its combined hash._

The resolved active set and its combined hash.

This hash is stamped on every session and plan, which is what lets a published
report state exactly which prompt set produced it.


#### `GET` /api/prompts/export

_The whole active prompt set, for a publication appendix or a code review._

The whole active prompt set, for a publication appendix or a code review.

Includes the built-in body alongside the active one so a diff is possible
without the database.

Query parameters:
  - `format` string  default `json` — json|markdown

#### `GET` /api/prompts/{template_id}

_One prompt: the shipped built-in, the active body, both hashes, the declared placeholders and the full version history._

One prompt: the shipped built-in, the active body, both hashes, the declared
placeholders and the full version history.

Path parameters: `template_id`

#### `POST` /api/prompts/{template_id}

_Publish a new version of a prompt (and make it active by default)._

Publish a new version of a prompt (and make it active by default).

The body is stored **verbatim** — it is the artifact being published, so
normalising it would make the record a lie. Request body:
``{body, change_note?, activate?(default true)}``

Path parameters: `template_id`
Request body: free-form JSON object

#### `POST` /api/prompts/{template_id}/activate

_Switch which version is in force (``version: 0`` restores the built-in)._

Path parameters: `template_id`
Request body: free-form JSON object

#### `GET` /api/prompts/{template_id}/diff

_A line-level unified diff between two versions of one prompt._

Path parameters: `template_id`
Query parameters:
  - `a` integer required — from version (0 = built-in)
  - `b` integer required — to version

#### `POST` /api/prompts/{template_id}/preview

_Render a candidate body **without publishing it**._

Render a candidate body **without publishing it**.

Request body: ``{body?}`` (defaults to the active body) and ``{vars?}``
(defaults to built-in sample values). Returns the rendered text, the
placeholders that had no value, and the byte size — the cheapest way to see
what an edit actually produces.

Path parameters: `template_id`
Request body: free-form JSON object

#### `POST` /api/prompts/{template_id}/reset

_Point the template back at the shipped built-in._

Point the template back at the shipped built-in.

The published versions stay in the history on purpose: an audit trail that
loses the version it superseded is not an audit trail.

Path parameters: `template_id`

#### `POST` /api/prompts/{template_id}/test-run

_Run the **real pipeline** on a candidate body, against the mock provider._

Run the **real pipeline** on a candidate body, against the mock provider.

Preview tells you how an edit renders; this tells you what the pipeline does
with it. It publishes the candidate as a non-active version first (so the run
is reproducible from its version number), runs one mock session, and reports
the session id — then leaves the active version alone, because a test is not a
publish.

No network is involved: the mock provider's replies are canned, and the tools
it calls are real but read only the local cache.

Path parameters: `template_id`
Request body: free-form JSON object

#### `DELETE` /api/prompts/{template_id}/versions

_Drop every published version, returning the template to the shipped one._

Path parameters: `template_id`

#### `GET` /api/prompts/{template_id}/versions

_Version history, newest first, with the immutable built-in last._

Path parameters: `template_id`

#### `GET` /api/prompts/{template_id}/versions/{version}

_One version's body (version 0 is the shipped built-in)._

Path parameters: `template_id`, `version`

### `quotes`

#### `POST` /api/quotes

_Live quote board (yfinance fast_info) for arbitrary symbols._

Request body: free-form JSON object

### `report`

#### `GET` /api/report/performance

_Investor-style performance report (feature #16): headline returns, CAGR, benchmark vs SPY, trade stats, max drawdown, P&L attribution and a monthly returns tabl_

Investor-style performance report (feature #16): headline returns, CAGR,
benchmark vs SPY, trade stats, max drawdown, P&L attribution and a monthly
returns table over monthly / quarterly / YTD / all-time windows.

Reads the Alpaca equity curve (same source as the Drawdown dashboard), the
trade journal, saved plans (for attribution) and cached SPY history. Never
500s — returns a graceful structured payload with a ``note`` when any data
source is missing or unavailable.

Query parameters:
  - `period` string  default `monthly`
  - `paper` boolean | null

### `retirement`

#### `POST` /api/retirement

_Retirement goal solver (#15): required return / DCA + bootstrap MC probability using the symbol's long-run return distribution._

Retirement goal solver (#15): required return / DCA + bootstrap MC
probability using the symbol's long-run return distribution.

Request body — `RetirementRequest`:
  - `end` string default `2026-12-31`
  - `goal_amount` number **required** — target portfolio value at retirement
  - `initial_capital` number default `0.0`
  - `monthly_contribution` number default `0.0`
  - `n_sims` integer default `400`
  - `start` string default `2000-01-01`
  - `symbol` string **required**
  - `target_annual_return` number | null
  - `years` number **required** — years until retirement

### `risk`

#### `GET` /api/risk/correlation

_Hedge-fund-style risk monitor (feature #21): correlation heatmap of open positions, net sector exposure, and single-name % concentration caps._

Hedge-fund-style risk monitor (feature #21): correlation heatmap of open
positions, net sector exposure, and single-name % concentration caps.

Reads open positions + equity via Alpaca and computes:
  - ``position_summary``: per-position exposure with >20% single-name alerts
  - ``sector_exposure``: per-sector aggregates with >30% concentration alerts
  - ``correlation_matrix``: pairwise Pearson over the last ``days`` bars
  - ``high_correlations``: pairs above 0.8 (with direction)
  - ``concentration_alerts``: combined name + sector breaches
When Alpaca is not configured (or data is missing) it returns a graceful
structure with a ``note`` instead of erroring — never a 500.

Query parameters:
  - `days` integer  default `60`

#### `POST` /api/risk/precheck

_Run the pre-trade risk gate for a proposed trade (#4)._

Run the pre-trade risk gate for a proposed trade (#4).

Body {symbol, side, qty?, entry, stop?, target?, risk_pct?, risk_usd?,
account_value?, instrument?, multiplier?} with side 'long'|'short'. The ticket
sends its own `account_value` (or `equity`) and `risk_usd` so the suggested
quantity is sized against the account the user is looking at, not a larger
broker balance; `instrument="option_*"` (or `multiplier=100`) prices the premium
as the max loss. `risk_pct` = % of equity to risk per trade.
Returns {pass, checks: [{rule, severity, status, message}], suggested_qty}.
severity 'block' = do not trade; 'warn' = proceed with caution. pass is
False only when a block check fails. Never 500s: every Alpaca fetch is
isolated, so the gate still answers (with limited checks) when the
brokerage is not configured or unreachable.

Request body: free-form JSON object

#### `GET` /api/risk/stressbook

_Stress-test the CURRENT open book (feature #22): run the built-in default scenarios (broad market -10%, SPY -5%, sector beta hit -8%, risk-off -15%, all stops g_

Stress-test the CURRENT open book (feature #22): run the built-in
default scenarios (broad market -10%, SPY -5%, sector beta hit -8%,
risk-off -15%, all stops gap through) against today's open positions and
project the P&L impact in $ and % of equity.

Reads the live Alpaca book (positions + equity) via the existing data
layer. Returns ``{book, equity, scenarios, expected_shortfall, note,
generated_at}``. When Alpaca is not configured or there are no open
positions, returns a graceful empty payload — never a 500.

Query parameters:
  - `paper` boolean | null

#### `POST` /api/risk/stressbook

_Evaluate CUSTOM stress scenarios against the CURRENT open book (feature #22). Body ``{paper, scenarios: [...]}`` — each string is parsed best-effort (e.g. "SPY _

Evaluate CUSTOM stress scenarios against the CURRENT open book
(feature #22). Body ``{paper, scenarios: [...]}`` — each string is parsed
best-effort (e.g. "SPY -5%", "crash -20%", "all stops gap through") and
projected onto today's positions. Same graceful-empty contract as the GET.

Request body — `StressBookRequest`:
  - `paper` boolean | null
  - `scenarios` array<string> — Custom stress scenario descriptions to evaluate against the live book (e.g. 'SPY -5%', 'crash -20%', 'all stops gap through').

### `runs`

#### `GET` /api/runs

_List Runs_

Saved backtest runs (store order preserved; capped via ``limit``, hard
ceiling 1000 — ops hardening sweep).

Query parameters:
  - `limit` integer  default `200`

#### `POST` /api/runs

_Save Run_

Request body — `RunSaveRequest`:
  - `benchmark_symbol` string | null
  - `data_coverage` object
  - `end` string **required**
  - `equity` array<object>
  - `metrics` object
  - `name` string default ``
  - `start` string **required**
  - `strategy` string **required**
  - `strategy_params` object
  - `symbol` string **required**

#### `DELETE` /api/runs/{run_id}

_Delete Run_

Path parameters: `run_id`

#### `GET` /api/runs/{run_id}

_Get Run_

Path parameters: `run_id`

### `scores`

#### `GET` /api/scores

_AI Stock Score (Kavout-Kai-style composite, 1-99) for one or many symbols. Query: symbols (optional, comma-separated; default = cached universe). Returns {score_

AI Stock Score (Kavout-Kai-style composite, 1-99) for one or many symbols.
Query: symbols (optional, comma-separated; default = cached universe).
Returns {scores: {symbol: {score, momentum, trend, volatility, volume, factors}},
generated_at}. Symbols without enough data get score None and are skipped
gracefully; the endpoint never 500s.

Query parameters:
  - `symbols` string  — Comma-separated symbols; defaults to the cached universe.

### `screener`

#### `POST` /api/screener

_Factor screen over cached symbols: momentum, trend, RSI, fundamentals. Body {symbols?, lookback}; returns {rows, count} with momentum (1m/3m/1y), volatility, 20_

Factor screen over cached symbols: momentum, trend, RSI, fundamentals.
Body {symbols?, lookback}; returns {rows, count} with momentum (1m/3m/1y),
volatility, 200-MA trend and fundamental factors from cached profiles.

Request body — `ScreenerRequest`:
  - `lookback` integer default `252`
  - `symbols` array<string>

### `search`

#### `GET` /api/search

_Global search across plans, experiments, memos, journal and runs._

Global search across plans, experiments, memos, journal and runs.

- Reads each store at request time (no writes).
- Case-insensitive substring match on the relevant fields per kind.
- When q looks like a symbol (1-6 uppercase letters) exact symbol matches rank first,
  then title matches, then body matches.
- Malformed or missing sources are skipped gracefully (never 500).
- Empty q returns empty results (count 0). Limit is capped at 50.

Query parameters:
  - `q` string  default `` — Keyword or symbol to search (case-insensitive; all-uppercase 1-6 chars = symbol)
  - `limit` integer  default `20` — Max results (capped at 50)

### `shares`

#### `GET` /api/shares/{share_id}

_Fetch a shared read-only research report by share id. Returns {id, ts, title, report, critique, provider}; 404 if not found._

Fetch a shared read-only research report by share id.
Returns {id, ts, title, report, critique, provider}; 404 if not found.

Path parameters: `share_id`

### `shortlocate`

#### `POST` /api/shortlocate

_Short-locate & borrow check for a list of symbols (#26)._

Short-locate & borrow check for a list of symbols (#26).

Body {symbols: ["SPY","TSLA"], paper?: bool}. Returns per-symbol
{symbol, shortable, borrow_fee_bp, recall_risk, reg_sho, note} plus a
{locatable, hard_to_borrow, not_locateable} summary. Borrow fees are a
documented realized-vol heuristic (labelled) — Alpaca's free tier has no
real-time borrow data; shortable is the locate source of truth and recall
risk is True when a name is not shortable. Never 500s: unconfigured or
unreachable brokerage yields a graceful empty locate.

Request body — `ShortLocateRequest`:
  - `paper` boolean | null — Override the brokerage mode (paper/live); defaults to the configured mode
  - `symbols` array<string> **required** — Symbols to run a short-locate on (comma/space/newline separated in the UI)

#### `GET` /api/shortlocate/{symbol}

_Single-symbol short-locate convenience wrapper around POST /api/shortlocate._

Path parameters: `symbol`
Query parameters:
  - `paper` boolean | null

### `skills`

#### `GET` /api/skills

_List the skill library: slug, description, source, tags and whether it is enabled._

List the skill library: slug, description, source, tags and whether it is enabled.

`source` filters builtin/local/marketplace, `tag` matches one tag, `enabled`
accepts `true`/`false` (anything else = both). Reads the index only, so it is cheap
enough for the page to poll.

**The first call on a fresh database refreshes.** The index is a catalogue of files,
and the package ships builtins, so an empty index with a non-empty builtin root means
"never scanned", not "no skills" — reporting zero there made `axiom skills` look broken
on a clean install until something else happened to refresh.

Query parameters:
  - `source` string  default ``
  - `tag` string  default ``
  - `enabled` string  default ``

#### `POST` /api/skills/refresh

_Rescan both skill roots and reconcile the index (the file is the truth)._

Rescan both skill roots and reconcile the index (the file is the truth).

A file that fails to parse does not remove its last good row; it is reported in
`errors` so a half-saved edit cannot silently delete a working skill.


#### `DELETE` /api/skills/{slug}

_Remove a user skill by moving it to `.trash` — recoverable, never unlinked._

Remove a user skill by moving it to `.trash` — recoverable, never unlinked.

A builtin cannot be deleted (the package is read-only); disable it instead.

Path parameters: `slug`

#### `GET` /api/skills/{slug}

_One skill in full: frontmatter, procedure body, requirements, files, preflight._

Path parameters: `slug`

#### `POST` /api/skills/{slug}

_Create or update a skill._

Create or update a skill.

Three shapes, in order of precedence:

* `text` — replace the whole document.
* `body` + optional `description`/`tags`/`allowed_tools`/`discoverable` — the editor
  path: the frontmatter is merged server-side and re-rendered, so the page never has
  to hand-write YAML (one renderer, no drift).
* `body` alone — replace only the procedure.

Writing a *builtin* requires `fork: true`, which copies it into the user root first —
the package is read-only.

Path parameters: `slug`
Request body — `SkillWriteBody`:
  - `allowed_tools` array<string> | null
  - `body` string default ``
  - `description` string | null
  - `discoverable` boolean | null
  - `fork` boolean default `False`
  - `note` string default ``
  - `tags` array<string> | null
  - `text` string default ``

#### `POST` /api/skills/{slug}/disable

_Disable a skill without deleting it. A disabled skill cannot be activated._

Path parameters: `slug`

#### `POST` /api/skills/{slug}/enable

_Enable a skill (including a builtin, whose override lives in the index)._

Path parameters: `slug`

#### `GET` /api/skills/{slug}/files/{path}

_Read one bundled reference file (traversal-checked, 200 KB cap)._

Path parameters: `slug`, `path`

#### `POST` /api/skills/{slug}/rollback

_Write an old version back as the new current version (history stays append-only)._

Path parameters: `slug`
Request body — `RollbackBody`:
  - `note` string default ``
  - `version` integer **required**

#### `GET` /api/skills/{slug}/versions

_Version history, newest first (metadata only — bodies are fetched on rollback)._

Path parameters: `slug`

### `strategies`

#### `GET` /api/strategies

_List all registered backtest strategies (built-ins + plugin-loaded). Returns {strategies: [...]} with name/params/metadata per strategy._

List all registered backtest strategies (built-ins + plugin-loaded).
Returns {strategies: [...]} with name/params/metadata per strategy.


#### `GET` /api/strategies/plugins

_Strategy plugin system (#47): list/load drop-in strategy files._


#### `POST` /api/strategies/plugins

_Generate a strategy plugin from a template (#47/#50)._

Generate a strategy plugin from a template (#47/#50).

Admin-only: a strategy plugin is Python imported into the app process.

Request body: free-form JSON object

### `strategy`

#### `POST` /api/strategy/parse

_Parse a plain-English strategy description into a machine-readable spec._

Parse a plain-English strategy description into a machine-readable spec.

Body: {"text": "buy SPY when RSI(14) < 30 and price above the 200-day SMA,
sell when RSI > 70, target 5%, stop 3%"}.
Returns {"ok", "spec": {entry, exit, target, stop, notes}, "error", "warnings"}.

Request body: free-form JSON object

#### `POST` /api/strategy/run

_Parse a strategy description and run a backtest through the engine._

Parse a strategy description and run a backtest through the engine.

Body: {"text": "..."} or {"spec": {...}, "symbols": ["SPY"], "start",
"end", "initial_capital", "commission_pct", "slippage_bps"}.
Returns {"ok", "spec", "warnings", "result": {metrics, equity_curve,
trades, monthly, yearly, underwater, regimes}, "symbol", "error"}.

Request body: free-form JSON object

### `surveillance`

#### `GET` /api/surveillance

_Behavioral surveillance (feature #25): deterministic rule-based report of trading-behavior leaks from the journal._

Behavioral surveillance (feature #25): deterministic rule-based report
of trading-behavior leaks from the journal.

Auto-detects revenge trading (new trade within 60 min of a loss),
overtrading on losing days, and winners cut early (small-R exits) with
concrete evidence rows. Returns {generated_at, window_days, stats,
signals, summary, note}. Never 500s — returns a graceful empty payload
when the journal is empty or unreadable.

Query parameters:
  - `days` integer  default `30`
  - `paper` boolean | null

### `symbols`

#### `GET` /api/symbols

_List symbols that are cached locally (ready to backtest)._


#### `POST` /api/symbols/resolve

_Resolve Symbol_

Return cached-or-universe metadata for an arbitrary symbol.

Request body: free-form JSON object

### `system`

#### `GET` /api/system/health

_One-call status of the whole desk: uptime, data freshness, connectivity, paper/broker, scheduler._


#### `GET` /api/system/logs

_Read the in-process log ring: the traceback behind a failed background run._

Read the in-process log ring: the traceback behind a failed background run.

Newest last. `level` is a minimum (`warning` = warning and worse), `logger` is a
prefix (`axiom.agent` catches its children), `q` is a case-insensitive substring
over the message and the traceback. Lines are redacted before they are buffered, so
this endpoint cannot publish a secret a provider echoed in an error body.

Returns `{enabled, count, capacity, entries:[{ts, level, logger, message, exc}]}`.
Empty `entries` is a normal answer when the ring is disabled (`AXIOM_LOG_RING=0`)
or nothing has been logged since boot.

Query parameters:
  - `n` integer  default `200`
  - `level` string  default ``
  - `logger` string  default ``
  - `q` string  default ``

### `tca`

#### `GET` /api/tca/orders

_Per-order Transaction Cost Analysis rows for recent filled orders._

Per-order Transaction Cost Analysis rows for recent filled orders.

Each row compares the fill price to the arrival price and the day's VWAP
(slippage $ and bps). Uses Alpaca filled orders; bar data comes from the
local intraday cache (falling back to daily bars). Never 500s — returns an
empty list when there is nothing to analyze.

Query parameters:
  - `days` integer  default `30`
  - `paper` boolean | null

#### `GET` /api/tca/overview

_TCA overview: aggregate slippage across recent filled orders._

TCA overview: aggregate slippage across recent filled orders.

Returns {orders_analyzed, total_filled_value, total_slippage,
avg_slippage_bps, by_symbol, by_side, generated_at}. Pulls filled orders
from Alpaca and analyzes as many as have bar data. Never 500s — returns an
empty structure when there are no orders.

Query parameters:
  - `days` integer  default `30`
  - `paper` boolean | null

### `today`

#### `GET` /api/today

_Everything the Today page needs: mode/halt, NAV, bucket allocation, position flags, the pace signal, and the newest desk plan._

Everything the Today page needs: mode/halt, NAV, bucket allocation, position flags,
the pace signal, and the newest desk plan.

Never 500s on a broker problem: unavailable sections come back empty with a `notes` entry,
because a landing page that fails closed is worse than one that says "Alpaca is not
configured".

Query parameters:
  - `fx_cad_usd` number | null

### `universe`

#### `GET` /api/universe

_The master symbol catalog, keyed by symbol._

The master symbol catalog, keyed by symbol.

Every entry carries its metadata: ``{symbol, name, region, group, asset_class, tier,
sector, currency}``. ``tier=core`` is seeded on first boot; ``extended`` is fetched
lazily the first time a strategy or backtest asks for it.


### `unusual`

#### `GET` /api/unusual

_Unusual activity / smart-money signals (feature #13) for watchlist or cached-universe symbols._

Unusual activity / smart-money signals (feature #13) for watchlist or
cached-universe symbols.

Flags volume spikes vs each symbol's own history (block-trade footprint),
big single-day moves with volume confirmation, unusual options flow (IV
rank >= 80 or an ATM IV spike vs the symbol's own snapshot history) when
options data exists, and news spikes / strong sentiment from the news
pipeline. Query: ``days`` (1..365, default 30), ``symbols`` (comma-
separated, optional — defaults to watchlist symbols, then the cached
universe) and ``paper`` (unused, symmetry). Returns {generated_at,
window_days, signals: [{symbol, volume_spike, day_move, options_flow,
news, score, top_reason}], summary, note}. Every source degrades to empty
sections or an empty report with a note — never a 500.

Query parameters:
  - `days` integer  default `30`
  - `symbols` string  default ``
  - `paper` boolean | null

### `voice`

#### `GET` /api/voice/briefing

_Voice briefing (#15): latest morning brief read aloud. Returns {ok, audio_url, format, brief_source, brief_date, note, text_preview}; ok=false with a note when _

Voice briefing (#15): latest morning brief read aloud. Returns
{ok, audio_url, format, brief_source, brief_date, note, text_preview};
ok=false with a note when no brief or audio is available. Audio is cached
per brief, so polling this endpoint does not re-run TTS (see /refresh).


#### `GET` /api/voice/briefing/audio

_Serve the synthesized briefing audio file (MP3/WAV), or 404 with JSON detail when no audio exists yet._

Serve the synthesized briefing audio file (MP3/WAV), or 404 with JSON
detail when no audio exists yet.


#### `GET` /api/voice/briefing/refresh

_Re-synthesize the latest morning brief to audio (#15). Returns the same payload as GET /api/voice/briefing (fresh synthesis each call)._

Re-synthesize the latest morning brief to audio (#15). Returns the
same payload as GET /api/voice/briefing (fresh synthesis each call).


#### `POST` /api/voice/briefing/refresh

_Re-synthesize the latest morning brief to audio (#15). Returns the same payload as GET /api/voice/briefing (fresh synthesis each call)._

Re-synthesize the latest morning brief to audio (#15). Returns the
same payload as GET /api/voice/briefing (fresh synthesis each call).


### `watchlists`

#### `GET` /api/watchlists

_List the caller's watchlists plus shared/heritage ones. Returns {watchlists: [{name, symbols, color, created_at}]}. Never 500s._

List the caller's watchlists plus shared/heritage ones.
Returns {watchlists: [{name, symbols, color, created_at}]}. Never 500s.


#### `POST` /api/watchlists

_Create a watchlist. Body: {name: str, symbols?: [str], color?: str}. Returns the watchlist. Creating an existing name returns it unchanged. Never 500s._

Create a watchlist.
Body: {name: str, symbols?: [str], color?: str}. Returns the watchlist.
Creating an existing name returns it unchanged. Never 500s.

Request body: free-form JSON object

#### `DELETE` /api/watchlists/{name}

_Delete a watchlist by name. Returns {deleted: bool}. Never 500s._

Path parameters: `name`

#### `GET` /api/watchlists/{name}/alerts

_Evaluate AI triggers + scores for every symbol in a watchlist. Returns {name, symbols: [{symbol, price, score, alerts: [trigger...]}]}, where each alert is {tri_

Evaluate AI triggers + scores for every symbol in a watchlist.
Returns {name, symbols: [{symbol, price, score, alerts: [trigger...]}]},
where each alert is {trigger, level, message}. Never 500s.

Path parameters: `name`

#### `POST` /api/watchlists/{name}/rename

_Rename a watchlist. Body: {new_name: str}. Returns the renamed watchlist. Never 500s._

Path parameters: `name`
Request body: free-form JSON object

#### `POST` /api/watchlists/{name}/symbols

_Add a symbol to a watchlist. Body: {symbol: str}. Returns the updated watchlist. Never 500s._

Add a symbol to a watchlist.
Body: {symbol: str}. Returns the updated watchlist. Never 500s.

Path parameters: `name`
Request body: free-form JSON object

#### `DELETE` /api/watchlists/{name}/symbols/{symbol}

_Remove a symbol from a watchlist. Returns the updated watchlist. Never 500s._

Path parameters: `name`, `symbol`

