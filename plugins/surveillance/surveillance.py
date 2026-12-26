"""Experimental personal journal behavior heuristics plugin."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.ext.sdk import Plugin, PluginContext, command

REVENGE_WINDOW_MIN = 60
OVERTRADE_DAILY_CAP = 5
CUT_MIN_R = 0.30


class SurveillancePlugin(Plugin):
    slug = "surveillance"
    version = "1.0.0"
    description = "Personal deterministic trade-journal behavior heuristics."
    permissions = ["routes.mount", "ui.panel", "agent.tools"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @command("check_behavior", permission="agent.tools")
    def check_behavior(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        trades = payload.get("trades") if isinstance(payload.get("trades"), list) else []
        early_cuts = [
            t for t in trades if isinstance(t, dict) and isinstance(t.get("r_multiple"), (int, float)) and 0 < t["r_multiple"] < CUT_MIN_R
        ]
        by_day: dict[str, int] = {}
        for t in trades:
            if isinstance(t, dict) and t.get("date"):
                d = str(t["date"])
                by_day[d] = by_day.get(d, 0) + 1
        overtrade_days = sorted(d for d, c in by_day.items() if c >= OVERTRADE_DAILY_CAP)
        return {
            "ok": True,
            "trades_scanned": len(trades),
            "early_cut_count": len(early_cuts),
            "overtrade_days": overtrade_days,
            "note": "Personal journal self-review heuristic — not regulatory surveillance.",
        }

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/rules")
        def rules():
            return {
                "ok": True,
                "rules": [
                    {"id": "revenge_window_min", "threshold": REVENGE_WINDOW_MIN, "unit": "minutes"},
                    {"id": "overtrade_daily_cap", "threshold": OVERTRADE_DAILY_CAP, "unit": "trades/day"},
                    {"id": "cut_min_r", "threshold": CUT_MIN_R, "unit": "R"},
                ],
            }

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        return {
            "title": "Behavior Review",
            "subtitle": "Personal deterministic trade-journal heuristics.",
            "views": [
                {
                    "id": "main",
                    "title": "Journal Heuristics",
                    "data_endpoint": "GET /rules",
                    "blocks": [
                        {
                            "type": "alert",
                            "tone": "info",
                            "title": "Self-Review Aid Only",
                            "message": "Flags simple rule-based patterns in personal trade journals. Not regulatory or institutional trade surveillance.",
                        },
                        {
                            "type": "table",
                            "title": "Heuristic Thresholds",
                            "columns": [
                                {"key": "id", "label": "Rule"},
                                {"key": "threshold", "label": "Threshold", "format": "number"},
                                {"key": "unit", "label": "Unit"},
                            ],
                            "rows": [
                                {"id": "revenge_window_min", "threshold": REVENGE_WINDOW_MIN, "unit": "minutes"},
                                {"id": "overtrade_daily_cap", "threshold": OVERTRADE_DAILY_CAP, "unit": "trades/day"},
                                {"id": "cut_min_r", "threshold": CUT_MIN_R, "unit": "R"},
                            ],
                        },
                    ],
                }
            ],
        }
