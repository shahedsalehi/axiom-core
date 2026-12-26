# axiom_economy (Optional Domain Plugin)

Optional hybrid DSGE-ABM macro simulator plugin. All simulated outputs explicitly
carry `calibrated: false` epistemic metadata when illustrative.

When enabled, MCP dynamically exposes `econ_ext_briefing` with a mandatory
`_provenance` line; when disabled, zero economy tools clutter MCP.

## Verify & Enable

```bash
axiom plugin verify axiom_economy --strict
axiom plugin enable axiom_economy
```
