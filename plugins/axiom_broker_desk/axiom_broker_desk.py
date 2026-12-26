"""Optional swing-trading desk plugin (paper-first, live unarmed by default).

Implements the pure risk-budget sizing preview and Telegram remote-approval
configuration schema while keeping all live trading globally unarmed unless
explicitly armed by an administrator.
"""

from __future__ import annotations

import math
from typing import Any

from fastapi import APIRouter, Request

from app.ext.sdk import Plugin, PluginContext, command, job


class AxiomBrokerDeskPlugin(Plugin):
    slug = "axiom_broker_desk"
    version = "1.0.0"
    description = "Personal swing-trading desk & optional Telegram remote paper-trade approval plugin."
    permissions = [
        "routes.mount",
        "ui.panel",
        "agent.tools",
        "market_data.read",
        "jobs.register",
        "events.subscribe",
        "events.publish",
        "broker.paper",
    ]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @job("guard_check", schedule="interval", expr="30m", trading_days_only=True)
    def guard_check(self, ctx: PluginContext) -> dict[str, Any]:
        return {"ok": True, "action": "report_only", "auto_open": False}

    def _readiness(self, ctx: PluginContext) -> dict[str, Any]:
        mode = str(ctx.config.get("mode") or "paper")
        tg_enabled = bool(ctx.config.get("telegram_enabled", False))
        paper_configured = bool(ctx.config.get("alpaca_paper_key") and ctx.config.get("alpaca_paper_secret"))
        return {
            "ok": True,
            "mode": mode,
            "live_armed": False,
            "paper_credentials_configured": paper_configured,
            "telegram_enabled": tg_enabled,
            "short_selling_allowed": False,
            "note": "Paper-first by default. Live trading requires explicit broker.live grant + global 30-day arming.",
        }

    @command("paper_preview", permission="broker.paper")
    def paper_preview(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        symbol = str(payload.get("symbol") or "").strip().upper()
        side = str(payload.get("side") or "buy").strip().lower()
        if side == "short":
            return {"ok": False, "reason": "short selling is forbidden by default swing policy (use inverse ETF or long put)"}
        try:
            entry = float(payload["entry"])
            stop = float(payload["stop"])
            nav = float(payload["household_nav"])
        except (KeyError, TypeError, ValueError):
            return {"ok": False, "reason": "entry, stop, and household_nav must be numeric"}
        if entry <= 0 or nav <= 0:
            return {"ok": False, "reason": "entry and household_nav must be positive"}
        if stop <= 0 or stop >= entry:
            return {"ok": False, "reason": "long equity position requires 0 < stop < entry"}

        risk_pct = float(ctx.config.get("risk_pct") or 1.0)
        max_pos_pct = float(ctx.config.get("max_position_pct") or 10.0)
        risk_budget = nav * (risk_pct / 100.0)
        per_share_risk = abs(entry - stop)
        raw_qty = math.floor(risk_budget / per_share_risk)
        cap_qty = math.floor((nav * (max_pos_pct / 100.0)) / entry)
        qty = max(0, min(raw_qty, cap_qty))
        return {
            "ok": qty > 0,
            "symbol": symbol,
            "side": "buy",
            "order_class": "oto_gtc",
            "entry": entry,
            "stop": stop,
            "household_nav": nav,
            "risk_budget": round(risk_budget, 2),
            "per_share_risk": round(per_share_risk, 4),
            "qty": qty,
            "notional": round(qty * entry, 2),
            "capped_by_position_limit": raw_qty > cap_qty,
            "dry_run": True,
        }

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/readiness")
        def readiness():
            return self._readiness(ctx)

        @r.get("/book")
        def book():
            return {"ok": True, "mode": str(ctx.config.get("mode") or "paper"), "positions": [], "note": "Connect broker desk OMS for live book sync."}

        @r.post("/paper-preview")
        async def preview(request: Request):
            body = await request.json()
            return self.paper_preview(ctx, body if isinstance(body, dict) else {})

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        rd = self._readiness(ctx)
        return {
            "title": "Swing Desk",
            "subtitle": "Optional personal swing-trading desk & remote Telegram paper-approval layer.",
            "views": [
                {
                    "id": "main",
                    "title": "Swing Desk",
                    "data_endpoint": "GET /readiness",
                    "blocks": [
                        {
                            "type": "tabs",
                            "items": [
                                {
                                    "id": "readiness",
                                    "label": "Readiness & Policy",
                                    "blocks": [
                                        {
                                            "type": "alert",
                                            "tone": "info",
                                            "title": "Paper-First · Live Unarmed by Default",
                                            "message": "This plugin requests broker.paper only. Live trading stays disabled unless broker.live is granted AND the global 30-day arm record is active.",
                                        },
                                        {
                                            "type": "stat_grid",
                                            "items": [
                                                {"label": "Mode", "value": rd["mode"].upper(), "status": "info"},
                                                {"label": "Live Armed", "value": "No", "status": "gain"},
                                                {"label": "Short Selling", "value": "Forbidden", "status": "neutral"},
                                                {"label": "Telegram Remote", "value": "On" if rd["telegram_enabled"] else "Off", "status": "info" if rd["telegram_enabled"] else "neutral"},
                                            ],
                                        },
                                    ],
                                },
                                {
                                    "id": "sizing",
                                    "label": "Paper Sizing Preview",
                                    "blocks": [
                                        {
                                            "type": "form",
                                            "title": "Risk-Budget Size Preview (Dry Run)",
                                            "description": "qty = floor(risk_budget / |entry - stop|), capped by max_position_pct.",
                                            "fields": [
                                                {"name": "symbol", "type": "text", "label": "Symbol", "default": "SPY", "required": True},
                                                {"name": "entry", "type": "number", "label": "Entry ($)", "default": 500.0, "required": True},
                                                {"name": "stop", "type": "number", "label": "Stop ($)", "default": 485.0, "required": True},
                                                {"name": "household_nav", "type": "number", "label": "Household NAV ($)", "default": 50000.0, "required": True},
                                            ],
                                            "submit": {"label": "Preview Size", "method": "POST", "path": "/paper-preview"},
                                        }
                                    ],
                                },
                                {
                                    "id": "telegram",
                                    "label": "Remote Telegram Approvals",
                                    "blocks": [
                                        {
                                            "type": "markdown",
                                            "title": "How Remote Paper Approvals Work",
                                            "content": "1. Configure `telegram_bot_token` and `telegram_chat_id` under **Plugins → axiom_broker_desk → Settings**.\n2. Tokens are masked on read and redacted from audit logs.\n3. Approval buttons carry HMAC-signed, single-use `ax:<id>.<sig16>` intents claimed atomically before calling the OMS.\n4. Closed markets queue intents for the 09:35 window and re-gate on fresh prices.",
                                        }
                                    ],
                                },
                            ],
                        }
                    ],
                }
            ],
        }
