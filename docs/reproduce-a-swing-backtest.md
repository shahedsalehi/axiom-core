# Reproduce a swing backtest

This walkthrough tests the mechanics of one moving-average signal on synthetic data. It runs the same engine used by Axiom Core and needs no credentials or network after installation.

```sh
python -m pip install -e .
python tools/reproduce-swing-example.py
```

The hand-authored [fixture](../examples/swing-bars.csv) uses seven synthetic sessions dated January 5–13, 2026. Dates are New York session labels and carry no intraday timestamp. Prices and volume are fabricated. The SHA-256 after normalizing line endings to LF is `be71320b9585b3109873252917f1ece7ee3d45051203730bb4b6ee6bffb59261`.

## Trace the result

On January 7, the mean of the latest two closes is 100.50. The mean of the latest three is approximately 99.67. The faster average is above the slower average, so the engine targets one share at the next open. January 8 opens at 104.00.

On January 12 both averages equal 106.00, so the signal goes flat. January 13 opens at 116.00. The round trip earns 12.00 before costs. With a 0.25 commission per share on both sides and zero slippage, the net result is **11.50**. Displayed results are rounded to cents.

Rerun with `--fee 0.50` to reproduce 11.00. The same script replaces the bars with a flat price series as a second case. Equal averages keep the target at zero and the engine reports zero trades.

## Interpret the evidence

With one constructed trade, an upward move between fills explains the result. This example tests signal timing and arithmetic. Estimating an edge would need representative adjusted data, a benchmark over the same dates, realistic costs, and an out-of-sample evaluation. Prices here have no splits or dividends. The engine also records an end-of-test mark for positions left open at the cutoff. That mark uses the final close without charging a second fill commission. The example uses a signal exit with a modeled fill.

The report is deterministic and contains no model-written commentary. A live-data run would require a data source, and a model-generated narrative requires a configured provider.

## Save the report in Plans

Start your local desk and complete first login. Rerun the example with the web port to save a new Plan.

```sh
python tools/reproduce-swing-example.py --save-port 5173
```

Enter your desk credentials when prompted. Open **Plans** and select **Synthetic swing research example**. You should see the evidence table and the caveats. The Plan has zero trade ideas and the walkthrough never submits orders.
