"""Reference CRUD plugin using ctx.kv, dynamic routes, declarative UI, and agent tools."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.ext.sdk import Plugin, PluginContext, command

_KV_KEY = "lists"


def _normalize_symbols(raw: Any) -> list[str]:
    if isinstance(raw, str):
        parts = [p.strip().upper() for p in raw.replace(";", ",").split(",")]
    elif isinstance(raw, list):
        parts = [str(p).strip().upper() for p in raw]
    else:
        return []
    return sorted({p for p in parts if p})


class WatchlistsPlugin(Plugin):
    slug = "watchlists"
    version = "1.0.0"
    description = "Reference CRUD watchlists plugin backed by namespaced SQLite KV."
    permissions = ["files.write", "routes.mount", "ui.panel", "agent.tools"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    def _read_all(self, ctx: PluginContext) -> dict[str, list[str]]:
        try:
            data = ctx.kv.get(_KV_KEY, {})
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    @command("list_watchlists", permission="files.write")
    def list_watchlists(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        lists = self._read_all(ctx)
        rows = [{"id": name, "name": name, "symbols": ", ".join(syms), "count": len(syms)} for name, syms in sorted(lists.items())]
        return {"ok": True, "count": len(rows), "lists": rows}

    @command("save_watchlist", permission="files.write")
    def save_watchlist(self, ctx: PluginContext, payload: dict[str, Any]) -> dict[str, Any]:
        name = str(payload.get("name") or "").strip()
        symbols = _normalize_symbols(payload.get("symbols"))
        if not name:
            return {"ok": False, "error": "watchlist name is required"}
        if not symbols:
            return {"ok": False, "error": "at least one ticker symbol is required"}
        lists = self._read_all(ctx)
        lists[name] = symbols
        ctx.kv.set(_KV_KEY, lists)
        return {"ok": True, "name": name, "symbols": symbols, "count": len(symbols)}

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/lists")
        def get_lists():
            return self.list_watchlists(ctx, {})

        @r.post("/lists")
        async def post_list(request: Request):
            body = await request.json()
            res = self.save_watchlist(ctx, body if isinstance(body, dict) else {})
            if not res.get("ok"):
                raise HTTPException(status_code=400, detail=res.get("error", "invalid watchlist"))
            return res

        @r.delete("/lists/{name}")
        def delete_list(name: str):
            lists = self._read_all(ctx)
            if name not in lists:
                raise HTTPException(status_code=404, detail=f"watchlist '{name}' not found")
            lists.pop(name)
            ctx.kv.set(_KV_KEY, lists)
            return {"ok": True, "deleted": name}

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        lists = self._read_all(ctx)
        rows = [
            {"id": name, "name": name, "symbols": ", ".join(syms), "count": len(syms)}
            for name, syms in sorted(lists.items())
        ]
        total_symbols = sum(len(syms) for syms in lists.values())
        return {
            "title": "Watchlists",
            "subtitle": "Reference CRUD plugin backed by namespaced SQLite KV.",
            "views": [
                {
                    "id": "main",
                    "title": "Watchlists",
                    "data_endpoint": "GET /lists",
                    "blocks": [
                        {
                            "type": "stat_grid",
                            "items": [
                                {"label": "Watchlists", "value": len(rows), "status": "info"},
                                {"label": "Symbols", "value": total_symbols, "status": "neutral"},
                            ],
                        },
                        {
                            "type": "table",
                            "title": "Saved Watchlists",
                            "columns": [
                                {"key": "name", "label": "Name"},
                                {"key": "symbols", "label": "Symbols"},
                                {"key": "count", "label": "Count", "format": "number"},
                            ],
                            "rows": rows,
                            "row_actions": [
                                {"label": "Remove", "method": "DELETE", "path": "/lists/{id}", "variant": "outline"}
                            ],
                        },
                        {
                            "type": "form",
                            "title": "Create or Update Watchlist",
                            "fields": [
                                {"name": "name", "type": "text", "label": "List Name", "required": True, "placeholder": "core-etfs"},
                                {"name": "symbols", "type": "text", "label": "Symbols (comma-separated)", "required": True, "placeholder": "SPY, QQQ, XIC.TO"},
                            ],
                            "submit": {"label": "Save Watchlist", "method": "POST", "path": "/lists"},
                        },
                    ],
                }
            ],
        }
