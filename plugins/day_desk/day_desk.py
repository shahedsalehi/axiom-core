"""Experimental fail-closed intraday simulator plugin.

Never fabricates equity, zero losses, or PDT headroom when the live broker
snapshot is unavailable — unverified state strictly returns status='unknown'.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from app.ext.sdk import Plugin, PluginContext


class DayDeskPlugin(Plugin):
    slug = "day_desk"
    version = "1.0.0"
    description = "Fail-closed intraday simulator (refuses live day entries on stale/unverified snapshots)."
    permissions = ["routes.mount", "ui.panel"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    def guard_status(self, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
        if not snapshot or not snapshot.get("verified_at"):
            return {
                "ok": True,
                "mode": "simulator",
                "status": "unknown",
                "live_entry_allowed": False,
                "reason": "Account equity, intraday P&L, and rolling day-trade count have not been verified.",
            }
        return {
            "ok": True,
            "mode": "simulator",
            "status": "verified_snapshot",
            "live_entry_allowed": False,
            "snapshot_verified_at": snapshot["verified_at"],
        }

    def simulate_check(self, payload: dict[str, Any]) -> dict[str, Any]:
        day_trades_5d = int(payload.get("day_trades_5d") or 0)
        intraday_pnl_pct = float(payload.get("intraday_pnl_pct") or 0.0)
        reasons: list[str] = []
        if day_trades_5d >= 3:
            reasons.append("PDT limit reached (>= 3 day trades in 5 sessions)")
        if intraday_pnl_pct <= -2.0:
            reasons.append("Simulated daily loss cap breached (<= -2.0%)")
        return {
            "ok": True,
            "mode": "simulator",
            "allowed_in_sim": len(reasons) == 0,
            "reasons": reasons,
            "note": "Simulation only — does not authorize live orders.",
        }

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/status")
        def status():
            return self.guard_status(None)

        @r.post("/simulate-check")
        async def sim_check(request: Request):
            body = await request.json()
            return self.simulate_check(body if isinstance(body, dict) else {})

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        st = self.guard_status(None)
        return {
            "title": "Day Desk (Simulator)",
            "subtitle": "Fail-closed intraday guard & PDT simulator.",
            "views": [
                {
                    "id": "main",
                    "title": "Intraday Simulator",
                    "data_endpoint": "GET /status",
                    "blocks": [
                        {
                            "type": "alert",
                            "tone": "warn",
                            "title": "Intraday Simulator — Fail-Closed",
                            "message": "Live day entries are refused when account equity, intraday P&L, and rolling PDT count are unverified (status='unknown').",
                        },
                        {
                            "type": "stat_grid",
                            "items": [
                                {"label": "Guard Status", "value": st["status"], "status": "warn"},
                                {"label": "Live Entry Allowed", "value": "No", "status": "loss"},
                                {"label": "Mode", "value": "Simulator", "status": "info"},
                            ],
                        },
                        {
                            "type": "form",
                            "title": "Simulate PDT & Daily Loss Check",
                            "fields": [
                                {"name": "day_trades_5d", "type": "integer", "label": "Day Trades (5d)", "default": 1},
                                {"name": "intraday_pnl_pct", "type": "number", "label": "Intraday P&L (%)", "default": -0.5},
                            ],
                            "submit": {"label": "Run Simulation Check", "method": "POST", "path": "/simulate-check"},
                        },
                    ],
                }
            ],
        }
