# Third-party notices

Axiom Core is distributed under the [MIT License](LICENSE). Its dependencies
retain their own licences. Python dependency declarations are in
`pyproject.toml` and the frontend resolution is in `web/package-lock.json`.

## Runtime (Python)

| Package | Licence | Used for |
|---|---|---|
| fastapi | MIT | HTTP API |
| uvicorn | BSD-3-Clause | ASGI server |
| pydantic | MIT | request/response models |
| pandas | BSD-3-Clause | dataframes, the backtest engine |
| numpy | BSD-3-Clause and licenses for bundled components | numerics |
| scipy | BSD-3-Clause | statistics and optimisation |
| pyarrow | Apache-2.0 | parquet engine for the bar cache |
| duckdb | MIT | read-only analytics over parquet |
| yfinance | Apache-2.0 | optional market-data fetch |
| requests | Apache-2.0 | HTTP (through one seam, `app/data/http_client.py`) |
| edge-tts | LGPL-3.0 with a separately MIT-licensed module per its notice | optional voice briefings (dynamic import) |
| trafilatura | Apache-2.0 | article extraction |
| vaderSentiment | MIT | sentiment scoring |
| python-multipart | Apache-2.0 | multipart parsing for backup restore (`UploadFile`) |
| croniter | MIT | five-field cron with DST (the job scheduler) |
| httpx | BSD-3-Clause | CLI, MCP, and HTTP contract tests |

## Development

| Package | Licence |
|---|---|
| pytest | MIT |
| pytest-timeout | MIT |
| ruff | MIT |

## Frontend (`web/`)

| Package | Licence |
|---|---|
| Svelte, SvelteKit, its static adapter and Vite plugin | MIT |
| vite | MIT |
| Tailwind CSS, its Vite plugin, tailwind-merge, tailwind-variants, tw-animate-css | MIT |
| echarts | Apache-2.0 |
| shadcn-svelte primitives, Bits UI | MIT |
| lucide icons | ISC |
| svelte-sonner, mode-watcher, cn, clsx | MIT |
| marked | MIT |
| DOMPurify | MPL-2.0 OR Apache-2.0 |
| @internationalized/date, TypeScript | Apache-2.0 |
| svelte-check | MIT |

## Notes

- License files in the installed packages govern the versions and components they cover.
  The NumPy and SciPy distributions can carry additional notices for bundled libraries.
- The Python declarations and frontend lockfile describe the dependency scope.
  Image inventories also cover the resolved versions and base-image components.
