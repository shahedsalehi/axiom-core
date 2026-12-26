# Tiingo Data (`tiingo_data`)

Manifest v2 **reference** `@data_provider` plugin for Axiom Research Desk.
Routes daily EOD bars, live intraday US quotes (IEX), and optional news through
[Tiingo](https://www.tiingo.com) with automatic fallback to `yfinance`.

## Why use Tiingo?
- **Free Starter tier:** 50 req/hr, 1,000 req/day, 500 unique symbols/month — great
  personal escape hatch when Yahoo Finance rate-limits or blocks a cloud IP.
- **Commercial tier (~\$50/mo):** Internal business license for powering research
  workflows, backtests, and written briefs with the exact same code (just swap
  the API token).
- **Redistribution note:** Standard Tiingo plans (including the \$50/mo internal
  business tier) do not cover displaying raw quotes publicly. Confirm external
  display rights with `sales@tiingo.com` or use TradingView embeds on public pages.

## Setup
1. Enable `tiingo_data` on `/plugins` (or run `axiom plugin enable tiingo_data`).
2. Add your token in **Plugin Settings** (`api_key`, stored masked/encrypted) or
   export `TIINGO_API_KEY` in the backend environment.
3. Optional toggles:
   - `use_iex_quotes` (default `true`): live regular-hours intraday US quotes from Tiingo IEX.
   - `use_news` (default `false`): enable only if your Tiingo plan includes News.

## Fallback behavior
- If no token is configured, or if a symbol isn't covered by Tiingo (indices like
  `^GSPC`, futures `=F`, FX `=X`, crypto `-USD`, non-US suffixes like `.TO`/`.L`),
  the provider returns `None` and Axiom falls back cleanly to `yfinance`.
- US share classes like `BRK.B` are normalized to `BRK-B`.
- IEX intraday volume reflects IEX exchange volume (~2–3% of US total); post-close
  EOD bars reflect full consolidated volume.
