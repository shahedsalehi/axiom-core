"""Optional crypto research extension plugin."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.ext.sdk import Plugin, PluginContext, command, data_provider

_DEFAULT_PAIRS = ("BTC-USD", "ETH-USD", "SOL-USD")


class AxiomCryptoPlugin(Plugin):
    slug = "axiom_crypto"
    version = "1.0.0"
    description = "Optional crypto research extension (24/7 asset class)."
    permissions = ["routes.mount", "ui.panel", "market_data.read", "data.provider", "agent.tools"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @data_provider("crypto_bars", kind="bars")
    def fetch_bars(self, symbol: str) -> list[dict[str, Any]]:
        return []

    @command("overview", permission="market_data.read")
    def overview(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "pairs": [{"id": p, "symbol": p, "session": "24/7"} for p in _DEFAULT_PAIRS],
        }

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/overview")
        def get_overview():
            return self.overview(ctx, {})

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        rows = [{"id": p, "symbol": p, "session": "24/7"} for p in _DEFAULT_PAIRS]
        return {
            "title": "Crypto Lab",
            "subtitle": "Optional 24/7 crypto research extension.",
            "views": [
                {
                    "id": "main",
                    "title": "Crypto Pairs",
                    "data_endpoint": "GET /overview",
                    "blocks": [
                        {
                            "type": "stat_grid",
                            "items": [
                                {"label": "Default Pairs", "value": len(rows), "status": "info"},
                                {"label": "Calendar", "value": "24/7", "status": "neutral"},
                            ],
                        },
                        {
                            "type": "table",
                            "title": "Tracked Pairs",
                            "columns": [
                                {"key": "symbol", "label": "Symbol"},
                                {"key": "session", "label": "Session"},
                            ],
                            "rows": rows,
                        },
                    ],
                }
            ],
        }
