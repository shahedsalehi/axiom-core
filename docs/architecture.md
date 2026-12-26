# Axiom Core architecture

The browser and CLI use the FastAPI application. In Docker the web container serves the SvelteKit build and proxies API requests to a single backend process.

## Research and evidence

```mermaid
flowchart LR
    Sources["Market-data providers"] --> Bars["Local Parquet bar cache"]
    Bars --> Analysis["Backtest and research tools"]
    Bars --> DuckDB["Read-only SQL analytics"]
    DuckDB --> Analysis
    Analysis --> Report["Evidence, metrics and caveats"]
    Report --> Plan["Saved research Plan"]
    Plan --> SQLite["SQLite transactional state"]
    Plan --> Export["Versioned research export"]
```

The engine computes the result from cached prices and explicit simulation parameters. The research workflow can use a configured model to interpret tool evidence. The [synthetic example](reproduce-a-swing-backtest.md) runs the engine locally and produces a reviewable report without a model or data-provider key.

## Optional order workflow

```mermaid
flowchart LR
    Intent["Approved order intent"] --> OMS["Order management service"]
    Policy["Portfolio policy and arm state"] --> OMS
    OMS --> Ledger["Positions and order ledger"]
    OMS --> Broker["Configured broker adapter"]
    Broker --> Reconcile["Fill reconciliation"]
    Reconcile --> Ledger
```

The order service checks policy, sizes the order from the risk budget, and records the submission in the ledger. Broker reconciliation updates observed fills and reports discrepancies. The [security model](SECURITY-MODEL.md) covers deployment assumptions and the [operations guide](operations.md) covers local storage and recovery.
