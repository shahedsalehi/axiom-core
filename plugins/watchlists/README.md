# watchlists (Reference Plugin)

Minimal CRUD example demonstrating:

- Namespaced key-value storage via `ctx.kv`
- Dynamic FastAPI routes via `routes(ctx)` (`/api/ext/watchlists/*`)
- Declarative pure-Python UI (`stat_grid`, `table`, `form`, `row_actions`)
- Read-only MCP tool export (`watchlists_ext_list`) alongside a mutating tool (`watchlists_ext_add`)

## Permissions

- `files.write` — read/write plugin KV namespace
- `routes.mount` — mount `/api/ext/watchlists/*`
- `ui.panel` — render at `/ext/watchlists`
- `agent.tools` — register declared tools

## Verify & Enable

```bash
axiom plugin verify watchlists --strict
axiom plugin enable watchlists
```
