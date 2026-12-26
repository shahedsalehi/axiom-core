# Axiom Extension Plugins & Authoring Harness (v2)

Axiom's plugin system lets you extend the research desk with pure-Python packages—without touching Core code or rebuilding the frontend. Every plugin uses **Manifest v2** (`plugin.json`), runs behind explicit capability declarations, can opt into the same **evidence-receipt & claim-linter** contract as built-in tools, and passes an isolated **subprocess verification harness** before installation.

> **Security reality check:** Python plugins execute in the backend server process. Capability permissions are a **cooperative intent, audit, and Axiom-API boundary**—not an OS-level sandbox. Installing a plugin is equivalent to `pip install`. Always review code and verification receipts before enabling. See [SECURITY-MODEL.md](SECURITY-MODEL.md).

---

## Manifest v2 (`plugins/<slug>/plugin.json`)

```json
{
  "schema_version": 2,
  "slug": "earnings_calendar",
  "version": "1.0.0",
  "description": "Forward earnings date estimates with evidence receipts.",
  "entrypoint": "earnings_calendar:EarningsCalendarPlugin",
  "tier": "reference",
  "license": "MIT",
  "permissions": ["data.provider", "routes.mount", "ui.panel", "agent.tools"],
  "allowed_hosts": [],
  "settings_schema": {
    "window_days": {"type": "integer", "default": 30, "min": 1, "max": 180, "label": "Lookahead days"},
    "api_key": {"type": "string", "default": "", "secret": true, "label": "Optional API key"}
  },
  "tools": [
    {
      "name": "earnings_ext_lookup",
      "description": "Return provider earnings date estimates.",
      "command": "lookup_estimates",
      "parameters": {"type": "object", "properties": {"symbols": {"type": "array"}}},
      "mutates": false,
      "mcp_export": true,
      "evidence": {
        "kind": "event",
        "symbol_field": "symbol",
        "metric_field": "event_type",
        "value_field": "estimate_date",
        "unit": "iso_date",
        "as_of_field": "checked_at",
        "calibrated": true
      }
    }
  ],
  "ui": {
    "label": "Earnings Calendar",
    "icon": "calendar-days",
    "views": [{"id": "upcoming", "title": "Upcoming Estimates", "data_endpoint": "GET /upcoming"}]
  }
}
```

| Field | Notes |
| --- | --- |
| `schema_version` | `1` (legacy) or `2` (current). |
| `tier` | `core` \| `optional` \| `reference` \| `experimental`. |
| `allowed_hosts` | Bare hostnames permitted for `ctx.http` when `http.outbound` is granted. |
| `settings_schema` | Validated settings stored in SQLite `ext_plugin_settings`. `secret: true` fields are masked on read and redacted in logs. |
| `tools[].mutates` | Defaults to `true` (safe by default). |
| `tools[].mcp_export` | Defaults to `false`. Dynamic MCP exports **only** tools with `mutates: false` AND `mcp_export: true`. |
| `tools[].evidence` | Declares typed `EvidencePacket` extraction (`metric`, `series`, `event`, `filing`, `simulation`). |

---

## SDK & `PluginContext` v2 (`app.ext.sdk`)

Decorators and hooks available on `Plugin` subclasses:

- `@hook("event.name")` — subscribe to event-bus events (requires `events.subscribe`).
- `@command("name", permission="...")` — invocable command returning a JSON-safe dict.
- `@strategy(name=..., label=..., params_schema=...)` — registers a `Strategy` subclass into the backtest engine (requires `strategy.register` or `backtest.run`). Unregistered cleanly on unload.
- `@data_provider("name", kind="bars|quotes|news|fundamentals|events|macro")` — registers a read-only adapter (requires `data.provider`). `bars`, `quotes`, and `news` are wired into `fetcher.py` and `news.py` with automatic fallback to built-in sources. See `plugins/tiingo_data/` for a complete reference implementation.
- `@job("id", schedule="cron|interval", expr="...", trading_days_only=False)` — registers a scheduled job definition, **always created disabled** (requires `jobs.register`).
- `routes(self, ctx) -> APIRouter | None` — mounted dynamically at `/api/ext/{slug}/*` with zero server restart (requires `routes.mount`). Core auth middleware protects `/api/ext/*` automatically.
- `ui_spec(self, ctx) -> dict | None` — declarative pure-Python UI rendered at `/ext/{slug}` (requires `ui.panel`).
- `on_settings_changed(self, ctx)` — called after an admin updates settings via `/api/plugins/{slug}/settings`.

