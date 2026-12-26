"""Tests for declarative plugin UI schema validation and /api/plugins UI/nav endpoints."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import permissions
from app.ext import loader
from app.ext.sdk import PluginContext, validate_manifest
from app.ext.ui_schema import validate_ui_spec
from app.modules.plugins import router as plugins_router


@pytest.fixture(autouse=True)
def _clean():
    loader.reset()
    permissions.revoke_all()
    yield
    loader.reset()
    permissions.revoke_all()


def test_validate_ui_spec_accepts_all_8_blocks():
    spec = {
        "title": "Demo Panel",
        "blocks": [
            {"type": "stat_grid", "items": [{"label": "Items", "value": 3, "status": "info"}]},
            {
                "type": "table",
                "title": "Rows",
                "columns": [{"key": "symbol", "label": "Symbol"}],
                "rows": [{"id": "1", "symbol": "SPY"}],
                "row_actions": [{"label": "Remove", "method": "DELETE", "path": "/items/{id}"}],
            },
            {"type": "chart", "title": "Equity", "height": 260, "option": {"series": []}},
            {"type": "markdown", "content": "## Notes\nAll good."},
            {
                "type": "form",
                "title": "Add Symbol",
                "fields": [{"name": "symbol", "type": "text", "label": "Symbol", "required": True}],
                "submit": {"label": "Add", "method": "POST", "path": "/items"},
            },
            {"type": "action_bar", "actions": [{"label": "Refresh", "method": "POST", "path": "/refresh"}]},
            {"type": "alert", "tone": "warn", "title": "Note", "message": "Heuristic output."},
            {
                "type": "tabs",
                "items": [
                    {
                        "id": "overview",
                        "label": "Overview",
                        "blocks": [{"type": "markdown", "content": "Tab body"}],
                    }
                ],
            },
        ],
    }
    assert validate_ui_spec(spec) == spec


@pytest.mark.parametrize(
    "bad_spec",
    [
        {"blocks": [{"type": "raw_html", "html": "<div>x</div>"}]},
        {"blocks": [{"type": "markdown", "content": "<script>alert(1)</script>"}]},
        {"blocks": [{"type": "action_bar", "actions": [{"label": "Bad", "method": "POST", "path": "https://evil.com/x"}]}]},
        {"blocks": [{"type": "action_bar", "actions": [{"label": "Bad", "method": "POST", "path": "/../secret"}]}]},
    ],
)
def test_validate_ui_spec_rejects_unsafe_specs(bad_spec):
    with pytest.raises(ValueError):
        validate_ui_spec(bad_spec)


def test_validate_manifest_v2_accepts_ui_and_settings():
    m = {
        "schema_version": 2,
        "slug": "demo_ui",
        "version": "1.0.0",
        "description": "demo",
        "entrypoint": "mod:DemoUiPlugin",
        "tier": "reference",
        "permissions": ["ui.panel", "routes.mount", "http.outbound"],
        "allowed_hosts": ["query1.finance.yahoo.com"],
        "settings_schema": {
            "days": {"type": "integer", "default": 30, "min": 1, "max": 90},
            "token": {"type": "string", "default": "", "secret": True},
        },
        "ui": {
            "label": "Demo UI",
            "icon": "calendar-days",
            "views": [{"id": "main", "title": "Main", "data_endpoint": "GET /items"}],
        },
    }
    assert validate_manifest(m) == m


def test_plugins_ui_nav_and_ui_endpoints(tmp_path: Path):
    pkg = tmp_path / "ui_demo"
    pkg.mkdir()
    (pkg / "plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "slug": "ui_demo",
                "version": "1.0.0",
                "description": "UI demo",
                "entrypoint": "mod:UiDemo",
                "tier": "reference",
                "permissions": ["ui.panel", "routes.mount"],
                "ui": {"label": "UI Demo", "icon": "puzzle", "views": [{"id": "home", "title": "Home"}]},
            }
        ),
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "mod.py").write_text(
        """
from fastapi import APIRouter
from app.ext.sdk import Plugin

class UiDemo(Plugin):
    slug = "ui_demo"
    version = "1.0.0"

    def routes(self, ctx):
        r = APIRouter()
        @r.get("/status")
        def status():
            return {"ok": True}
        return r

    def ui_spec(self, ctx):
        return {
            "title": "UI Demo",
            "views": [
                {
                    "id": "home",
                    "title": "Home",
                    "blocks": [{"type": "markdown", "content": "Hello plugin UI"}],
                }
            ],
        }
""",
        encoding="utf-8",
    )
    loader.load_all(tmp_path, lambda m: PluginContext(m["slug"], data_dir=tmp_path / "data"))

    app = FastAPI()
    app.include_router(plugins_router.router)
    client = TestClient(app)

    nav = client.get("/api/plugins/ui-nav")
    assert nav.status_code == 200
    assert any(p["slug"] == "ui_demo" for p in nav.json()["plugins"])

    ui = client.get("/api/plugins/ui_demo/ui")
    assert ui.status_code == 200
    assert ui.json()["spec"]["title"] == "UI Demo"

    rts = client.get("/api/plugins/ui_demo/routes")
    assert rts.status_code == 200
    assert rts.json()["routes"][0]["full_path"] == "/api/ext/ui_demo/status"

    assert loader.unload("ui_demo") is True
    assert client.get("/api/plugins/ui_demo/ui").status_code == 404
