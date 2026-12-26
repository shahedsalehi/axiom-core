"""Tests for Schema v54 extension plugin persistence, KV, and secret masking."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.core import db
from app.ext import store


def _fresh_target(tmp_path: Path) -> db.DatabaseTarget:
    path = tmp_path / "ext_v54.db"
    db.init_db(path)
    return db.database_target(path)


def test_v54_tables_exist_on_fresh_db(tmp_path):
    target = _fresh_target(tmp_path)
    with db.connect(target) as conn:
        assert db.get_schema_version(conn) == 54
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    assert {
        "ext_plugins",
        "ext_plugin_settings",
        "ext_plugin_kv",
        "ext_evidence_packets",
    } <= tables


def test_v53_upgrades_cleanly_to_v54(tmp_path):
    path = tmp_path / "legacy_v53.db"
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL) STRICT"
        )
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (53, '2026-12-01T00:00:00Z')")
        conn.commit()
    target = db.database_target(path)
    with db.connect(target) as conn:
        ver = db.migrate(conn)
        assert ver == 54
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    assert "ext_plugins" in tables
    assert "ext_evidence_packets" in tables


def test_ext_plugins_upsert_and_toggle(tmp_path):
    target = _fresh_target(tmp_path)
    store.upsert_plugin(
        "demo_plug",
        version="1.0.0",
        tier="reference",
        enabled=False,
        install_path="/tmp/demo_plug",
        db_target=target,
    )
    row = store.get_plugin_row("demo_plug", db_target=target)
    assert row is not None
    assert row["enabled"] is False
    assert row["tier"] == "reference"

    store.set_enabled("demo_plug", True, db_target=target)
    store.set_verify_status("demo_plug", "pass", sha256_tree="abc123", db_target=target)
    row2 = store.get_plugin_row("demo_plug", db_target=target)
    assert row2["enabled"] is True
    assert row2["verify_status"] == "pass"
    assert row2["sha256_tree"] == "abc123"


def test_settings_secret_masking_and_echo_preserve(tmp_path):
    target = _fresh_target(tmp_path)
    schema = {
        "window_days": {"type": "integer", "default": 14, "min": 1, "max": 180},
        "api_key": {"type": "string", "default": "", "secret": True},
    }
    redacted = store.save_settings(
        "earnings_cal",
        schema,
        {"window_days": 30, "api_key": "super-secret-9876"},
        updated_by="admin",
        db_target=target,
    )
    assert redacted["window_days"] == 30
    assert "super-secret" not in json.dumps(redacted)
    assert redacted["api_key"].endswith("9876")

    masked = store.load_settings("earnings_cal", schema, mask_secrets=True, db_target=target)
    assert masked["window_days"] == 30
    assert masked["api_key"]["configured"] is True
    assert masked["api_key"]["masked"] == "••••9876"

    # Re-saving with the masked echo must keep the original secret intact.
    store.save_settings(
        "earnings_cal",
        schema,
        {"window_days": 45, "api_key": masked["api_key"]},
        db_target=target,
    )
    plain = store.load_settings("earnings_cal", schema, mask_secrets=False, db_target=target)
    assert plain["window_days"] == 45
    assert plain["api_key"] == "super-secret-9876"


def test_plugin_kv_isolation_and_nan_rejection(tmp_path):
    target = _fresh_target(tmp_path)
    store.kv_set("alpha", "items", ["AAPL", "MSFT"], db_target=target)
    store.kv_set("beta", "items", ["SPY"], db_target=target)

    assert store.kv_get("alpha", "items", db_target=target) == ["AAPL", "MSFT"]
    assert store.kv_get("beta", "items", db_target=target) == ["SPY"]
    assert store.kv_list_keys("alpha", db_target=target) == ["items"]
    assert store.kv_delete("alpha", "items", db_target=target) is True
    assert store.kv_get("alpha", "items", default=[], db_target=target) == []

    with pytest.raises(ValueError):
        store.kv_set("alpha", "bad", float("nan"), db_target=target)
