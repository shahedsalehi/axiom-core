"""A clean `pip install .` must be able to *boot* the app, not merely import it.

Found by building the Docker image: `POST /api/backup/restore` declares
``file: UploadFile = File(...)``, and FastAPI raises at route registration when
``python-multipart`` is absent. The package was present on the dev box transitively, so the
whole suite passed while a fresh install produced an app that could not start.

Two dependencies are invisible to the test suite in that way — FastAPI's optional multipart
parser, and the cron parser (which degrades rather than failing, so nothing breaks until a
user saves a cron expression). Both are pinned here against the manifest.
"""

from __future__ import annotations

import pathlib
import tomllib

ROOT = pathlib.Path(__file__).resolve().parents[2]
PYPROJECT = ROOT / "pyproject.toml"
APP = ROOT / "backend" / "app"


def _declared() -> list[str]:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    return list(data["project"]["dependencies"])


def _has(declared: list[str], name: str) -> bool:
    wanted = name.lower()
    return any(
        dep.split("=")[0].split(">")[0].split("<")[0].strip().lower() == wanted
        for dep in declared
    )


def test_multipart_is_declared_whenever_a_route_uploads_a_file():
    uses_upload = any(
        "UploadFile" in path.read_text(encoding="utf-8") or "File(" in path.read_text(encoding="utf-8")
        for path in APP.rglob("*.py")
    )
    if not uses_upload:
        return
    assert _has(_declared(), "python-multipart"), (
        "a route declares File()/UploadFile, but python-multipart is not a declared "
        "dependency; FastAPI will refuse to start on a clean install"
    )


def test_the_cron_parser_is_declared():
    declared = _declared()
    assert _has(declared, "croniter"), (
        "app/jobs/cron.py imports croniter; without it every cron schedule is refused at "
        "runtime while the interval path still works — a silent partial feature"
    )


def test_the_manifest_declares_the_packages_the_app_imports_directly():
    """A small, explicit allowlist of the optional imports that only fail at call time.

    Deliberately not a general import audit: that maps import names to distributions and
    produces false positives for optional extras (the RAG embedding backend, for one). These
    are the ones whose absence produces a *plausible* failure rather than an error at boot.
    """
    declared = _declared()
    for name in ("pyarrow", "duckdb", "yfinance", "requests", "trafilatura", "vaderSentiment"):
        assert _has(declared, name), f"{name} is imported by the app but not declared"
