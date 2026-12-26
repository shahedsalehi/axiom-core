# earnings_calendar (Reference Plugin)

Minimal `@data_provider` example showing how to return structured forward event
estimates with explicit epistemic labeling and Manifest v2 `evidence` metadata.

## Limitations

- Ships offline-safe (no outbound network calls enabled by default).
- Provider earnings estimates are **not** confirmed company announcements.
- ETFs are explicitly labeled `inapplicable_etf`.

## Verify & Enable

```bash
axiom plugin verify earnings_calendar --strict
axiom plugin enable earnings_calendar
```
