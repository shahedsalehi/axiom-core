"""Optional hybrid DSGE-ABM macro simulator plugin."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.ext.sdk import Plugin, PluginContext, command


class AxiomEconomyPlugin(Plugin):
    slug = "axiom_economy"
    version = "1.0.0"
    description = "Hybrid DSGE-ABM macro simulator (outputs labeled calibrated=false when illustrative)."
    permissions = ["routes.mount", "ui.panel", "agent.tools", "files.write"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    def _state(self) -> dict[str, Any]:
        return {
            "ok": True,
            "model_metadata": {
                "model_version": "econsim-plugin-1.0.0",
                "calibrated": False,
                "blocs": ["US", "CA", "GLOBAL"],
                "sectors": 11,
            },
            "note": "SIMULATED model output — levels are illustrative unless calibrated=true.",
        }

    @command("briefing", permission="agent.tools")
    def briefing(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        st = self._state()
        return {
            "ok": True,
            "metric": "regime_briefing",
            "value": "illustrative",
            "calibrated": False,
            "model_metadata": st["model_metadata"],
            "note": st["note"],
        }

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/state")
        def state():
            return self._state()

        @r.get("/briefing")
        def get_briefing():
            return self.briefing(ctx, {})

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        return {
            "title": "Economy Simulator",
            "subtitle": "Optional hybrid DSGE-ABM macro scenario simulator.",
            "views": [
                {
                    "id": "main",
                    "title": "Macro State",
                    "data_endpoint": "GET /state",
                    "blocks": [
                        {
                            "type": "alert",
                            "tone": "warn",
                            "title": "Uncalibrated Model Output",
                            "message": "Simulated levels are illustrative placeholders (calibrated=false). Only relative changes across shock scenarios carry signal.",
                        },
                        {
                            "type": "stat_grid",
                            "items": [
                                {"label": "Blocs", "value": "US / CA / GLOBAL", "status": "info"},
                                {"label": "Sectors", "value": 11, "status": "neutral"},
                                {"label": "Calibrated", "value": "False", "status": "warn"},
                            ],
                        },
                        {
                            "type": "action_bar",
                            "actions": [{"label": "Refresh Briefing", "method": "GET", "path": "/briefing"}],
                        },
                    ],
                }
            ],
        }
