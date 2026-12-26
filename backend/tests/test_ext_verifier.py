"""Tests for the subprocess plugin verifier and staging authoring harness."""

from __future__ import annotations

import json
from pathlib import Path

from app.agent.tools import plugins as plugin_tools
from app.ext import verifier


def test_is_json_safe():
    assert verifier.is_json_safe({"a": 1, "b": [True, None, "ok", 2.5]})[0] is True
    assert verifier.is_json_safe({"bad": float("nan")})[0] is False
    assert verifier.is_json_safe({"bad": float("inf")})[0] is False


def test_verifier_passes_causal_strategy_and_catches_lookahead(tmp_path: Path):
    # 1. Causal strategy passes
    causal_dir = tmp_path / "causal_strat"
    causal_dir.mkdir()
    (causal_dir / "plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "slug": "causal_strat",
                "version": "1.0.0",
                "description": "causal test",
                "entrypoint": "mod:CausalPlugin",
                "permissions": ["strategy.register"],
            }
        ),
        encoding="utf-8",
    )
    (causal_dir / "__init__.py").write_text("", encoding="utf-8")
    (causal_dir / "mod.py").write_text(
        """
from app.engine.strategies import Strategy
from app.ext.sdk import Plugin, strategy

class CausalPlugin(Plugin):
    slug = "causal_strat"
    version = "1.0.0"

    @strategy(name="causal_sma", label="Causal SMA")
    def make(self):
        class _S(Strategy):
            name = "causal_sma"
            label = "Causal SMA"
            def generate_signals(self, df):
                ma = df["Close"].rolling(10).mean()
                return (df["Close"] > ma).astype(float).where(ma.notna(), 0.0)
        return _S
""",
        encoding="utf-8",
    )
    (causal_dir / "test_mod.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")

    r_ok = verifier.verify_plugin(causal_dir, strict=True, write_receipt=True)
    assert r_ok["ok"] is True, r_ok["errors"]
    assert (causal_dir / verifier.RECEIPT_FILE).is_file()

    # 2. Lookahead strategy MUST FAIL verification
    bad_dir = tmp_path / "lookahead_strat"
    bad_dir.mkdir()
    (bad_dir / "plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "slug": "lookahead_strat",
                "version": "1.0.0",
                "description": "lookahead test",
                "entrypoint": "mod:BadPlugin",
                "permissions": ["strategy.register"],
            }
        ),
        encoding="utf-8",
    )
    (bad_dir / "__init__.py").write_text("", encoding="utf-8")
    (bad_dir / "mod.py").write_text(
        """
import pandas as pd
from app.engine.strategies import Strategy
from app.ext.sdk import Plugin, strategy

class BadPlugin(Plugin):
    slug = "lookahead_strat"
    version = "1.0.0"

    @strategy(name="leaky_sig", label="Leaky")
    def make(self):
        class _S(Strategy):
            name = "leaky_sig"
            label = "Leaky"
            def generate_signals(self, df):
                future_close = df["Close"].shift(-1)
                return (future_close > df["Close"]).astype(float).fillna(0.0)
        return _S
""",
        encoding="utf-8",
    )
    r_bad = verifier.verify_plugin(bad_dir, strict=False, run_ruff=False, run_pytest=False)
    assert r_bad["ok"] is False
    assert r_bad["checks"]["contracts"]["status"] == "fail"
    assert any("lookahead" in e.lower() for e in r_bad["errors"])


def test_ast_audit_flags_private_imports_in_strict_mode(tmp_path: Path):
    pkg = tmp_path / "private_imp"
    pkg.mkdir()
    (pkg / "plugin.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "slug": "private_imp",
                "version": "1.0.0",
                "description": "private import test",
                "entrypoint": "mod:P",
                "permissions": [],
            }
        ),
        encoding="utf-8",
    )
    (pkg / "mod.py").write_text(
        "from app.core import db\nfrom app.ext.sdk import Plugin\nclass P(Plugin):\n    pass\n",
        encoding="utf-8",
    )
    r_strict = verifier.verify_plugin(pkg, strict=True, run_ruff=False, run_pytest=False)
    assert r_strict["checks"]["ast_audit"]["status"] == "fail"


def test_staging_harness_receipt_gate_and_install_disabled(tmp_path: Path, monkeypatch):
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    staging_parent = tmp_path / "data_cache" / "ext_staging"
    staging_parent.mkdir(parents=True)

    monkeypatch.setattr(plugin_tools, "_plugin_roots", lambda: plugins_dir)
    monkeypatch.setattr(plugin_tools, "_require_code_level", lambda: None)

    init_res = plugin_tools.t_plugin_draft_init(
        {"slug": "demo_harness", "description": "harness test", "template": "tool"}
    )
    assert init_res["ok"] is True

    # Cannot propose before running plugin_verify
    blocked = plugin_tools.t_plugin_propose_install({"slug": "demo_harness"})
    assert blocked["ok"] is False
    assert "verification_receipt" in blocked["error"]

    # Verify passes and writes receipt
    ver = plugin_tools.t_plugin_verify({"slug": "demo_harness", "strict": True})
    assert ver["ok"] is True, ver["errors"]

    # Dry-run executes command safely in subprocess
    dry = plugin_tools.t_plugin_dry_run({"slug": "demo_harness", "command": "run", "payload": {"k": 7}})
    assert dry["ok"] is True
    assert dry["result"]["echo"] == {"k": 7}

    # Modifying a file invalidates receipt -> propose refused again
    plugin_tools.t_plugin_draft_write({"slug": "demo_harness", "path": "README.md", "content": "# edited\n"})
    stale = plugin_tools.t_plugin_propose_install({"slug": "demo_harness"})
    assert stale["ok"] is False

    # Re-verify -> install applier lands plugin disabled
    ver2 = plugin_tools.t_plugin_verify({"slug": "demo_harness", "strict": True})
    assert ver2["ok"] is True
    applied = plugin_tools._apply_staged_install(
        {"slug": "demo_harness", "sha256_tree": ver2["sha256_tree"]}
    )
    assert applied["enabled"] is False
    assert (plugins_dir / "demo_harness" / "plugin.json").is_file()
    disabled_txt = (plugins_dir / ".disabled.txt").read_text(encoding="utf-8")
    assert "demo_harness" in disabled_txt
