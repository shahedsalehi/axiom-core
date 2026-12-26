# axiom_broker_desk (Optional Domain Plugin)

Optional personal swing-trading desk and remote Telegram paper-trade approval
plugin. Ships **disabled by default** and requests `broker.paper` only (never
`broker.live`).

## Core Safety Invariants

- Pure risk-budget sizing (`qty = floor(risk_budget / |entry - stop|)`, capped by `max_position_pct`).
- Single OMS order path; GTC protective orders (`oto`/`bracket`).
- No short selling in default policy (use inverse ETFs or long puts).
- Ledger-before-broker ordering; reconciliation reports rather than repairs.
- Remote Telegram approvals use HMAC-signed, single-use `ax:<id>.<sig16>` intents claimed atomically.
- Live trading requires explicit `broker.live` grant **plus** global 30-day arming.

## Verify & Enable

```bash
axiom plugin verify axiom_broker_desk --strict
axiom plugin enable axiom_broker_desk
```
