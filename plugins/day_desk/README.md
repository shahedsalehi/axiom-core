# day_desk (Experimental Example Plugin)

Demonstrates a **fail-closed** risk guard simulator. When no verified intraday
account snapshot exists, status strictly returns `"unknown"` and
`live_entry_allowed: false` — never hardcoded zero losses or fixed equity.

## Verify & Enable

```bash
axiom plugin verify day_desk
axiom plugin enable day_desk
```
