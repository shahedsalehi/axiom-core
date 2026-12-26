"""Optional multi-agent debate panel & DAG workflow plugin."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.ext.sdk import Plugin, PluginContext, command


class AxiomWorkflowsPlugin(Plugin):
    slug = "axiom_workflows"
    version = "1.0.0"
    description = "Multi-agent debate panels and DAG workflow summary."
    permissions = ["events.subscribe", "events.publish", "routes.mount", "ui.panel", "agent.tools"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @command("summary", permission="events.subscribe")
    def summary(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "workflows": ["bull_bear_debate", "risk_triad_review", "research_dag"],
            "count": 3,
        }

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/summary")
        def get_summary():
            return self.summary(ctx, {})

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        return {
            "title": "Workflows & Panels",
            "subtitle": "Optional multi-agent debate panels and DAG workflows.",
            "views": [
                {
                    "id": "main",
                    "title": "Workflows",
                    "data_endpoint": "GET /summary",
                    "blocks": [
                        {
                            "type": "stat_grid",
                            "items": [
                                {"label": "Templates", "value": 3, "status": "info"},
                                {"label": "Default Mode", "value": "Read-Only", "status": "neutral"},
                            ],
                        },
                        {
                            "type": "markdown",
                            "title": "Available Workflows",
                            "content": "- **Bull / Bear Debate** — adversarial thesis review\n- **Risk Triad** — sizing, drawdown, and regime checks\n- **Research DAG** — chained tool investigation pipeline",
                        },
                    ],
                }
            ],
        }
