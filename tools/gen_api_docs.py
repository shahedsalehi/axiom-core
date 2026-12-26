"""Generate docs/API.md from the FastAPI app's live OpenAPI spec.

Usage (from repo root):
    python tools/gen_api_docs.py

The app must import cleanly (run from repo root; the script adds backend/ to
sys.path). Output is docs/API.md — a single-file reference of every REST
endpoint with its docstring, query params, request-body fields, and notes.
Regenerate whenever routes change (see AGENTS.md: new endpoint checklist).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

OUT = ROOT / "docs" / "API.md"

GROUPS = [
    ("meta", "System & metadata"),
    ("data", "Market data"),
    ("options", "Options"),
    ("backtest", "Backtests & analytics"),
    ("correlation", "Correlations"),
    ("montecarlo", "Monte Carlo"),
    ("retirement", "Retirement solver"),
    ("portfolio", "Portfolio"),
    ("screener", "Screener & basket"),
    ("quotes", "Quotes"),
    ("compare", "Compare"),
    ("runs", "Saved runs"),
    ("library", "Strategy library"),
    ("symbols", "Symbol resolution"),
    ("agent", "Research agent"),
    ("shares", "Share links"),
    ("journal", "Trade journal"),
    ("paper", "Paper trading"),
    ("alpaca", "Alpaca broker"),
    ("alerts", "Alerts"),
    ("experiments", "Experiment store"),
    ("plans", "Research plans"),
    ("meta", "Meta"),
]


def _fmt_type(props: dict, name: str) -> str:
    t = props.get("type", "")
    ref = props.get("$ref", "")
    if ref:
        return ref.rsplit("/", 1)[-1]
    if "anyOf" in props:
        parts = [_fmt_type(p, name) for p in props["anyOf"]]
        if "null" in parts:
            parts.remove("null")
        return (" | ".join(parts) if parts else "any") + " | null"
    if t == "array":
        items = props.get("items", {})
        return f"array<{items.get('type') or items.get('$ref', '').rsplit('/', 1)[-1] or 'any'}>"
    if t == "object":
        return "object"
    if t == "string":
        enum = props.get("enum")
        if enum:
            return "enum: " + ", ".join(f"`{e}`" for e in enum)
        return "string"
    if t == "integer":
        return "integer"
    if t == "number":
        return "number"
    if t == "boolean":
        return "boolean"
    return t or "any"


def _field_line(name: str, props: dict, required: list) -> str:
    kind = _fmt_type(props, name)
    req = "**required**" if name in required else ""
    default = props.get("default")
    dflt = f"default `{default}`" if default is not None else ""
    desc = props.get("description", "").strip()
    bits = [f"`{name}`", f"{kind}", req, dflt, f"— {desc}" if desc else ""]
    return " ".join(b for b in bits if b)


def _schema_fields(spec: dict, ref: str) -> list[tuple[str, str, list]]:
    name = ref.rsplit("/", 1)[-1]
    sch = spec["components"]["schemas"].get(name, {})
    required = sch.get("required", [])
    props = sch.get("properties", {})
    return [(name, props, required)]


def _body_lines(spec: dict, op: dict) -> list[str]:
    body = op.get("requestBody")
    if not body:
        return []
    content = body.get("content", {}).get("application/json", {})
    schema = content.get("schema", {})
    ref = schema.get("$ref")
    lines = []
    if ref:
        model, props, required = _schema_fields(spec, ref)[0]
        lines.append(f"Request body — `{model}`:")
        if props:
            for fname, fprops in sorted(props.items()):
                lines.append(f"  - {_field_line(fname, fprops, required)}")
        else:
            lines.append("  - free-form JSON object")
    else:
        props = schema.get("properties", {})
        if props:
            lines.append("Request body (inline):")
            for fname, fprops in sorted(props.items()):
                lines.append(f"  - {_field_line(fname, fprops, schema.get('required', []))}")
        else:
            lines.append("Request body: free-form JSON object")
    return lines


def _query_lines(op: dict) -> list[str]:
    params = [p for p in op.get("parameters", []) if p.get("in") == "query"]
    if not params:
        return []
    lines = ["Query parameters:"]
    for p in params:
        sch = p.get("schema", {})
        kind = _fmt_type(sch, p.get("name", ""))
        dflt = sch.get("default")
        req = "required" if p.get("required") else ""
        desc = p.get("description", "")
        lines.append(f"  - `{p['name']}` {kind} {req}{' default `%s`' % dflt if dflt is not None else ''} — {desc}".rstrip(" —"))
    return lines


def _path_lines(op: dict) -> list[str]:
    ps = [p for p in op.get("parameters", []) if p.get("in") == "path"]
    if not ps:
        return []
    return ["Path parameters: " + ", ".join(f"`{p['name']}`" for p in ps)]


def _summary_of(op: dict) -> str:
    """FastAPI fills `summary` with an auto name ("Api Foo") unless the
    docstring's first line is non-empty; fall back to its first sentence."""
    summary = (op.get("summary") or "").strip().replace("\n", " ")
    if summary.startswith("Api ") and op.get("description"):
        desc = op.get("description") or ""
        first = desc.strip().split("\n\n")[0].strip().replace("\n", " ")
        if first:
            return first[:160]
    return summary


