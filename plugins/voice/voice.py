"""Experimental optional TTS briefing plugin (cross-platform fail-soft)."""

from __future__ import annotations

import importlib.util
import sys
from typing import Any

from fastapi import APIRouter

from app.ext.sdk import Plugin, PluginContext, hook


class VoicePlugin(Plugin):
    slug = "voice"
    version = "1.0.0"
    description = "Optional TTS briefing exporter (gracefully reports unavailable on headless Linux)."
    permissions = ["events.subscribe", "files.write", "routes.mount", "ui.panel"]

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx
        self._last_brief_id: str | None = None

    @hook("brief.completed")
    def on_brief_completed(self, payload: dict[str, Any]) -> None:
        sid = payload.get("session_id")
        if sid:
            self._last_brief_id = str(sid)

    def _backend_status(self) -> dict[str, Any]:
        has_edge = importlib.util.find_spec("edge_tts") is not None
        has_sapi = sys.platform == "win32"
        backend = "edge-tts" if has_edge else ("win32-sapi" if has_sapi else "none")
        return {
            "ok": True,
            "available": backend != "none",
            "backend": backend,
            "platform": sys.platform,
            "last_brief_id": self._last_brief_id,
        }

    def routes(self, ctx: PluginContext) -> APIRouter:
        r = APIRouter()

        @r.get("/status")
        def status():
            return self._backend_status()

        @r.post("/synthesize")
        def synthesize():
            st = self._backend_status()
            if not st["available"]:
                return {
                    "ok": False,
                    "available": False,
                    "reason": "No TTS backend installed (install optional extra 'edge-tts' on Linux/Docker).",
                }
            return {
                "ok": True,
                "available": True,
                "backend": st["backend"],
                "note": "Dry synthesis check ok; invoke app.voice to render MP3/WAV.",
            }

        return r

    def ui_spec(self, ctx: PluginContext) -> dict[str, Any]:
        st = self._backend_status()
        return {
            "title": "Voice Briefing",
            "subtitle": "Optional TTS export subscribing to brief.completed.",
            "views": [
                {
                    "id": "main",
                    "title": "Briefing Audio",
                    "data_endpoint": "GET /status",
                    "blocks": [
                        {
                            "type": "alert",
                            "tone": "info",
                            "title": "Optional Platform Feature",
                            "message": "Requires edge-tts on Linux/Docker or Windows SAPI on win32. Fails softly when absent.",
                        },
                        {
                            "type": "stat_grid",
                            "items": [
                                {"label": "TTS Available", "value": "Yes" if st["available"] else "No", "status": "gain" if st["available"] else "warn"},
                                {"label": "Backend", "value": st["backend"], "status": "info"},
                                {"label": "Platform", "value": st["platform"], "status": "neutral"},
                            ],
                        },
                        {
                            "type": "action_bar",
                            "actions": [{"label": "Check Synthesis", "method": "POST", "path": "/synthesize"}],
                        },
                    ],
                }
            ],
        }
