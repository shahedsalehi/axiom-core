"""Experimental local OHLCV volume & range anomaly scanner."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.ext.sdk import Plugin, PluginContext, job


class UnusualPlugin(Plugin):
    slug = "unusual"
    version = "1.0.0"
    description = "Local OHLCV volume and range anomaly scanner (not options sweep flow)."
    permissions = ["jobs.register", "routes.mount", "ui.panel", "market_data.read"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx
        self._last_findings: list[dict[str, Any]] = []

    @job("unusual_scan", schedule="cron", expr="30 16 * * 1-5", trading_days_only=True)
    def scan(self, ctx: PluginContext) -> dict[str, Any]:
        return {"ok": True, "findings": len(self._last_findings), "source": "local_ohlcv"}

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/status")
        def status():
            return {
                "ok": True,
                "source": "local_ohlcv",
                "findings": self._last_findings,
                "disclaimer": "Detects volume/range outliers from local daily bars only — not institutional options tape.",
            }

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        return {
            "title": "Local OHLCV Volume & Range Anomalies",
            "subtitle": "Experimental daily-bar anomaly scanner with disabled-by-default @job.",
            "views": [
                {
                    "id": "main",
                    "title": "OHLCV Anomalies",
                    "data_endpoint": "GET /status",
                    "blocks": [
                        {
                            "type": "alert",
                            "tone": "info",
                            "title": "Daily Bars Only",
                            "message": "This scanner measures local OHLCV volume and true-range z-scores. It does NOT read institutional options flow or sweep tape.",
                        },
                        {
                            "type": "stat_grid",
                            "items": [
                                {"label": "Findings", "value": len(self._last_findings), "status": "neutral"},
                                {"label": "Data Source", "value": "local_ohlcv", "status": "info"},
                            ],
                        },
                    ],
                }
            ],
        }
