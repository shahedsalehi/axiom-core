"""Tests for dynamic MCP tool curation and read-only plugin tool export."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core import permissions
from app.ext import loader
from app.ext.sdk import PluginContext
from axiom_mcp import curation, server


class _FakeClient:
    def __init__(self, health: dict, mcp_tools: list[dict] | None = None):
        self.base_url = "http://fake"
        self.token = ""
        self._health = health
        self._mcp_tools = mcp_tools or []

    def request(self, method: str, path: str, *, json_body=None, timeout=None):
        if path == "/api/health":
            return self._health
        if path == "/api/plugins/mcp-tools":
            return {"ok": True, "tools": self._mcp_tools}
        if path.startswith("/api/plugins/") and "/commands/" in path:
            return {
                "ok": True,
                "value": 42,
                "_plugin_source": "plugin:demo_mcp",
                "_epistemic_calibrated": False,
                "_sha256": ["deadbeef1234567890"],
            }
        return {"ok": True}


@pytest.fixture(autouse=True)
def _clean():
    loader.reset()
    permissions.revoke_all()
    yield
    loader.reset()
    permissions.revoke_all()


def test_dynamic_tools_drops_economy_when_disabled():
    client = _FakeClient(
        health={"modules": {"names": ["agent", "plans", "backtests"]}, "plugins": {"loaded": []}},
    )
    names = [t.name for t in curation.dynamic_tools(client)]
    assert "economy_state" not in names
    assert "sessions" in names


def test_dynamic_tools_keeps_economy_when_plugin_loaded():
    client = _FakeClient(
        health={"modules": {"names": ["agent", "plans"]}, "plugins": {"loaded": ["axiom-economy"]}},
    )
    names = [t.name for t in curation.dynamic_tools(client)]
    assert "economy_state" in names


def test_dynamic_tools_exports_only_read_only_opted_in_plugin_tools(tmp_path: Path):
    pkg = tmp_path / "demo_mcp"
    pkg.mkdir()
    (pkg / "plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "slug": "demo_mcp",
                "version": "1.0.0",
                "description": "MCP demo",
                "entrypoint": "mod:McpDemo",
                "permissions": ["agent.tools"],
                "tools": [
                    {
                        "name": "demo_read",
                        "description": "Safe read tool",
                        "command": "read_cmd",
                        "mutates": False,
                        "mcp_export": True,
                        "evidence": {"kind": "simulation", "calibrated": False},
                    },
                    {
                        "name": "demo_write",
                        "description": "Mutating tool",
                        "command": "write_cmd",
                        "mutates": True,
                        "mcp_export": True,
                    },
                    {
                        "name": "demo_private",
                        "description": "Not exported",
                        "command": "read_cmd",
                        "mutates": False,
                        "mcp_export": False,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "mod.py").write_text(
        """
from app.ext.sdk import Plugin, command
class McpDemo(Plugin):
    slug = "demo_mcp"
    version = "1.0.0"
    @command("read_cmd", permission="agent.tools")
    def read_cmd(self, ctx, payload):
        return {"ok": True, "val": 1}
    @command("write_cmd", permission="agent.tools")
    def write_cmd(self, ctx, payload):
        return {"ok": True}
""",
        encoding="utf-8",
    )
    loader.load_all(tmp_path, lambda m: PluginContext(m["slug"], data_dir=tmp_path / "data"))
    exported = loader.mcp_export_tools()
    assert [e["name"] for e in exported] == ["demo_read"]

    client = _FakeClient(
        health={"modules": {"names": ["agent", "econ"]}, "plugins": {"loaded": ["demo_mcp"]}},
        mcp_tools=exported,
    )
    tools = curation.dynamic_tools(client)
    names = [t.name for t in tools]
    assert "demo_read" in names
    assert "demo_write" not in names
    assert "demo_private" not in names

    # Check server tools/call attaches _provenance
    reply = server.handle_request(
        client,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "demo_read", "arguments": {}}},
    )
    payload = json.loads(reply["result"]["content"][0]["text"])
    assert "calibrated=false" in payload["_provenance"].lower()
    assert "deadbeef1234" in payload["_provenance"].lower()

    loader.unload("demo_mcp")
    assert loader.mcp_export_tools() == []
