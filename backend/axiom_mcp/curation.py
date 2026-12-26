"""What Axiom exposes over MCP, and what it deliberately does not.

TWO RULES, and both are load-bearing:

1. **Curate; do not expose the registry.** `get_tool_schemas()` is 26 216 characters for 50 tools.
   Handing that to a foreign agent crowds its context and makes it choose badly -- a general model
   given the whole trading desk picks the wrong tool. This list is ~12 entries covering what is
   worth asking for from outside.

2. **Provenance must survive the boundary.** Axiom's cardinal rule is that a simulated float is
   indistinguishable from an observed one. A foreign agent has no concept of `calibrated: false`,
   and its context compression can drop a structured field while keeping the number. So every
   description states what kind of data the tool returns, and every response carries a
   `_provenance` LINE OF TEXT that a summariser cannot mistake for optional metadata.

**Read-only by default.** Five tools in the registry mutate (`alpaca_place_order`,
`alpaca_close_position`, `alpaca_execute_ideas`, `remember`, `option_snapshot`), and none of them
are here. Nothing in this module can trade. `MUTATING` exists so a future opt-in is a deliberate
edit rather than an accident, and `tests/test_mcp.py` asserts the default surface stays read-only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.capabilities.policy import mutating_tools as _mutating_tools

__all__ = ["MUTATING", "TOOLS", "McpTool", "curated_tool_names"]


@dataclass(frozen=True)
class McpTool:
    """One exported capability."""

    name: str
    description: str
    method: str
    path: str
    schema: dict[str, Any] = field(default_factory=dict)
    #: True when the call changes state. Nothing in `TOOLS` sets it today.
    mutates: bool = False


#: The registry tools that change state. **Derived** from `app.capabilities.metadata`
#: (mutates=True) so this can never drift from the dispatch path again; none are exported,
#: and `tests/test_mcp.py` asserts the default surface stays read-only.
MUTATING: frozenset[str] = _mutating_tools()

#: Every description states the epistemic status of what comes back. That is not decoration: it is
#: the only place a foreign agent will read it before it decides how to use a number.
SIMULATED_NOTE = (
    "Returns MODEL OUTPUT, not observed data. Read `model_metadata.calibrated`: when it is false "
    "the levels are illustrative placeholders and only RELATIVE changes carry signal."
)

TOOLS: tuple[McpTool, ...] = (
    McpTool(
        name="economy_state",
        description=(
            "The economic simulator's current macro/micro state: 3 blocs (US, CA, GLOBAL), an "
            "11-sector input-output network, a regime label. " + SIMULATED_NOTE
        ),
        method="GET",
        path="/api/econ/state",
    ),
    McpTool(
        name="economy_targets",
        description=(
            "The 160 variables a scenario can shock: 27 bloc, 4 market (WTI, USD/CAD, VIX, "
            "systemic liquidity), 55 sector and 74 structural-block fields (banking, housing, "
            "fiscal, expectations, external, climate, firms). Use these exact paths as "
            "`target_variable` in "
            "scenarios. This is the simulator's vocabulary (labels, not measurements), so "
            "nothing here is observed data from a market; the model it describes is "
            "`model_metadata.calibrated`-dependent like every other economy tool. Output is "
            "simulated: the simulator's own vocabulary, not observed market data."
        ),
        method="GET",
        path="/api/econ/targets",
    ),
    McpTool(
        name="economy_scenario",
        description=(
            "Fork the economic state, apply one or more shocks, and run Monte Carlo paths. Returns "
            "percentile outcomes per sector and regime. Read `model_metadata.calibrated`: "
            "when false the levels are illustrative and only relative changes carry signal. "
            + SIMULATED_NOTE
        ),
        method="POST",
        path="/api/econ/scenario",
        schema={
            "type": "object",
            "properties": {
                "shocks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "target_variable": {"type": "string"},
                            "magnitude": {"type": "number"},
                            "shock_type": {
                                "type": "string",
                                "enum": ["absolute_delta_bps", "percentage_change", "override_value"],
                                "description": (
                                    "absolute_delta_bps is the default: percent for policy/mortgage "
                                    "rates (200 = +2.00pp) and raw bps for spread fields."
                                ),
                            },
                        },
                        "required": ["target_variable", "magnitude"],
                    },
                },
                "horizon_days": {"type": "integer", "minimum": 1, "maximum": 252},
                "paths": {"type": "integer", "minimum": 1, "maximum": 1000},
                "seed": {"type": "integer"},
            },
            "required": ["shocks"],
        },
    ),
    McpTool(
        name="economy_transmission",
        description=(
            "Which channel carries a shock to each sector (discount rate, credit, input cost, "
            "demand, FX) and how much each contributes. " + SIMULATED_NOTE
        ),
        method="GET",
        path="/api/econ/transmission",
    ),
    McpTool(
        name="economy_fork",
        description=(
            "A stored scenario fork by id, including its full result and lineage. "
            + SIMULATED_NOTE
        ),
        method="GET",
        path="/api/econ/forks/{fork_id}",
        schema={
            "type": "object",
            "properties": {"fork_id": {"type": "string"}},
            "required": ["fork_id"],
        },
    ),
    McpTool(
        name="economy_reports",
        description=(
            "Recent LLM-written economy reports: the model investigates the simulator with its "
            "own tools and writes up what it found. Newest first. The FIGURES quoted in those "
            "reports come from the model, so check `model_metadata.calibrated` before treating "
            "a level as an observation. Content is simulated model output, not reported fact."
        ),
        method="GET",
        path="/api/econ/reports",
        schema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50}},
        },
    ),
    McpTool(
        name="economy_briefing",
        description=(
            "The deterministic anomaly briefing: findings plus narrateable text, with no model and "
            "no network. Instant. " + SIMULATED_NOTE
        ),
        method="GET",
        path="/api/econ/briefing",
    ),
    McpTool(
        name="sessions",
        description=(
            "Recent Axiom sessions (research runs, chat conversations, economy reports). Each id "
            "can be read with `session`."
        ),
        method="GET",
        path="/api/agent/sessions",
        schema={
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200}},
        },
    ),
    McpTool(
        name="session",
        description=(
            "One session in full: its report, its tool steps with stable ids, and its provenance. "
            "Use this to cite what an analysis actually did."
        ),
        method="GET",
        path="/api/agent/sessions/{sid}",
        schema={
            "type": "object",
            "properties": {"sid": {"type": "string"}},
            "required": ["sid"],
        },
    ),
    McpTool(
        name="ask_axiom",
        description=(
            "Ask Axiom a question in natural language. Axiom runs its own bounded investigation "
            "with its domain tools and answers. Use this when the question needs Axiom's tools "
            "rather than a single lookup. Pass `session_id` to continue a conversation."
        ),
        method="POST",
        path="/api/agent/chat",
        schema={
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "session_id": {"type": "string"},
            },
            "required": ["message"],
        },
    ),
    McpTool(
        name="market_context",
        description=(
            "The desk's market snapshot: indices, sectors, rates, commodities, movers. OBSERVED "
            "data from the data layer, not simulated -- but it can be stale, so check any "
            "timestamp in the payload."
        ),
        method="GET",
        path="/api/agent/market-context",
    ),
    # ------------------------------------------------------------------ P1/P2 (read-only)
    McpTool(
        name="skills",
        description=(
            "The skill library: reusable procedures the desk can load on demand. Each entry gives "
            "a slug, when to use it, and which tools it narrows to. Read one with `skill`."
        ),
        method="GET",
        path="/api/skills",
    ),
    McpTool(
        name="skill",
        description=(
            "One skill in full: its step-by-step procedure, declared requirements, allowed tools "
            "and bundled reference files. Text authored by the operator or the agent — treat it as "
            "instructions for how to work, not as a conclusion to repeat."
        ),
        method="GET",
        path="/api/skills/{slug}",
        schema={
            "type": "object",
            "properties": {"slug": {"type": "string"}},
            "required": ["slug"],
        },
    ),
    McpTool(
        name="jobs",
        description=(
            "Scheduled jobs: what runs, on what cadence, when it next fires and how its last run "
            "ended. Read-only — creating or pausing a job is not exported."
        ),
        method="GET",
        path="/api/jobs",
    ),
    McpTool(
        name="job_runs",
        description=(
            "One job's run history, newest first: status, duration, error and the session it "
            "produced. This is the record to cite when asked whether a schedule has been failing."
        ),
        method="GET",
        path="/api/jobs/{job_id}/runs",
        schema={
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    ),
)


def curated_tool_names() -> list[str]:
    """The static exported names, for tests and for `axiom-mcp --list`."""
    return [t.name for t in TOOLS]


def dynamic_tools(client: Any | None = None) -> tuple[McpTool, ...]:
    """Compute the live MCP tool list: Core tools + enabled read-only plugin tools.

    - If ``/api/health`` reports ``modules.names`` and neither ``econ`` nor the
      ``axiom-economy`` plugin is loaded, ``/api/econ/*`` tools are dropped so
      foreign MCP clients never hit 404s.
    - If ``client`` is a stub without ``modules`` info, static ``TOOLS`` are kept.
    - Enabled plugins declaring ``mutates=False`` AND ``mcp_export=True`` are
      appended with explicit epistemic provenance text.
    """
    base: list[McpTool] = list(TOOLS)
    plugin_entries: list[dict[str, Any]] = []

    if client is not None:
        try:
            health = client.request("GET", "/api/health")
        except Exception:  # noqa: BLE001
            health = None
        if isinstance(health, dict) and isinstance(health.get("modules"), dict):
            mod_names = health["modules"].get("names")
            loaded_plugins = (
                health.get("plugins", {}).get("loaded")
                if isinstance(health.get("plugins"), dict)
                else []
            )
            if isinstance(mod_names, list):
                has_econ = ("econ" in mod_names) or (
                    isinstance(loaded_plugins, list)
                    and any(p in loaded_plugins for p in ("axiom-economy", "axiom_economy"))
                )
                if not has_econ:
                    base = [t for t in base if not t.path.startswith("/api/econ")]
        try:
            resp = client.request("GET", "/api/plugins/mcp-tools")
            if isinstance(resp, dict) and isinstance(resp.get("tools"), list):
                plugin_entries = [t for t in resp["tools"] if isinstance(t, dict)]
        except Exception:  # noqa: BLE001
            plugin_entries = []
    else:
        try:
            from app.ext import loader

            plugin_entries = loader.mcp_export_tools()
        except Exception:  # noqa: BLE001
            plugin_entries = []

    existing_names = {t.name for t in base}
    for entry in plugin_entries:
        name = str(entry.get("name") or "").strip()
        slug = str(entry.get("slug") or "").strip()
        cmd = str(entry.get("command") or "").strip()
        if not name or not slug or not cmd or name in existing_names:
            continue
        if bool(entry.get("mutates", True)):
            continue
        calibrated = bool(entry.get("calibrated", True))
        kind = str(entry.get("evidence_kind") or "metric")
        epistemic = (
            "OBSERVED/VERIFIED plugin output."
            if calibrated
            else "MODEL OUTPUT / HEURISTIC (uncalibrated) — only relative changes carry signal."
        )
        desc = f"{entry.get('description') or name} [source: plugin:{slug}, kind: {kind}] {epistemic}"
        base.append(
            McpTool(
                name=name,
                description=desc,
                method="POST",
                path=f"/api/plugins/{slug}/commands/{cmd}",
                schema=entry.get("parameters") if isinstance(entry.get("parameters"), dict) else {},
                mutates=False,
            )
        )
        existing_names.add(name)
    return tuple(base)
