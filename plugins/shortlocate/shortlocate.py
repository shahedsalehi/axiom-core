"""Experimental realized-vol borrow-fee heuristic plugin."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.ext.sdk import Plugin, PluginContext, command

_FEE_BUCKETS = ((15.0, 15), (30.0, 25), (50.0, 50), (75.0, 100))


def _bucket_fee(vol_pct: float) -> int:
    for threshold, fee_bp in _FEE_BUCKETS:
        if vol_pct < threshold:
            return fee_bp
    return 200


class ShortLocatePlugin(Plugin):
    slug = "shortlocate"
    version = "1.0.0"
    description = "Volatility-bucket borrow fee heuristic (not live prime-broker locate data)."
    permissions = ["routes.mount", "ui.panel", "market_data.read", "agent.tools"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @command("estimate_fee", permission="market_data.read")
    def estimate_fee(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        symbol = str(payload.get("symbol") or "SPY").strip().upper()
        vol_raw = payload.get("annualized_vol_pct")
        if vol_raw is None:
            return {
                "ok": True,
                "symbol": symbol,
                "borrow_fee_bp": None,
                "source": "heuristic_realized_vol",
                "calibrated": False,
                "policy_warning": "Axiom default swing policy forbids short selling.",
                "disclaimer": "Pass annualized_vol_pct or connect bar cache; this is not a live borrow quote.",
            }
        vol_pct = float(vol_raw)
        return {
            "ok": True,
            "symbol": symbol,
            "annualized_vol_pct": vol_pct,
            "borrow_fee_bp": _bucket_fee(vol_pct),
            "source": "heuristic_realized_vol",
            "calibrated": False,
            "policy_warning": "Axiom default swing policy forbids short selling.",
        }

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/estimate")
        def get_estimate(symbol: str = "SPY", annualized_vol_pct: float | None = None):
            return self.estimate_fee(ctx, {"symbol": symbol, "annualized_vol_pct": annualized_vol_pct})

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        return {
            "title": "Short Locate (Heuristic)",
            "subtitle": "Experimental volatility-bucket borrow fee estimator.",
            "views": [
                {
                    "id": "main",
                    "title": "Borrow Fee Heuristic",
                    "data_endpoint": "GET /estimate",
                    "blocks": [
                        {
                            "type": "alert",
                            "tone": "warn",
                            "title": "Heuristic Only — Not a Live Locate Desk",
                            "message": "Borrow fees are estimated from a 4-tier realized-volatility bucket table (calibrated=false). Axiom's default swing policy forbids short selling.",
                        },
                        {
                            "type": "form",
                            "title": "Check Volatility Bucket",
                            "fields": [
                                {"name": "symbol", "type": "text", "label": "Symbol", "default": "SPY", "required": True},
                                {"name": "annualized_vol_pct", "type": "number", "label": "20d Realized Vol (%)", "default": 22.0},
                            ],
                            "submit": {"label": "Estimate (GET)", "method": "GET", "path": "/estimate"},
                        },
                    ],
                }
            ],
        }
