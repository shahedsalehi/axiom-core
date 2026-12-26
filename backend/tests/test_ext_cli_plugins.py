"""Tests for the `axiom plugin` CLI subcommand group."""

from __future__ import annotations

import json

from axiom_cli import cli


class _StubClient:
    def __init__(self):
        self.calls = []

    def plugins(self):
        self.calls.append("plugins")
        return {
            "plugins": [
                {"slug": "watchlists", "version": "1.0.0", "tier": "reference", "enabled": True, "description": "Watchlists"}
            ]
        }

    def plugin_enable(self, slug):
        self.calls.append(("enable", slug))
        return {"ok": True, "slug": slug}

    def plugin_disable(self, slug):
        self.calls.append(("disable", slug))
        return {"ok": True, "slug": slug}

    def plugin_reload(self):
        self.calls.append("reload")
        return {"ok": True, "reloaded": ["watchlists"]}

    def plugin_settings(self, slug):
        self.calls.append(("settings", slug))
        return {"ok": True, "slug": slug, "values": {"limit": 10}}

    def plugin_save_settings(self, slug, values):
        self.calls.append(("save_settings", slug, values))
        return {"ok": True, "slug": slug, "updated": list(values.keys())}


def test_axiom_plugin_cli_commands(capsys):
    c = _StubClient()
    assert cli.main(["--json", "plugin", "list"], client=c) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["plugins"][0]["slug"] == "watchlists"

    assert cli.main(["plugin", "enable", "watchlists"], client=c) == 0
    assert cli.main(["plugin", "disable", "watchlists"], client=c) == 0
    assert cli.main(["plugin", "reload"], client=c) == 0
    assert cli.main(["plugin", "config", "watchlists"], client=c) == 0
    assert cli.main(["plugin", "config", "watchlists", "set", "limit=25"], client=c) == 0

    assert ("enable", "watchlists") in c.calls
    assert ("disable", "watchlists") in c.calls
    assert "reload" in c.calls
    assert ("save_settings", "watchlists", {"limit": "25"}) in c.calls
