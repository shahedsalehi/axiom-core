# Axiom Core

![License: MIT](https://img.shields.io/badge/license-MIT-blue)
![Python: 3.13+](https://img.shields.io/badge/python-3.13%2B-3776AB)
![Svelte: 5](https://img.shields.io/badge/frontend-Svelte%205-FF3E00)
![Tests: 3,130+ passing](https://img.shields.io/badge/tests-3%2C130%2B%20passing-22c55e)
![Zero-key quickstart](https://img.shields.io/badge/quickstart-no%20API%20keys-6366f1)

**A self-hosted, verifiable quantitative research desk** — built to stop LLM research workflows from hallucinating numbers, leaking lookahead bias, or mutating trading state without an audit trail.

Built for the owner's own workflow, it also ships **disabled-by-default plugins** for a secondary **personal swing-trading desk** (`axiom_broker_desk`) and optional **remote-assisted paper-trade approvals** (e.g., via Telegram, with live trading unarmed by default). Keep the research desk lean, enable only what you want, or fork freely.

[Why Axiom?](#why-axiom-is-different) · [60-Second Tour](#try-it-in-60-seconds-no-api-keys) · [Architecture](#architecture) · [Plugins & Harness](docs/PLUGINS.md) · [Reproduce a backtest](docs/reproduce-a-swing-backtest.md) · [API reference](docs/API.md)

![Axiom Core walkthrough — Research Plans, NVDA Stock Research, Economy Simulator Brief, Chat Workspace, and Plugin Harness](docs/axiom-core-tour.gif)

---

## Why Axiom is different

| Common failure mode in AI finance tools | How Axiom handles it |
| --- | --- |
| **Hallucinated numbers in prose** | Every data tool can emit a typed `EvidencePacket` with a canonical SHA-256 digest (`ext_evidence_packets`). The claim linter checks integrity, unit mismatches (`USD` vs `points`), cross-ticker reuse, and uncalibrated values cited as facts. |
| **Silent lookahead bias** | Next-open fills use prior-session ATR for sizing. Every `@strategy` plugin automatically runs an **8-cutoff causal prefix invariance test** (`n = 119, 118, 117, 115, 110, 105, 100, 95`) inside an isolated subprocess. |
| **Kitchen-sink sprawl** | Core stays focused on the research desk. Optional domain, reference, and experimental modules ship **disabled by default** in `plugins/.disabled.txt` (`axiom_economy` ships enabled so the macro simulator works out of the box and can be disabled anytime). |
| **Unsafe AI-generated code** | Agent-authored plugins live in isolated staging (`data_cache/ext_staging/`), pass AST import audit + Ruff + pytest + contract checks with stripped secrets, and **cannot be proposed for install** without a matching `sha256_tree` verification receipt. Approved installs always land disabled. |
| **Unbounded trading automation** | `axiom_broker_desk` requests `broker.paper` only by default. Live trading requires an explicit `broker.live` grant plus a 30-day arming record. Sizing comes from the risk budget, never the LLM. |

---

## Try it in 60 seconds (no API keys)

Fresh installs automatically seed **4 real, grounded showcase reports** (`examples/demo_showcase.json` via `AXIOM_SEED_DEMO=1`) — an **Economy Simulator Macro Briefing**, **NVDA Stock Research** (100% grounded), **Morning Brief**, and **Weekly Research Brief** — so you can explore the full desk immediately before connecting an LLM or broker.

1. **Reproduce the hand-checked synthetic backtest** (next-open entry/exit, exact commissions, zero-trade comparison):
   ```sh
   python examples/reproduce_backtest.py
   ```
2. **Verify and enable a reference plugin** (runs manifest audit, AST scan, Ruff, pytest, and contract probes in a subprocess):
   ```sh
   axiom plugin verify watchlists --strict
   axiom plugin enable watchlists
   ```
3. **Inspect the pre-loaded showcase reports & plugins**:
   Open `http://127.0.0.1:5173/plans` to read all 4 seeded briefs with claim-linter receipts, `/chat` for the 2-column `/` slash-command workspace, `/ext/axiom_economy` for the active Economy Simulator plugin, and `/plugins` to click **Verify** on any plugin card or toggle plugins live without restarting.

## Showcase Screenshots

| Pre-Loaded Research Plans | NVDA Grounded Stock Report |
| --- | --- |
| ![Research Plans showing 4 seeded briefs](docs/screenshots/plans-showcase.png) | ![NVDA Stock Research report with 100% grounded metrics](docs/screenshots/stock-report.png) |
| **Independent Critic: Risk & Caveats** | **Economy Reports — Hybrid DSGE-ABM Macro Scenarios** |
| ![Independent critic reviewing strengths, risks, caveats, unsupported claims, and data gaps](docs/screenshots/critic-review.png) | ![Economy Reports page showing simulated macro scenario briefing](docs/screenshots/economy-reports.png) |
| **Chat Workspace (`/` Commands)** | **Manifest v2 Plugin Harness** |
| ![Two-column Chat workspace](docs/screenshots/chat-workspace.png) | ![Plugin Harness with Economy Simulator enabled](docs/screenshots/plugins-harness.png) |

*(Also see the [Economy Simulator Panel](docs/screenshots/economy-simulator.png) and the [Plan-View Economy Brief](docs/screenshots/economy-report.png).)*

---

## Architecture

```mermaid
flowchart LR
    UI["Svelte 5 Web UI / CLI / MCP"] --> API["FastAPI Core (Auth, Audit, SQLite v54)"]
    API --> DATA["Parquet Bar Cache + Read-Only DuckDB"]
    API --> ENGINE["Backtest & Robustness Engine"]
    API --> AGENT["Research Agent + Claim Linter"]
    AGENT --> EV["SHA-256 EvidencePacket Store"]
    API --> EXT["Plugin Harness (/api/ext/* & /ext/[slug])"]
    EXT --> VER["Subprocess Verifier (AST, Ruff, pytest, Causal Test)"]
    EXT -. "opt-in (disabled by default)" .-> OPT["14 Plugins (axiom_broker_desk, axiom_economy, ...)"]
    API --> EXP["Versioned Research Export (JSON)"]
```

---

## Quickstart (Docker)

Install Docker with Compose v2. From the repository directory on Linux, create the bind mount directories as your regular user and supply that user's IDs to the image build.

```sh
mkdir -p data_cache backend/data_cache/raw backend/data_cache/intraday
export AXIOM_UID="$(id -u)" AXIOM_GID="$(id -g)"
```

Build and start the desk, then create the first administrator:

```sh
docker compose up -d --build --wait
docker compose exec backend python -m app.core.create_user admin --must-change
```

Open [the local desk](http://127.0.0.1:5173), log in as `admin`, and set a new password when prompted. The containers listen on loopback by default and start without model or broker credentials. Follow the [operations guide](docs/operations.md) for backups, recovery, and port overrides (`AXIOM_WEB_PORT`, `AXIOM_API_PORT`).

---

## What ships in Core

| Capability | What you can inspect |
| --- | --- |
| Research runs | Single-ticker **`/stock-research`** deep dives, report, competing interpretations, caveats, claim linter, and saved Plans |
| Interactive Chat | Two-column **`/chat`** workspace with streaming collapsible tool traces, conversation search, and `/` slash commands (`/stock`, `/verdict`, `/backtest`, `/compare`, `/dive`, `/morning`, `/export`) |
| Backtesting & analytics | Next-open fills, prior-ATR sizing, costs, dividend cash, walk-forward, sweeps, Monte Carlo |
| Data & storage | Parquet bar cache, read-only DuckDB catalog, SQLite WAL state (schema v54, tuned for concurrent sessions), pluggable `@data_provider` hook with `yfinance` fallback |
| Local multi-GPU scaling | Comma-separated OpenAI-compatible `base_url` pooling with session-sticky KV-cache affinity (`AXIOM_MAX_CONCURRENT_SESSIONS`) |
| Plugin harness | Manifest v2 SDK, dynamic `/api/ext/{slug}/*` proxy, declarative `/ext/[slug]` UI host, live **Verify** receipt endpoint, `axiom plugin` CLI |
| Research export | Versioned research document at `GET /api/plans/{pid}?research_export=true` |

## Optional plugins

| Tier | Plugins | Notes |
| --- | --- | --- |
| **Reference** *(disabled)* | `watchlists`, `earnings_calendar`, `momentum_strategy`, `tiingo_data` | Teaching templates covering `ctx.kv` CRUD, `@data_provider` (`bars`, `quotes`, `news` + Tiingo Starter/Commercial adapter with `yfinance` fallback), evidence receipts, and causal `@strategy` verification (all pass `--strict`). |
| **Optional** *(disabled except `axiom_economy`)* | `axiom_economy` *(enabled)*, `axiom_broker_desk`, `axiom_options`, `axiom_crypto`, `axiom_journal`, `axiom_workflows` | Hybrid macro simulator (`calibrated: false`, enabled by default), personal swing-trading desk (with Telegram paper-trade approvals; no `broker.live` grant), Black-Scholes pricer, crypto pairs, journal/memos, and multi-agent debate workflows. |
| **Experimental** | `shortlocate`, `voice`, `surveillance`, `unusual`, `day_desk` | Honest, inspectable examples rendered via declarative `/ext/<slug>` panels (`day_desk` fails closed to `status: "unknown"` without a verified snapshot). |

See [the plugin guide](docs/PLUGINS.md), [security model](docs/SECURITY-MODEL.md), [worked example](docs/reproduce-a-swing-backtest.md), [contributing](CONTRIBUTING.md), [changelog](CHANGELOG.md), and [security reporting instructions](SECURITY.md).

## License

Axiom Core is available under the [MIT License](LICENSE). Dependencies retain their own licenses. See [third-party notices](THIRD_PARTY_NOTICES.md).
