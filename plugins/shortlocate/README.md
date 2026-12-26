# shortlocate (Experimental Example Plugin)

Demonstrates wrapping a heuristic estimate with explicit `calibrated: false`
epistemic labeling and a policy warning banner.

## Limitations

- **Not** a live prime-broker locate desk.
- `borrow_fee_bp` is a 4-tier realized-volatility bucket heuristic.
- Axiom's default swing policy forbids short selling.

## Verify & Enable

```bash
axiom plugin verify shortlocate
axiom plugin enable shortlocate
```
