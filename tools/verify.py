"""Verify gate (feature #49): run the project's checks before committing.

Run from the repo root:

    python tools/verify.py            # pytest + ruff + svelte-check + web build
    python tools/verify.py --quick    # pytest only
    python tools/verify.py --pytest   # backend tests only
    python tools/verify.py --build    # svelte-check + web build only

CI runs pytest, `ruff check backend/`, `svelte-check` and the build. This gate used to run
only two of those, so a lint or type error could pass locally and fail in CI. Exits non-zero
if anything fails.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Preferred node install. This box has node/npm on PATH in the same place, so
# pinning it is belt-and-braces; _resolve_npm() falls back to PATH when the
# directory is absent (e.g. after a node reinstall). The previous value pointed
# at a path inside a user profile that no longer exists.
NODE_DIR = Path(r"C:\Program Files\nodejs")


def _npm_env() -> dict:
    """Environment for npm, with a repo-local temp dir.

    esbuild can fail on a Windows profile temp path with spaces/permissions; keeping TMP
    under the repo also makes a failed build easy to inspect. An explicit TMP in the
    caller's environment wins.
    """
    env = dict(os.environ)
    # Always use a repo-local temp dir for npm/esbuild. A machine-wide TMP that contains
    # spaces or is on a virtualised drive made `vite build` die with an esbuild pipe error
    # while the same command passed when TMP/TEMP were set explicitly.
    tmp = Path(env.get("AXIOM_NPM_TMP") or (ROOT / ".pytmp" / "estmp"))
    tmp.mkdir(parents=True, exist_ok=True)
    env["TMP"] = str(tmp)
    env["TEMP"] = str(tmp)
    return env


def _resolve_npm() -> tuple[str, dict]:
    """Resolve the npm binary + env patch (pinned dir first, then PATH)."""
    import shutil

    env = _npm_env()
    if (NODE_DIR / "npm.cmd").exists():
        env["Path"] = str(NODE_DIR) + ";" + env.get("Path", "")
        return str(NODE_DIR / "npm.cmd"), env
    found = shutil.which("npm")
    return (found or "npm"), env


def _run(cmd: list[str], cwd: Path, label: str, timeout: int = 600) -> bool:
    print(f"\n=== {label} ===")
    try:
        res = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"[{label}] TIMED OUT")
        return False
    tail = "\n".join(res.stdout.splitlines()[-8:])
    if res.returncode != 0:
        print(f"[{label}] FAILED (exit {res.returncode})\n{tail}")
        print("\n".join(res.stderr.splitlines()[-8:]))
        return False
    print(f"[{label}] OK")
    return True


def _npm(label: str, script: str, timeout: int = 900) -> bool:
    npm_bin, env = _resolve_npm()
    print(f"\n=== {label} ===")
    res = subprocess.run(
        [npm_bin, "run", script],
        cwd=str(ROOT / "web"),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    tail = "\n".join(res.stdout.splitlines()[-10:])
    if res.returncode != 0:
        print(f"[{label}] FAILED (exit {res.returncode})\n{tail}")
        print("\n".join(res.stderr.splitlines()[-8:]))
        return False
    print(f"[{label}] OK")
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pytest", action="store_true", help="run backend pytest only")
    ap.add_argument("--lint", action="store_true", help="run ruff only")
    ap.add_argument("--build", action="store_true", help="svelte-check + web build only")
    ap.add_argument("--quick", action="store_true", help="pytest only (no lint/build)")
    args = ap.parse_args()

    if args.quick:
        args.pytest = True
    elif not args.pytest and not args.lint and not args.build:
        args.pytest = True
        args.lint = True
        args.build = True

    ok = True
    if args.pytest:
        ok &= _run([sys.executable, "-B", "-m", "pytest", "-q"], ROOT, "backend pytest", timeout=1800)
    if args.lint:
        ok &= _run([sys.executable, "-m", "ruff", "check", "backend/"], ROOT, "ruff")
    if args.build:
        ok &= _npm("svelte-check", "check")
        ok &= _npm("web build", "build")

    print("\n" + ("ALL CHECKS PASSED" if ok else "CHECKS FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
