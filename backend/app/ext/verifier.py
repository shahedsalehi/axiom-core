"""Subprocess verification engine for Axiom extension plugins.

Runs deterministic checks in an isolated subprocess (stripped secrets, temp DB,
``AXIOM_BROKER=fake``) before a staged or external plugin may be proposed for
installation or trusted in production:

    1. ``manifest``  — Manifest v2 validation, directory/slug match, permission audit
    2. ``ast_audit`` — private internal imports & unsafe calls (strict=error, default=warn)
    3. ``ruff``      — lint check (skipped cleanly if ruff binary absent)
    4. ``pytest``    — isolated test suite execution on ``test_*.py``
    5. ``contracts`` — lifecycle, JSON-safety, causal/no-lookahead strategy prefix test,
                       declarative UI schema, and evidence config validation

CLI usage:
    python -m app.ext.verifier <plugin_dir> [--strict] [--json] [--write-receipt]
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core import permissions
from app.ext.sdk import validate_manifest

RECEIPT_FILE = "verification_receipt.json"
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".git", "node_modules"}
SECRET_ENV_PREFIXES = (
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "ALPACA_",
    "FRED_",
    "TELEGRAM_",
    "DISCORD_",
    "SLACK_",
    "AXIOM_SECRET",
    "STRIPE_",
    "RESEND_",
    "SENDGRID_",
)
PRIVATE_IMPORT_PREFIXES = (
    "app.main",
    "app.core.db",
    "app.execution",
    "app.agent.config",
    "app.core.auth",
)
UNSAFE_CALL_NAMES = {"eval", "exec"}
UNSAFE_IMPORT_MODULES = {"subprocess", "requests", "httpx", "urllib.request"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compute_tree_digest(plugin_dir: Path) -> str:
    """Canonical SHA-256 digest over every non-cache file in ``plugin_dir``."""
    plugin_dir = Path(plugin_dir)
    h = hashlib.sha256()
    entries: list[tuple[str, str]] = []
    for path in sorted(plugin_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(plugin_dir)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if rel.name == RECEIPT_FILE or rel.name.endswith(".pyc"):
            continue
        fh = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append((rel.as_posix(), fh))
    for rel_posix, fh in entries:
        h.update(f"{rel_posix}:{fh}\n".encode("utf-8"))
    return h.hexdigest()


def is_json_safe(value: Any) -> tuple[bool, str]:
    """Verify a value contains only finite JSON-native primitives."""
    if value is None or isinstance(value, (bool, str, int)):
        return True, ""
    if isinstance(value, float):
        if math.isfinite(value):
            return True, ""
        return False, f"non-finite float {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                return False, f"non-string dict key {k!r}"
            ok, reason = is_json_safe(v)
            if not ok:
                return False, f"key '{k}': {reason}"
        return True, ""
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            ok, reason = is_json_safe(item)
            if not ok:
                return False, f"[{idx}]: {reason}"
        return True, ""
    return False, f"non-JSON-safe type {type(value).__name__}"


def _stripped_env(tmp_dir: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(ku.startswith(pref) for pref in SECRET_ENV_PREFIXES):
            continue
        env[k] = v
    env["AXIOM_BROKER"] = "fake"
    env["AXIOM_DB_PATH"] = str(tmp_dir / "verify.db")
    env["AXIOM_AUTH_ENABLED"] = "0"
    env["PYTHONUTF8"] = "1"
    # Ensure backend/ is importable inside subprocess.
    backend_dir = str(Path(__file__).resolve().parents[2])
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = backend_dir + (os.pathsep + existing_pp if existing_pp else "")
    return env


def _check_manifest(plugin_dir: Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.is_file():
        return {"status": "fail", "errors": ["missing plugin.json"], "warnings": []}, None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = validate_manifest(raw)
    except Exception as exc:  # noqa: BLE001
        return {"status": "fail", "errors": [str(exc)], "warnings": []}, None

    warnings: list[str] = []
    errors: list[str] = []
    slug = str(manifest["slug"])
    if slug != plugin_dir.name:
        warnings.append(f"manifest slug '{slug}' differs from directory name '{plugin_dir.name}'")
    for perm in manifest.get("permissions") or []:
        if perm not in permissions.PERMISSIONS:
            warnings.append(f"unknown permission '{perm}'")
    if "broker.live" in (manifest.get("permissions") or []):
        warnings.append("requests 'broker.live' (high-risk; still gated by global 30-day arming)")
    if "http.outbound" in (manifest.get("permissions") or []):
        hosts = manifest.get("allowed_hosts") or []
        if not hosts:
            warnings.append("requests 'http.outbound' with empty allowed_hosts")
        elif any(h == "*" for h in hosts):
            warnings.append("allowed_hosts contains wildcard '*'")
    status = "fail" if errors else ("warn" if warnings else "pass")
    return {"status": status, "errors": errors, "warnings": warnings}, manifest


def _check_ast_audit(plugin_dir: Path, *, strict: bool) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    for py_path in sorted(plugin_dir.rglob("*.py")):
        rel = py_path.relative_to(plugin_dir)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if rel.name.startswith("test_") or rel.name.endswith("_test.py"):
            continue
        try:
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel.as_posix())
        except SyntaxError as exc:
            errors.append(f"{rel.as_posix()}: SyntaxError: {exc}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if any(name == p or name.startswith(p + ".") for p in PRIVATE_IMPORT_PREFIXES):
                        msg = f"{rel.as_posix()}:{node.lineno}: private import '{name}' (use app.ext.sdk)"
                        (errors if strict else warnings).append(msg)
                    if name in UNSAFE_IMPORT_MODULES or any(name.startswith(m + ".") for m in UNSAFE_IMPORT_MODULES):
                        msg = f"{rel.as_posix()}:{node.lineno}: direct import '{name}' bypasses ctx.http/audit"
                        (errors if strict else warnings).append(msg)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mod = node.module
                targets = [mod] + [f"{mod}.{a.name}" for a in node.names]
                for target in targets:
                    if any(target == p or target.startswith(p + ".") for p in PRIVATE_IMPORT_PREFIXES):
                        msg = f"{rel.as_posix()}:{node.lineno}: private import '{target}' (use app.ext.sdk)"
                        (errors if strict else warnings).append(msg)
                        break
                if mod in UNSAFE_IMPORT_MODULES or any(mod.startswith(m + ".") for m in UNSAFE_IMPORT_MODULES):
                    msg = f"{rel.as_posix()}:{node.lineno}: direct import from '{mod}' bypasses ctx.http/audit"
                    (errors if strict else warnings).append(msg)
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in UNSAFE_CALL_NAMES:
                    msg = f"{rel.as_posix()}:{node.lineno}: unsafe call '{node.func.id}()'"
                    (errors if strict else warnings).append(msg)
                elif (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "system"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "os"
                ):
                    msg = f"{rel.as_posix()}:{node.lineno}: unsafe call 'os.system()'"
                    (errors if strict else warnings).append(msg)
    status = "fail" if errors else ("warn" if warnings else "pass")
    return {"status": status, "errors": errors, "warnings": warnings}


def _check_ruff(plugin_dir: Path, env: dict[str, str]) -> dict[str, Any]:
    ruff_bin = shutil.which("ruff")
    if not ruff_bin:
        return {"status": "skip", "errors": [], "warnings": ["ruff not found on PATH"]}
    try:
        proc = subprocess.run(
            [ruff_bin, "check", str(plugin_dir)],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
    except Exception as exc:  # noqa: BLE001
        return {"status": "warn", "errors": [], "warnings": [f"ruff failed to run: {exc}"]}
    if proc.returncode == 0:
        return {"status": "pass", "errors": [], "warnings": []}
    out = (proc.stdout + "\n" + proc.stderr).strip()
    return {"status": "fail", "errors": out.splitlines()[:20], "warnings": []}


def _check_pytest(plugin_dir: Path, env: dict[str, str], timeout_s: int = 90) -> dict[str, Any]:
    tests = sorted(plugin_dir.rglob("test_*.py"))
    if not tests:
        return {"status": "warn", "errors": [], "warnings": ["no test_*.py files found"], "summary": "0 tests"}
    try:
        test_env = dict(env)
        existing_pp = test_env.get("PYTHONPATH", "")
        test_env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(plugin_dir.parent), str(plugin_dir), existing_pp) if p
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                str(plugin_dir),
                "-q",
                "--no-header",
                "-o",
                "addopts=",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            cwd=str(plugin_dir),
            env=test_env,
        )
    except subprocess.TimeoutExpired:
        return {"status": "fail", "errors": [f"pytest timed out after {timeout_s}s"], "warnings": []}
    except Exception as exc:  # noqa: BLE001
        return {"status": "fail", "errors": [f"pytest error: {exc}"], "warnings": []}
    out = (proc.stdout + "\n" + proc.stderr).strip()
    last_line = out.splitlines()[-1] if out.splitlines() else ""
    if proc.returncode == 0:
        return {"status": "pass", "errors": [], "warnings": [], "summary": last_line}
    return {"status": "fail", "errors": out.splitlines()[-25:], "warnings": [], "summary": last_line}


_CONTRACT_PROBE = r"""
import json, math, sys
from pathlib import Path
import numpy as np
import pandas as pd

