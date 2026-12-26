"""HelloNotifier: the reference axiom.ext plugin.

Subscribes to ``brief.completed`` (emitted after morning briefs land) and
offers a trivially testable ``ping`` command. Copy this directory, rename the
slug, and edit to build your own plugin.
"""

from __future__ import annotations

from app.ext.sdk import Plugin, PluginContext, command, hook


class HelloNotifier(Plugin):
    slug = "hello_notifier"
    version = "0.1.0"
    description = "Waves hello when a morning brief completes; answers the 'ping' command."
    permissions = ["events.subscribe"]

    def __init__(self) -> None:
        self.ctx: PluginContext | None = None
        self.greetings: list[dict] = []

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx
        ctx.log.info("hello_notifier ready (greeting=%s)", ctx.config.get("greeting", "hello"))

    def teardown(self) -> None:
        self.ctx = None

    @hook("brief.completed")
    def on_brief_completed(self, payload: dict) -> None:
        greeting = self.ctx.config.get("greeting", "hello") if self.ctx else "hello"
        note = {"brief_id": payload.get("brief_id"), "greeting": greeting}
        self.greetings.append(note)
        if self.ctx:
            self.ctx.log.info("Brief completed: %s", note)

    @command("ping")
    def ping(self, ctx: PluginContext, payload: dict) -> dict:
        return {"pong": True, "plugin": self.slug}
