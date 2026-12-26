# voice (Experimental Example Plugin)

Demonstrates subscribing to `@hook("brief.completed")` and degrading gracefully
when optional platform dependencies (`edge-tts` or Windows SAPI) are absent.

## Verify & Enable

```bash
axiom plugin verify voice
axiom plugin enable voice
```
