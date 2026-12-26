# axiom_options (Optional Domain Plugin)

Pure-Python Black-Scholes options pricer with explicit `calibrated: false`
simulation metadata and MCP export. Follows Axiom's single-leg long-only swing
policy convention (no spreads, no selling premium).

## Verify & Enable

```bash
axiom plugin verify axiom_options --strict
axiom plugin enable axiom_options
```