Sanctioned `PluginContext` helpers:

- `ctx.config` — validated settings dict loaded from `ext_plugin_settings`
- `ctx.kv` — namespaced SQLite JSON key-value store (`get`, `set`, `delete`, `list_keys`; requires `files.write` for mutations)
- `ctx.http` — wraps Axiom's audited `http_client` and enforces `http.outbound` + `allowed_hosts`
- `ctx.read_bars(symbol, start=..., end=..., interval="1d")` — read-only cached bars (requires `market_data.read`)
- `ctx.record_evidence(packet)` — persist a typed `EvidencePacket` (requires `agent.tools`)
- `ctx.current_user(request)` / `ctx.require_admin(request)` — auth helpers for `routes()`

---

## Declarative UI Blocks (`/ext/[slug]`)

Plugins never ship JavaScript or Svelte bundles. Return a validated `ui_spec` composed from 8 allowlisted block types rendered with Axiom's design system:

| Block `type` | Purpose |
| --- | --- |
| `stat_grid` | KPI cards (`gain`, `loss`, `warn`, `info`, `neutral`) |
| `table` | Data table with formatting and `row_actions` |
| `chart` | ECharts JSON option rendered via `Chart.svelte` |
| `markdown` | Sanitized Markdown (DOMPurify; raw `<script>` rejected) |
| `form` | Typed inputs posting to a relative plugin route |
| `action_bar` | Button group invoking relative plugin routes |
| `alert` | Semantic callout (`info`, `warn`, `error`, `success`) |
| `tabs` | Tabbed layout nesting any block above (max depth 4) |

---

## Evidence Receipts & Claim Linter Integration

When a plugin tool declares `tools[].evidence`, `capabilities.invoke()` automatically:

1. Extracts typed `EvidencePacket` records (`symbol`, `metric`, `value`, `unit`, `observed_at`, `available_at`, `source`, `calibrated`).
2. Computes a canonical SHA-256 digest over the payload and persists the row in `ext_evidence_packets`.
3. Attaches `_evidence_ids` and `_sha256` to the tool result (plus `_epistemic_note` when `calibrated: false`).

`claimlinter.verify_ext_evidence()` verifies digest integrity, unit mismatches (`USD` vs `points`), cross-ticker mismatches, and uncalibrated values cited as observed facts. `provenance.analyze_provenance()` classifies receipt-backed numbers as `VERIFIED_RECEIPT`.

---

## Subprocess Verification Harness (`app.ext.verifier`)

Every draft passes through an isolated subprocess with stripped secret env vars, a temporary SQLite DB, and `AXIOM_BROKER=fake`:

1. **`manifest`** — Manifest v2 schema, slug/dir match, unknown/high-risk permission flags.
2. **`ast_audit`** — flags private Core imports (`app.main`, `app.core.db`, `app.execution`, etc.), direct HTTP clients bypassing `ctx.http`, `eval`/`exec`/`os.system` (`--strict` turns warnings into errors).
3. **`ruff`** — lint check.
4. **`pytest`** — executes `test_*.py` in isolation.
5. **`contracts`** — lifecycle (`setup`/`teardown`), declarative `ui_spec` validation against mounted routes, and an **8-cutoff causal/no-lookahead prefix invariance test** (`n = 119, 118, 117, 115, 110, 105, 100, 95`) for every `@strategy`.

Passes emit `verification_receipt.json` containing the canonical `sha256_tree` digest. In chat, the authoring harness (`plugin_draft_init` → `plugin_draft_write` → `plugin_verify` → `plugin_dry_run` → `plugin_propose_install`) **refuses** to propose installation unless the live staging tree matches a passing receipt. Editing any file invalidates the receipt automatically. Approved installs always land **disabled**.

---

## `axiom plugin` CLI

```sh
axiom plugin list
axiom plugin new my_tool --template tool|strategy|provider|ui
axiom plugin verify data_cache/ext_staging/my_tool --strict --write-receipt
axiom plugin install path/to/plugin_or_zip
axiom plugin enable <slug>
axiom plugin disable <slug>
axiom plugin reload
axiom plugin config <slug> [set key=value]
axiom plugin remove <slug>
```

---

## Dynamic MCP Export

`axiom_mcp` computes its live tool list dynamically:

- When neither the `econ` module nor `axiom_economy` plugin is active, `/api/econ/*` tools are omitted (zero 404s).
- Enabled plugins exposing `mutates: false` and `mcp_export: true` tools are appended automatically with mandatory epistemic provenance text in `description` and `_provenance` in every response.
