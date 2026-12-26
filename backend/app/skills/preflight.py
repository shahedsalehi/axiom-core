"""Preflight: can this skill actually run here?

A skill can declare what it needs. Checking *before* activation is the difference between
"the model tried a procedure and produced a confident paragraph about a tool that was
never reachable" and "this skill needs ``FINNHUB_API_KEY``; set it in Settings". Hermes
calls this preflight and blocks on it before any model spend; the same argument applies at
the smallest scale.

The checks are deliberately cheap and offline: an env var, an importable module, an
existing path. Nothing here calls a provider.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .schema import REQUIREMENT_KEYS, SkillFrontmatter

#: The repo root, so a ``paths:`` requirement is written repo-relative
#: (``data_cache/raw``) rather than as an absolute path that only works on one machine.
REPO_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class Preflight:
    """The verdict, with the missing pieces named individually."""

    ok: bool
    missing: dict[str, list[str]] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "missing": {k: list(v) for k, v in self.missing.items() if v},
        }

    def reason(self) -> str:
        """One sentence naming what is absent, or ``""`` when nothing is."""
        if self.ok:
            return ""
        parts = []
        for key in REQUIREMENT_KEYS:
            values = self.missing.get(key) or []
            if values:
                parts.append(f"{key}: {', '.join(values)}")
        return "missing requirements — " + "; ".join(parts)


def _python_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, AttributeError, ValueError):
        return False


def _env_available(name: str) -> bool:
    return bool((os.environ.get(name) or "").strip())


def _path_available(name: str) -> bool:
    path = Path(name)
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path.exists()


def check(front: SkillFrontmatter) -> Preflight:
    """Check every declared requirement. Unknown groups are ignored (the parser rejects them)."""
    missing: dict[str, list[str]] = {}
    for env_name in front.requires.get("env", ()):
        if not _env_available(env_name):
            missing.setdefault("env", []).append(env_name)
    for module in front.requires.get("python", ()):
        if not _python_available(module):
            missing.setdefault("python", []).append(module)
    for rel in front.requires.get("paths", ()):
        if not _path_available(rel):
            missing.setdefault("paths", []).append(rel)
    return Preflight(ok=not missing, missing=missing)


def diagnostics() -> dict:
    """A small environment report for the Skills page (which checks *can* pass here)."""
    return {
        "repo_root": str(REPO_ROOT),
        "python": shutil.which("python") or "",
        "env_keys_present": [
            name
            for name in (
                "FINNHUB_API_KEY",
                "ALPHAVANTAGE_API_KEY",
                "SERPER_API_KEY",
                "BRAVE_API_KEY",
                "MARKETAUX_API_KEY",
            )
            if _env_available(name)
        ],
    }


__all__ = ["Preflight", "REPO_ROOT", "check", "diagnostics"]