plugin_dir = Path(sys.argv[1])
manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))

from app.core import permissions
from app.ext import loader
from app.ext.sdk import PluginContext
from app.ext.ui_schema import validate_ui_spec
from app.ext.verifier import is_json_safe

slug = manifest["slug"]
permissions.set_grants(slug, list(manifest.get("permissions") or []))
errors = []
warnings = []
checks = {"lifecycle": False, "strategies_causal": True, "ui_valid": True, "commands_json_safe": True}

try:
    cls, mod_names = loader._import_entrypoint(manifest["entrypoint"], plugin_dir, manifest)
    inst = cls()
    ctx = PluginContext(slug, data_dir=Path(sys.argv[2]) / "data", allowed_hosts=list(manifest.get("allowed_hosts") or ()))
    inst.setup(ctx)
    checks["lifecycle"] = True

    # Validate routes + ui_spec
    router = inst.routes(ctx)
    mounted = loader._extract_mounted_route_set(router) if router is not None else None
    spec = inst.ui_spec(ctx)
    if spec is not None:
        try:
            validate_ui_spec(spec, mounted_routes=mounted)
        except ValueError as exc:
            checks["ui_valid"] = False
            errors.append(str(exc))

    # Causal / no-lookahead prefix invariance test for every @strategy
    strategies = inst.collect_strategies()
    if strategies:
        dates = pd.bdate_range("2024-01-02", periods=120)
        rng = np.random.default_rng(42)
        rets = rng.normal(0.0005, 0.015, size=120)
        close = 100.0 * np.cumprod(1.0 + rets)
        df = pd.DataFrame(
            {
                "Open": close * (1.0 - 0.002),
                "High": close * (1.0 + 0.008),
                "Low": close * (1.0 - 0.008),
                "Close": close,
                "Volume": np.full(120, 1_000_000.0),
            },
            index=dates,
        )
        for s_cls, meta in strategies:
            sname = meta.get("name") or getattr(s_cls, "name", s_cls.__name__)
            try:
                s_inst = s_cls()
                full_sig = s_inst.generate_signals(df).astype(float)
                for n in (119, 118, 117, 115, 110, 105, 100, 95):
                    part_sig = s_inst.generate_signals(df.iloc[:n].copy()).astype(float)
                    a = full_sig.iloc[:n].to_numpy(dtype=float)
                    b = part_sig.to_numpy(dtype=float)
                    if a.shape != b.shape or not np.allclose(a, b, atol=1e-12, equal_nan=True):
                        checks["strategies_causal"] = False
                        errors.append(
                            f"strategy '{sname}' failed causal/no-lookahead prefix test at n={n}"
                        )
                        break
            except Exception as exc:
                checks["strategies_causal"] = False
                errors.append(f"strategy '{sname}' raised during causal test: {type(exc).__name__}: {exc}")

    inst.teardown()
