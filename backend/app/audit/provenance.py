"""Provenance for the audit ledger: which build, which commit, which prompts.

A published research result has to answer "what produced this?" — not just which
model and which prompt, but which *build* of Axiom and which commit of the code
that ran the tool calls. These helpers collect those facts.

Everything here is best-effort and cached: collecting provenance must never raise
(an artifact that fails to record its version is worse than one that records a
blank), and it sits on a hot path at session creation, so the git probe is done
once per process rather than per call.
"""

from __future__ import annotations

import logging
import subprocess
import threading
from pathlib import Path

log = logging.getLogger("axiom.audit.provenance")

#: The shipped application version. Kept here rather than in ``app.main`` because
#: the audit layer must be importable without booting FastAPI (a CLI export, a
#: test, the scheduler). ``app.main.APP_VERSION`` mirrors this value.
APP_VERSION = "1.1.0"

#: Repo root: this file is <root>/backend/app/audit/provenance.py.
REPO_ROOT = Path(__file__).resolve().parents[3]

_cache_lock = threading.Lock()
_git_sha: str | None = None


def app_version() -> str:
    """The application version string (never empty)."""
    return APP_VERSION


def git_sha(short: bool = True) -> str:
    """The current commit id, or ``""`` when it cannot be determined.

    Cached for the process: the commit cannot change under a running server, and
    this is called once per session/plan creation. Runs with a short timeout so a
    slow or missing ``git`` can never stall a research run.
    """
    global _git_sha
    if _git_sha is not None:
        return _git_sha
    value = ""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short" if short else "HEAD", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if result.returncode == 0:
            value = (result.stdout or "").strip()
    except (OSError, subprocess.SubprocessError) as exc:  # git missing / timed out
        log.debug("git sha unavailable: %s", exc)
        value = ""
    with _cache_lock:
        _git_sha = value
    return value


def reset_cache() -> None:
    """Forget the cached commit (tests, and a long-lived process after a pull)."""
    global _git_sha
    with _cache_lock:
        _git_sha = None


def build_stamp() -> dict[str, str]:
    """``{app_version, git_sha}`` — the two facts stamped on sessions and plans."""
    return {"app_version": app_version(), "git_sha": git_sha()}
