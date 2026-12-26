"""Tests for dynamic plugin FastAPI router mounting via /api/ext/{slug}/*."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import permissions
from app.ext import loader, router_proxy
from app.ext.sdk import PluginContext

ROUTER_PLUGIN_PY = """
from fastapi import APIRouter, Request
from app.ext.sdk import Plugin

class DemoApiPlugin(Plugin):
    slug = "demo_api"
    version = "1.0.0"
    description = "Dynamic router test plugin"
    permissions = ["routes.mount"]

    def routes(self, ctx):
        r = APIRouter()

        @r.get("/ping")
        def ping():
            return {"ok": True, "slug": self.slug}

        @r.get("/items/{item_id}")
        def get_item(item_id: str):
            return {"item_id": item_id}

        @r.post("/echo")
        async def echo(request: Request):
            body = await request.json()
            return {"echo": body}

        @r.get("/boom")
        def boom():
            raise RuntimeError("kaboom")

        return r
"""


def _write_router_plugin(root: Path, slug: str = "demo_api", perms: list[str] | None = None) -> None:
    d = root / slug
    d.mkdir(parents=True)
    manifest = {
        "schema_version": 2,
        "slug": slug,
        "version": "1.0.0",
        "description": "router test",
        "entrypoint": "api_mod:DemoApiPlugin",
        "permissions": ["routes.mount"] if perms is None else perms,
    }
    (d / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (d / "__init__.py").write_text("", encoding="utf-8")
    (d / "api_mod.py").write_text(ROUTER_PLUGIN_PY, encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean_ext():
    loader.reset()
    permissions.revoke_all()
    yield
    loader.reset()
    permissions.revoke_all()


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(router_proxy.router)
    return TestClient(app)


def test_dynamic_mount_dispatch_and_live_unload(tmp_path):
    _write_router_plugin(tmp_path)
    client = _make_client()

    # Before load -> 404
    r0 = client.get("/api/ext/demo_api/ping")
    assert r0.status_code == 404

    _, report = loader.load_all(tmp_path, lambda m: PluginContext(m["slug"], data_dir=tmp_path / "data"))
    assert report["ok"] == ["demo_api"]

    # GET simple
    r1 = client.get("/api/ext/demo_api/ping")
    assert r1.status_code == 200
    assert r1.json() == {"ok": True, "slug": "demo_api"}

    # GET path parameter
    r2 = client.get("/api/ext/demo_api/items/SPY")
    assert r2.status_code == 200
    assert r2.json() == {"item_id": "SPY"}

    # POST JSON body
    r3 = client.post("/api/ext/demo_api/echo", json={"symbol": "AAPL"})
    assert r3.status_code == 200
    assert r3.json() == {"echo": {"symbol": "AAPL"}}

    # Method not allowed
    r4 = client.delete("/api/ext/demo_api/ping")
    assert r4.status_code == 405

    # Unhandled exception -> isolated 500 JSON
    r5 = client.get("/api/ext/demo_api/boom")
    assert r5.status_code == 500
    assert r5.json()["ok"] is False

    # Unload -> immediate 404 without restarting app
    assert loader.unload("demo_api") is True
    r6 = client.get("/api/ext/demo_api/ping")
    assert r6.status_code == 404


def test_routes_mount_permission_denied(tmp_path):
    _write_router_plugin(tmp_path, perms=[])
    _, report = loader.load_all(tmp_path, lambda m: PluginContext(m["slug"], data_dir=tmp_path / "data"))
    assert len(report["failed"]) == 1
    assert "routes.mount" in report["failed"][0]["error"]


def test_revoked_routes_mount_returns_403(tmp_path):
    _write_router_plugin(tmp_path)
    client = _make_client()
    loader.load_all(tmp_path, lambda m: PluginContext(m["slug"], data_dir=tmp_path / "data"))
    assert client.get("/api/ext/demo_api/ping").status_code == 200

    permissions.revoke("demo_api", "routes.mount")
    r = client.get("/api/ext/demo_api/ping")
    assert r.status_code == 403
    assert "routes.mount" in r.json()["error"]