def build(spec: dict) -> str:
    paths = spec["paths"]
    ops: list[tuple[str, str, dict]] = []
    for path, methods in paths.items():
        for m, op in methods.items():
            if m not in ("get", "post", "put", "delete", "patch"):
                continue
            ops.append((path, m, op))

    total = len(ops)
    lines: list[str] = []
    lines.append("# Axiom Trading Desk — API Reference\n")
    lines.append(
        f"_Auto-generated from the app's OpenAPI spec — do not edit by hand. "
        f"Regenerate with `python tools/gen_api_docs.py`._\n"
    )
    lines.append(f"**{total} endpoints** · base URL `http://127.0.0.1:8000` · interactive docs at `/docs` (Swagger) and `/redoc`.\n")

    lines.append("## Conventions\n")
    lines.append(
        "- **JSON in / JSON out.** All responses are JSON-safe (NaN/Inf/None, numpy scalars, pandas types and datetimes are converted to native types). Raw DataFrames are never returned.\n"
    )
    lines.append(
        "- **Dates** are `YYYY-MM-DD` strings. Epoch timestamps are float seconds.\n"
    )
    lines.append(
        "- **Errors** are FastAPI `HTTPException`: HTTP status + `{\"detail\": \"...\"}`. Common codes: `404` no data for symbol, `400` bad params, `500` engine failure.\n"
    )
    lines.append(
        "- **Auto-fetch**: unless noted, endpoints auto-download a symbol's data from Yahoo Finance on first use and cache it under `backend/data_cache/raw/`.\n"
    )
    lines.append(
        "- **Expensive calls** (large Monte Carlo, wide sweeps, walk-forward refits) can take tens of seconds; the frontend polls, so timeouts should be generous.\n"
    )
    lines.append(
        "- **Secrets**: agent LLM keys and news/sentiment keys live in `backend/data_cache/agent/config.json` (gitignored) or env vars (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `FINNHUB_API_KEY`, `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`). Never commit keys.\n"
    )
    lines.append(
        "- **CORS** is a computed allowlist (`app/core/origins.py`): this machine's loopback, LAN,\n"
        "  Tailscale and `<name>.local` origins on the app ports, cached for 60 s. A foreign origin\n"
        "  is still refused (DNS-rebinding defence); `AXIOM_CORS_ORIGINS` adds a tunnel domain.\n"
    )

    # Endpoint index by group (grouped by first path segment)
    lines.append("## Endpoint index\n")
    groups: dict[str, list] = {}
    for path, m, op in ops:
        seg = path.split("/")[2] if len(path.split("/")) > 2 else "other"
        groups.setdefault(seg, []).append((path, m, op))
    for seg in sorted(groups):
        header = next((g for g, name in GROUPS if g == seg), seg)
        lines.append(f"### `{header}`\n")
        for path, m, op in sorted(groups[seg], key=lambda t: (t[0], t[1])):
            lines.append(f"- `{m.upper().ljust(4)}` {path} — {_summary_of(op)}")
        lines.append("")

    # Detailed reference
    lines.append("## Endpoint reference\n")
    for seg in sorted(groups):
        header = next((g for g, name in GROUPS if g == seg), seg)
        lines.append(f"### `{header}`\n")
        for path, m, op in sorted(groups[seg], key=lambda t: (t[0], t[1])):
            summary = _summary_of(op)
            lines.append(f"#### `{m.upper()}` {path}\n")
            if summary:
                lines.append(f"_{summary}_\n")
            desc = (op.get("description") or "").strip()
            if desc and desc != summary:
                lines.append(desc + "\n")
            lines += _path_lines(op)
            lines += _query_lines(op)
            lines += _body_lines(spec, op)
            lines.append("")
    return "\n".join(lines) + "\n"


def main() -> None:
    from app.main import app

    spec = json.loads(json.dumps(app.openapi()))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(build(spec), encoding="utf-8")
    print(f"Wrote {OUT} ({len(spec['paths'])} paths)")


if __name__ == "__main__":
    main()
