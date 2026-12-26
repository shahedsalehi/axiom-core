"""Tests for PERMISSIONS v2, PluginHTTP allowed_hosts, command perms, and strategy/provider/job hooks."""

from __future__ import annotations

import json

import pytest

from app.core import permissions
from app.engine import strategies as strat_mod
from app.ext import loader
from app.ext.sdk import PluginContext, PluginHTTP


@pytest.fixture(autouse=True)
def _clean_state():
    loader.reset()
    permissions.revoke_all()
    yield
    loader.reset()
    permissions.revoke_all()


def test_permissions_v2_registry_complete():
    expected = {
        "events.subscribe",
        "events.publish",
        "market_data.read",
        "files.write",
        "backtest.run",
        "strategy.register",
        "data.provider",
        "agent.tools",
        "routes.mount",
        "ui.panel",
        "jobs.register",
        "http.outbound",
        "broker.paper",
        "broker.live",
    }
    assert expected <= set(permissions.PERMISSIONS.keys())
    assert "dormant" not in permissions.PERMISSIONS["agent.tools"].lower()


def test_plugin_http_enforces_permission_and_allowed_hosts():
    http = PluginHTTP("demo_http", allowed_hosts=("api.example.com",))
    with pytest.raises(permissions.PermissionDenied):
        http.get("https://api.example.com/data")

    permissions.set_grants("demo_http", ["http.outbound"])
    with pytest.raises(permissions.PermissionDenied) as err:
        http.get("https://evil.example.org/steal")
    assert "evil.example.org" in str(err.value)

    with pytest.raises(permissions.PermissionDenied):
        http.get("file:///etc/passwd")


def test_command_permission_no_longer_hardcodes_events_subscribe(tmp_path):
    pkg = tmp_path / "cmd_perm"
    pkg.mkdir()
    (pkg / "plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "slug": "cmd_perm",
                "version": "1.0.0",
                "description": "cmd perm test",
                "entrypoint": "mod:CmdPermPlugin",
                "permissions": [],
            }
        ),
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "mod.py").write_text(
        """
from app.ext.sdk import Plugin, command

class CmdPermPlugin(Plugin):
    slug = "cmd_perm"
    version = "1.0.0"

    @command("need_data", permission="market_data.read")
    def need_data(self, ctx, payload):
        return {"ok": True}

    @command("generic_cmd")
    def generic_cmd(self, ctx, payload):
        return {"ok": True}
""",
        encoding="utf-8",
    )
    loader.load_all(tmp_path, lambda m: PluginContext(m["slug"], data_dir=tmp_path / "data"))

    r1 = loader.invoke_command("need_data", {})
    assert r1["denied"] is True
    assert r1["permission"] == "market_data.read"

    r2 = loader.invoke_command("generic_cmd", {})
    assert r2["denied"] is True
    assert r2["permission"] == "permissions.none_granted"
    assert r2["permission"] != "events.subscribe"


def test_strategy_data_provider_job_register_and_unload(tmp_path):
    pkg = tmp_path / "unified_ext"
    pkg.mkdir()
    (pkg / "plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "slug": "unified_ext",
                "version": "1.0.0",
                "description": "unified decorators",
                "entrypoint": "mod:UnifiedPlugin",
                "permissions": ["strategy.register", "data.provider", "jobs.register"],
            }
        ),
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "mod.py").write_text(
        """
import pandas as pd
from app.engine.strategies import Strategy
from app.ext.sdk import Plugin, data_provider, job, strategy

@strategy(name="ext_test_flat", label="Ext Test Flat")
class ExtTestFlat(Strategy):
    def generate_signals(self, df):
        return pd.Series(0.0, index=df.index)

class UnifiedPlugin(Plugin):
    slug = "unified_ext"
    version = "1.0.0"

    @strategy(name="ext_test_long", label="Ext Test Long")
    def make_strategy(self):
        class _Long(Strategy):
            def generate_signals(self, df):
                return pd.Series(1.0, index=df.index)
        return _Long

    @data_provider("ext_test_events", kind="events")
    def fetch_events(self, symbol):
        return []

    @job("daily_scan", schedule="cron", expr="0 8 * * 1-5", trading_days_only=True)
    def scan(self, ctx):
        return {"scanned": True}
""",
        encoding="utf-8",
    )
    _, report = loader.load_all(tmp_path, lambda m: PluginContext(m["slug"], data_dir=tmp_path / "data"))
    assert report["ok"] == ["unified_ext"]
    assert "ext_test_long" in strat_mod.STRATEGIES
    assert "ext_test_events" in loader.get_data_providers()
    assert "unified_ext:daily_scan" in loader.get_plugin_jobs()
    assert loader.get_plugin_jobs()["unified_ext:daily_scan"]["enabled_by_default"] is False

    assert loader.unload("unified_ext") is True
    assert "ext_test_long" not in strat_mod.STRATEGIES
    assert "ext_test_events" not in loader.get_data_providers()
    assert "unified_ext:daily_scan" not in loader.get_plugin_jobs()
