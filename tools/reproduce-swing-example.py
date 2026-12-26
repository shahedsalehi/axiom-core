"""Reproduce two synthetic swing research cases with the Core backtest engine."""

from __future__ import annotations

import argparse
from contextlib import suppress
import getpass
import hashlib
from pathlib import Path

import httpx
import pandas as pd

from app.engine.engine import BacktestConfig, run_backtest

FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "swing-bars.csv"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fee", type=float, default=0.25, help="commission per share")
    parser.add_argument("--save-port", type=int, metavar="PORT",
                        help="save the report to a signed-in desk on 127.0.0.1:PORT")
    args = parser.parse_args()
    if args.save_port is not None and not 1 <= args.save_port <= 65535:
        parser.error("--save-port must be between 1 and 65535")
    bars = pd.read_csv(FIXTURE, index_col="Date", parse_dates=["Date"])
    config = BacktestConfig(
        symbol="SYNTH",
        strategy="sma_cross",
        strategy_params={"fast": 2, "slow": 3},
        start=bars.index[0].strftime("%Y-%m-%d"),
        end=bars.index[-1].strftime("%Y-%m-%d"),
        initial_capital=1000,
        sizing_mode="fixed_capital",
        sizing_params={"shares": 1},
        commission=args.fee,
        execution="next_open",
    )
    result = run_backtest(bars, config)
    (trade,) = result.trades
    neutral_bars = bars.assign(Open=100, High=101, Low=99, Close=100)
    neutral = run_backtest(neutral_bars, config)
    digest = hashlib.sha256(FIXTURE.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    title = "Synthetic swing research example"
    report = "\n".join([
        f"# {title}", "", f"Fixture SHA-256 (LF) {digest}", "",
        "## Evidence", "",
        "| Entry day | Entry | Exit day | Exit | Net P&L |",
        "| --- | ---: | --- | ---: | ---: |",
        f"| {trade.entry_date} | {trade.entry_price:.2f} "
        f"| {trade.exit_date} | {trade.exit_price:.2f} | {trade.pnl:.2f} |",
        "", f"One share, {args.fee:.2f} commission per share per side.",
        "", "## No-trade case", "", f"Flat closes produce {len(neutral.trades)} trades.",
        "", "## Caveats", "",
        "Synthetic data, one trade and fixed costs. The price path is constructed.",
        "An upward drift alone could explain the gain. No live trade ideas.",
    ])
    print(report)
    if args.save_port is None:
        return

    base_url = f"http://127.0.0.1:{args.save_port}"
    username = input("Desk username: ").strip()
    password = getpass.getpass("Desk password: ")
    try:
        with httpx.Client(base_url=base_url, trust_env=False, timeout=15) as client:
            login = client.post("/api/auth/login", json={"username": username, "password": password})
            login.raise_for_status()
            try:
                if login.json()["must_change_password"]:
                    raise SystemExit("Change your initial password in the desk before saving.")
                response = client.post("/api/plans", json={"title": title, "report": report})
                response.raise_for_status()
            finally:
                with suppress(httpx.RequestError):
                    client.post("/api/auth/logout")
    except httpx.HTTPError as exc:
        raise SystemExit(f"Desk request failed: {exc}") from None
    print(f"\nSaved Plan {response.json()['id']}. Open {base_url}/plans to read it.")


if __name__ == "__main__":
    main()
