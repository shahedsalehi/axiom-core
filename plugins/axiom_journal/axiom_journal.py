"""Optional trade journal & research memos plugin."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request

from app.ext.sdk import Plugin, PluginContext, command, hook


class AxiomJournalPlugin(Plugin):
    slug = "axiom_journal"
    version = "1.0.0"
    description = "Personal trade journal and research memos backed by ctx.kv."
    permissions = ["files.write", "events.subscribe", "routes.mount", "ui.panel", "agent.tools"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @hook("plan.saved")
    def on_plan_saved(self, payload: dict[str, Any]) -> None:
        pid = payload.get("plan_id")
        if pid:
            self.ctx.log.info("Plan saved hook observed: %s", pid)

    def _entries(self, ctx: PluginContext) -> list[dict[str, Any]]:
        try:
            data = ctx.kv.get("entries", [])
            return data if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    @command("list_entries", permission="files.write")
    def list_entries(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        entries = self._entries(ctx)
        return {"ok": True, "count": len(entries), "entries": entries}

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/entries")
        def get_entries():
            return self.list_entries(ctx, {})

        @r.post("/entries")
        async def add_entry(request: Request):
            body = await request.json()
            entry = {
                "id": f"j-{len(self._entries(ctx)) + 1}",
                "symbol": str((body or {}).get("symbol") or "").upper(),
                "note": str((body or {}).get("note") or ""),
                "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            }
            entries = self._entries(ctx)
            entries.append(entry)
            ctx.kv.set("entries", entries)
            return {"ok": True, "entry": entry}

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        entries = self._entries(ctx)
        return {
            "title": "Journal & Memos",
            "subtitle": "Personal trade journal backed by namespaced SQLite KV.",
            "views": [
                {
                    "id": "main",
                    "title": "Journal",
                    "data_endpoint": "GET /entries",
                    "blocks": [
                        {
                            "type": "tabs",
                            "items": [
                                {
                                    "id": "entries",
                                    "label": "Journal Entries",
                                    "blocks": [
                                        {
                                            "type": "table",
                                            "title": "Entries",
                                            "columns": [
                                                {"key": "symbol", "label": "Symbol"},
                                                {"key": "note", "label": "Note"},
                                                {"key": "created_at", "label": "Created"},
                                            ],
                                            "rows": entries,
                                        },
                                        {
                                            "type": "form",
                                            "title": "Log Entry",
                                            "fields": [
                                                {"name": "symbol", "type": "text", "label": "Symbol", "required": True},
                                                {"name": "note", "type": "textarea", "label": "Thesis / Outcome Note", "required": True},
                                            ],
                                            "submit": {"label": "Save Entry", "method": "POST", "path": "/entries"},
                                        },
                                    ],
                                },
                                {
                                    "id": "memos",
                                    "label": "Research Memos",
                                    "blocks": [
                                        {
                                            "type": "markdown",
                                            "title": "Memos",
                                            "content": "Capture post-close lessons and link them to saved Plan IDs.",
                                        }
                                    ],
                                },
                            ],
                        }
                    ],
                }
            ],
        }
