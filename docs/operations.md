# Operate a local Axiom Core desk

Follow the [quickstart](../README.md#quickstart) in your own checkout. The default web listener is `127.0.0.1:5173`. If it is busy, add `AXIOM_WEB_PORT=5174` to the checkout's `.env`, apply the Compose configuration with `docker compose up -d`, and open [port 5174](http://127.0.0.1:5174).

Use `docker compose ps` to check whether the backend is healthy and `docker compose logs --tail 60 backend` to investigate startup failures. Keep the checkout and its data together when moving the service. Compose stores the database and agent settings under `data_cache/`, day and intraday bars under `backend/data_cache/`, and uses the checkout's `plugins/` directory for local extensions.

If a reverse proxy serves the browser UI from a separate origin, set `AXIOM_CORS_ORIGINS` to the full browser origin, including the scheme and any nondefault port. Use comma-separated values for multiple origins and apply the Compose configuration so the backend loads them at startup.

## Linux directory permissions

Create the directories in the quickstart before Docker starts. Otherwise Docker can create missing bind mount sources as root and the backend cannot write to them. On an engine that preserves numeric IDs on bind mounts, build with `AXIOM_UID` and `AXIOM_GID` from the regular Linux account that owns the checkout. If you rebuild from another shell, export the IDs again or record them in the checkout's local `.env`.

For an existing checkout that reports a permission error, stop the desk and check the ownership of `data_cache/`, `backend/data_cache/raw/` and `backend/data_cache/intraday/`. Restore ownership of those runtime directories to the intended desk user if an earlier Docker launch created them under root.

## Back up the desk

1. Sign in as an administrator and open **Settings → Backup & Restore**.
2. Review **What would be backed up**. Select **Download backup (.tar.gz)** and save the archive somewhere private. It can include credentials, account data and private research. The archive snapshots SQLite through its backup API.
3. Record the Axiom revision and archive date. Preserve a copy outside the checkout to recover from a failed disk or checkout.

## Rehearse recovery

1. Start a second checkout of the same Core revision with its own fresh data directories and free local ports. Create a temporary administrator there.
2. Sign in on the second desk, open **Settings → Backup & Restore**, and select the known backup under **Restore from archive**. Review the confirmation before proceeding. Restore replaces archived files at their destinations.
3. Run `docker compose restart backend` from the second checkout. Sign in with an administrator account from the backup, then open a known Plan and verify its report contents. Record any skipped files displayed by the restore page.

Take a fresh backup of the target before an in-place restore. Keep long-running jobs quiet during recovery. Never reuse the same SQLite bind mount across the original and recovery instances.

## Comparison data in Backtest Studio

Leave **Benchmark ticker** blank for a buy-and-hold comparison with the traded symbol. A named comparator uses its own daily closing prices and starts with the same simulated capital. It needs a valid close on each strategy session. A missing session stops the run and identifies the date. The comparison applies no commissions, slippage, or currency conversion.

The named ticker applies to the daily single-symbol backtest and is stored with the saved run. Intraday and walk-forward views use same-instrument comparisons. Walk-forward metrics are rebased at each test window.

The daily result records the first and last bars used, how many bars were used, any known stale-cache fallback, and any gap longer than seven calendar days. Use those details to check whether the available prices match the intended research window. Calendar gaps can reflect holidays or exchange schedules.

The backtest needs valid closing prices for daily equity. Next-open mode also requires valid opening prices and sizes positions at the opening mark using volatility through the prior session. A missing or invalid execution price stops the calculation and identifies the affected bar.

Walk-forward refit reserves the requested fraction of bars for the initial training period. It divides the remainder into consecutive, nonoverlapping holdouts and adds each completed period to the next training window. Both the initial training period and each holdout require at least 20 bars. The result reports how many holdouts were requested, planned and completed.

## Dividend analysis

Dividend analysis needs matching daily raw OHLC and adjusted closing prices for the entire window. It simulates trades on the raw OHLC, estimates dividends from the change in the adjustment factor, and applies the estimated cash to shares held at the preceding close. The dividend cash stays outside the strategy's sizing and is shown alongside the same price-only trades. Refresh the entire date window if Core reports missing daily prices or inconsistent adjustment factors.

Historical results depend on the available price basis and selected securities. Use a point-in-time universe with delisted securities when evaluating cross-sectional claims, and verify corporate actions against a source independent of the price-adjustment estimate.
