"""Axiom's importable package.

`.env` LOADING. `.env.example` documents environment variables, but nothing read a
`.env` file: copying the example had no effect, and the README's advice was inert. This
loads `<repo>/.env` (or `<backend>/.env`) once, before any module reads `os.environ`.
Existing environment variables win, so a shell/Compose/Docker setting is never
overridden. Set ``AXIOM_NO_DOTENV=1`` to disable it (the test suite does).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _truthy(value: object) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _load_dotenv() -> None:
    if _truthy(os.environ.get("AXIOM_NO_DOTENV")):
        return
    # A test run must not inherit a developer's provider keys or database path from `.env`.
    if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    here = Path(__file__).resolve()
    for root in (here.parents[2], here.parents[1]):  # repo root, then backend/
        path = root / ".env"
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, sep, value = line.partition("=")
            key = key.strip()
            if not sep or not key or not key.replace("_", "").isalnum():
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            # Never override an explicit process/Compose setting.
            os.environ.setdefault(key, value)
        return


_load_dotenv()
