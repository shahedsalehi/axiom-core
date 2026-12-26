"""Optional Black-Scholes pricing plugin (pure stdlib math, zero lookahead)."""

from __future__ import annotations

import math
from typing import Any

from fastapi import APIRouter, Request

from app.ext.sdk import Plugin, PluginContext, command


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs(spot: float, strike: float, dte: int, iv: float, rate: float, kind: str) -> dict[str, float]:
    t = max(dte, 1) / 365.0
    sigma = max(iv, 1e-6)
    s = max(spot, 1e-6)
    k = max(strike, 1e-6)
    d1 = (math.log(s / k) + (rate + 0.5 * sigma * sigma) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    if kind == "put":
        price = k * math.exp(-rate * t) * _norm_cdf(-d2) - s * _norm_cdf(-d1)
        delta = _norm_cdf(d1) - 1.0
    else:
        price = s * _norm_cdf(d1) - k * math.exp(-rate * t) * _norm_cdf(d2)
        delta = _norm_cdf(d1)
    return {"price": round(price, 4), "delta": round(delta, 4)}


class AxiomOptionsPlugin(Plugin):
    slug = "axiom_options"
    version = "1.0.0"
    description = "Theoretical Black-Scholes options pricing (single-leg long-only policy)."
    permissions = ["routes.mount", "ui.panel", "market_data.read", "agent.tools"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @command("bs_price", permission="market_data.read")
    def bs_price(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        spot = float(payload.get("spot") or 100.0)
        strike = float(payload.get("strike") or 100.0)
        dte = int(payload.get("dte") or 45)
        iv = float(payload.get("iv") or 0.25)
        rate = float(payload.get("rate") or 0.04)
        kind = str(payload.get("kind") or "call").lower()
        if kind not in ("call", "put"):
            kind = "call"
        out = _bs(spot, strike, dte, iv, rate, kind)
        return {
            "ok": True,
            "kind": kind,
            "value": out["price"],
            "unit": "USD",
            "delta": out["delta"],
            "calibrated": False,
            "note": "Theoretical Black-Scholes model output — not a live option quote.",
        }

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/defaults")
        def defaults():
            return {"ok": True, "dte_min": 21, "dte_max": 75, "policy": "single-leg long only"}

        @r.post("/price")
        async def price(request: Request):
            body = await request.json()
            return self.bs_price(ctx, body if isinstance(body, dict) else {})

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        return {
            "title": "Options Lab",
            "subtitle": "Theoretical Black-Scholes pricing & delta.",
            "views": [
                {
                    "id": "main",
                    "title": "BS Pricer",
                    "data_endpoint": "GET /defaults",
                    "blocks": [
                        {
                            "type": "alert",
                            "tone": "info",
                            "title": "Single-Leg Long Only",
                            "message": "Default swing policy allows single-leg long options only (DTE 21-75, premium-sized, no spreads or selling premium). Output is theoretical model value.",
                        },
                        {
                            "type": "form",
                            "title": "Black-Scholes Calculator",
                            "fields": [
                                {"name": "spot", "type": "number", "label": "Spot ($)", "default": 500.0, "required": True},
                                {"name": "strike", "type": "number", "label": "Strike ($)", "default": 505.0, "required": True},
                                {"name": "dte", "type": "integer", "label": "DTE (days)", "default": 45, "required": True},
                                {"name": "iv", "type": "number", "label": "Implied Vol (0.25 = 25%)", "default": 0.20, "required": True},
                                {"name": "kind", "type": "select", "label": "Type", "default": "call", "options": ["call", "put"]},
                            ],
                            "submit": {"label": "Price Option", "method": "POST", "path": "/price"},
                        },
                    ],
                }
            ],
        }
