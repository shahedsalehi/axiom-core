# Axiom Core security model

Core ships as a single-operator, self-hosted desk. Compose publishes both host ports on loopback and enables authentication. Keep the backend private when placing a TLS reverse proxy in front of the desk. Configure the public web origin explicitly if you change the deployment boundary. Local deployment settings and backup handling are in the [operations guide](operations.md).

## Runtime boundaries

| Surface | Behavior |
| --- | --- |
| HTTP sessions | Local accounts use password authentication. Administrator operations include managing users and restoring backups. |
| Trading | Paper and live credentials are separate. Live trading requires both configuration and arming. The order management service applies policy checks and records order intent and ledger events. |
| Provider traffic | The desk uses its configured market-data and model providers to run requested workflows. The mock model path needs no provider key. Web search, article retrieval, notifications and broker features can contact external services when enabled or used. |
| Files | Transactional data is stored in SQLite. DuckDB reads analytical price caches. Backups can include research, provider configuration and account records. |
| Extensions | Local plugins execute Python within the backend process. Review plugin code and its origin before enabling it. Treat the plugin directory as executable code. |

## Plugin capability & authoring boundaries (v2)

In-process Python plugins share the server interpreter. Capability tokens in `plugin.json` are a **cooperative intent, audit, and Axiom-API boundary**—not an OS-level sandbox.

- **Explicit capability tokens (`app.core.permissions.PERMISSIONS`):** `events.subscribe`, `events.publish`, `market_data.read`, `files.write`, `backtest.run`, `strategy.register`, `data.provider`, `agent.tools`, `routes.mount`, `ui.panel`, `jobs.register`, `http.outbound`, `broker.paper`, `broker.live`.
- **Outbound HTTP:** `ctx.http` wraps the audited `http_client` and refuses URLs whose hostname is not listed in manifest `allowed_hosts`.
- **Broker separation:** `axiom_broker_desk` requests `broker.paper` only by default. `broker.live` never bypasses the global 30-day arming record or the kill switch.
- **Secret masking:** Settings marked `secret: true` in `settings_schema` are encrypted when `AXIOM_SECRET_KEY` is configured, masked (`••••last4`) on `GET /api/plugins/{slug}/settings`, preserved on masked echo-backs, and redacted from audit logs.
- **Staging & subprocess verification:** AI-authored plugins are written to `data_cache/ext_staging/<slug>/` (path-traversal locked, `.env` writes refused), verified by `app.ext.verifier` inside a subprocess with stripped secret environment variables and a temporary database, and blocked from `plugin_propose_install` unless the canonical SHA-256 tree digest matches a passing `verification_receipt.json`. Approved installs always land **disabled**.
- **MCP export gate:** Dynamic MCP export requires `mutates: false` **and** explicit `mcp_export: true`. Mutating tools are never exported by default.

Core runs with one backend process. Process-local coordination covers job execution, research runs, and plugin loading. Keep that constraint when configuring a host.

Use the [security reporting instructions](../SECURITY.md) for suspected vulnerabilities.
