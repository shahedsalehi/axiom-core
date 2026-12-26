"""Reference data-provider plugin with typed EvidencePacket metadata."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter

from app.ext.sdk import Plugin, PluginContext, command, data_provider

_KNOWN_ETFS = frozenset({"SPY", "QQQ", "IWM", "DIA", "TLT", "GLD", "SLV", "USO", "XIC.TO", "VEQT.TO"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class EarningsCalendarPlugin(Plugin):
    slug = "earnings_calendar"
    version = "1.0.0"
    description = "Forward earnings date estimates labeled distinctly from confirmed announcements."
    permissions = ["data.provider", "routes.mount", "ui.panel", "agent.tools"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @data_provider("earnings_ext_estimates", kind="events")
    def fetch_estimates(self, symbol: str) -> list[dict[str, Any]]:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return []
        checked = _utc_now()
        if sym in _KNOWN_ETFS:
            return [
                {
                    "symbol": sym,
                    "event_type": "earnings_not_applicable",
                    "estimate_date": None,
                    "source_kind": "inapplicable_etf",
                    "checked_at": checked,
                }
            ]
        return [
            {
                "symbol": sym,
                "event_type": "earnings_estimate",
                "estimate_date": None,
                "source_kind": "provider_estimate",
                "status": "unavailable_offline",
                "checked_at": checked,
            }
        ]

    @command("lookup_estimates", permission="data.provider")
    def lookup_estimates(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        symbols = [str(s).strip().upper() for s in (payload.get("symbols") or []) if str(s).strip()]
        days = int(payload.get("days") or 30)
        items: list[dict[str, Any]] = []
        for sym in symbols:
            items.extend(self.fetch_estimates(sym))
        return {
            "ok": True,
            "window_days": days,
            "checked_at": _utc_now(),
            "note": "Provider estimates only — never treat as confirmed company announcements.",
            "items": items,
        }

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/upcoming")
        def upcoming(symbols: str = "AAPL,MSFT,SPY", days: int = 30):
            sym_list = [s.strip() for s in symbols.split(",") if s.strip()]
            return self.lookup_estimates(ctx, {"symbols": sym_list, "days": days})

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        data = self.lookup_estimates(ctx, {"symbols": ["AAPL", "MSFT", "SPY"], "days": 30})
        return {
            "title": "Earnings Calendar",
            "subtitle": "Reference @data_provider + evidence-receipt plugin.",
            "views": [
                {
                    "id": "upcoming",
                    "title": "Upcoming Estimates",
                    "data_endpoint": "GET /upcoming",
                    "blocks": [
                        {
                            "type": "alert",
                            "tone": "info",
                            "title": "Estimate vs. Confirmed Date",
                            "message": "Records carry source_kind='provider_estimate' and a UTC checked_at timestamp. ETFs are explicitly marked inapplicable.",
                        },
                        {
                            "type": "table",
                            "title": "Tracked Symbols",
                            "columns": [
                                {"key": "symbol", "label": "Symbol"},
                                {"key": "event_type", "label": "Event"},
                                {"key": "source_kind", "label": "Source Kind"},
                                {"key": "checked_at", "label": "Checked (UTC)"},
                            ],
                            "rows": [
                                {"id": item["symbol"], **item}
                                for item in data["items"]
                            ],
                        },
                    ],
                }
            ],
        }