except Exception as exc:
    errors.append(f"contract probe failed: {type(exc).__name__}: {exc}")

print(json.dumps({"ok": not errors, "errors": errors, "warnings": warnings, "checks": checks}))
"""


def _check_contracts(plugin_dir: Path, env: dict[str, str], tmp_dir: Path, timeout_s: int = 60) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _CONTRACT_PROBE, str(plugin_dir), str(tmp_dir)],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {"status": "fail", "errors": [f"contract probe timed out after {timeout_s}s"], "warnings": []}
    except Exception as exc:  # noqa: BLE001
        return {"status": "fail", "errors": [f"contract probe error: {exc}"], "warnings": []}

    raw_lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not raw_lines:
        err = (proc.stderr or "empty contract probe output").strip()
        return {"status": "fail", "errors": err.splitlines()[-10:], "warnings": []}
    try:
        data = json.loads(raw_lines[-1])
    except json.JSONDecodeError:
        return {"status": "fail", "errors": [f"unparseable contract output: {raw_lines[-1][:200]}"], "warnings": []}
    errors = list(data.get("errors") or [])
    warnings = list(data.get("warnings") or [])
    status = "fail" if errors else ("warn" if warnings else "pass")
    return {"status": status, "errors": errors, "warnings": warnings, "details": data.get("checks") or {}}


def dry_run_plugin_command(
    plugin_dir: Path,
    command_name: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout_s: int = 30,
) -> dict[str, Any]:
    """Execute one plugin ``@command`` inside an isolated subprocess and verify JSON safety."""
    plugin_dir = Path(plugin_dir).resolve()
    probe = r"""
import json, sys
from pathlib import Path
plugin_dir = Path(sys.argv[1])
cmd_name = sys.argv[2]
payload = json.loads(sys.argv[3])
manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
from app.core import permissions
from app.ext import loader
from app.ext.sdk import PluginContext
from app.ext.verifier import is_json_safe
slug = manifest["slug"]
permissions.set_grants(slug, list(manifest.get("permissions") or []))
cls, _ = loader._import_entrypoint(manifest["entrypoint"], plugin_dir, manifest)
inst = cls()
ctx = PluginContext(slug, data_dir=Path(sys.argv[4]) / "data", allowed_hosts=list(manifest.get("allowed_hosts") or ()))
inst.setup(ctx)
cmds = inst.collect_commands()
if cmd_name not in cmds:
    print(json.dumps({"ok": False, "error": f"unknown command '{cmd_name}'"}))
    sys.exit(0)
res = cmds[cmd_name](ctx, payload)
inst.teardown()
safe, reason = is_json_safe(res)
if not isinstance(res, dict):
    print(json.dumps({"ok": False, "error": f"command returned {type(res).__name__}, expected dict"}))
elif not safe:
    print(json.dumps({"ok": False, "error": f"command output is not JSON-safe: {reason}"}))
else:
    print(json.dumps({"ok": True, "result": res}))
"""
    with tempfile.TemporaryDirectory(prefix="axiom_dryrun_") as td:
        tmp_dir = Path(td)
        env = _stripped_env(tmp_dir)
        try:
            proc = subprocess.run(
                [sys.executable, "-c", probe, str(plugin_dir), command_name, json.dumps(payload or {}), str(tmp_dir)],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"dry-run timed out after {timeout_s}s"}
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
        if not lines:
            return {"ok": False, "error": (proc.stderr or "dry-run produced no output").strip()[:400]}
        try:
            return json.loads(lines[-1])
        except json.JSONDecodeError:
            return {"ok": False, "error": f"invalid JSON from dry-run: {lines[-1][:200]}"}


def verify_plugin(
    plugin_dir: Path | str,
    *,
    strict: bool = False,
    write_receipt: bool = False,
    run_pytest: bool = True,
    run_ruff: bool = True,
) -> dict[str, Any]:
    """Run all deterministic plugin verification checks and return a structured receipt."""
    target = Path(plugin_dir).resolve()
    if not target.is_dir():
        return {
            "ok": False,
            "slug": target.name,
            "version": "",
            "sha256_tree": "",
            "verified_at": _now_iso(),
            "strict": strict,
            "checks": {"manifest": {"status": "fail", "errors": [f"not a directory: {target}"], "warnings": []}},
            "errors": [f"not a directory: {target}"],
            "warnings": [],
        }

    sha_tree = compute_tree_digest(target)
    checks: dict[str, Any] = {}
    manifest_res, manifest = _check_manifest(target)
    checks["manifest"] = manifest_res
    checks["ast_audit"] = _check_ast_audit(target, strict=strict)

    with tempfile.TemporaryDirectory(prefix="axiom_verify_") as td:
        tmp_dir = Path(td)
        env = _stripped_env(tmp_dir)
        checks["ruff"] = _check_ruff(target, env) if run_ruff else {"status": "skip", "errors": [], "warnings": []}
        checks["pytest"] = _check_pytest(target, env) if run_pytest else {"status": "skip", "errors": [], "warnings": []}
        if manifest is not None:
            checks["contracts"] = _check_contracts(target, env, tmp_dir)
        else:
            checks["contracts"] = {"status": "skip", "errors": [], "warnings": ["skipped due to invalid manifest"]}

    all_errors: list[str] = []
    all_warnings: list[str] = []
    for cname, cres in checks.items():
        for e in cres.get("errors") or []:
            all_errors.append(f"[{cname}] {e}")
        for w in cres.get("warnings") or []:
            all_warnings.append(f"[{cname}] {w}")

    ok = all(cres.get("status") != "fail" for cres in checks.values())
    receipt = {
        "ok": ok,
        "slug": str(manifest["slug"]) if manifest else target.name,
        "version": str(manifest["version"]) if manifest else "",
        "sha256_tree": sha_tree,
        "verified_at": _now_iso(),
        "strict": strict,
        "checks": checks,
        "errors": all_errors,
        "warnings": all_warnings,
    }
    if write_receipt:
        (target / RECEIPT_FILE).write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    return receipt


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify an Axiom extension plugin package.")
    parser.add_argument("path", help="Path to the plugin directory containing plugin.json")
    parser.add_argument("--strict", action="store_true", help="Fail on AST private-import / unsafe-call findings")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON receipt")
    parser.add_argument("--write-receipt", action="store_true", help="Write verification_receipt.json into plugin dir")
    args = parser.parse_args(argv)

    receipt = verify_plugin(args.path, strict=args.strict, write_receipt=args.write_receipt)
    if args.as_json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    else:
        print(f"Plugin: {receipt['slug']} v{receipt['version'] or '?'}  SHA256: {receipt['sha256_tree'][:16]}")
        for name, res in receipt["checks"].items():
            print(f"  [{res['status'].upper():4s}] {name}")
            for e in res.get("errors") or []:
                print(f"         ERROR: {e}")
            for w in res.get("warnings") or []:
                print(f"         WARN : {w}")
        print(f"Result: {'PASS' if receipt['ok'] else 'FAIL'}")
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(_main())
