"""Registry-source layer for the marketplace (task W3-G).

Bridges the ``app.ext`` loader (W2-F) and a remote plugin registry:

    - :func:`resolve_source` reads ``AXIOM_PLUGIN_REGISTRY_URL`` (None when
      unset/empty → "not-configured").
    - :func:`sync_plugins` pulls a JSON index
      ``{"plugins": [{"slug", "version", "url"}]}`` where each ``url`` is a
      downloadable ``.zip`` of one plugin package (layout: ``<slug>/`` +
      ``plugin.json`` + code) and extracts it under ``plugins/<slug>/``.
      Same-version plugins are skipped unless ``force=True``, and a disabled
      plugin is never overwritten without force. Every network op is wrapped:
      failures land in the report, this function never raises.
    - :func:`list_local_plugins` inventories installed packages into the same
      dict shape the ``GET /api/plugins`` contract serves.

Only stdlib is used here (urllib + zipfile + json). A successfully pulled
package gets a ``.registry`` marker file so it can be reported with
``source == "registry"`` vs locally authored ``"local"``.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.request import Request, urlopen

from app.core.io_utils import atomic_write_json, atomic_write_text

log = logging.getLogger("axiom.core.plugin_registry")

REGISTRY_ENV_VAR = "AXIOM_PLUGIN_REGISTRY_URL"
DISABLED_FILE = ".disabled.txt"
REGISTRY_MARKER = ".registry"
DEFAULT_TIMEOUT = 60
HEAD_PROBE_TIMEOUT = 5

# Repo layout: backend/app/core/plugin_registry.py -> repo root is parents[3].
ROOT = Path(__file__).resolve().parents[3]
DEFAULT_PLUGINS_DIR = ROOT / "plugins"

_sync_lock = threading.Lock()
_last_sync_status: str | None = None  # None | "ok" | "unavailable"


def plugins_root() -> Path:
    """Default install destination: the repo-level ``plugins/`` directory."""
    return DEFAULT_PLUGINS_DIR


def resolve_source() -> str | None:
    """Return the configured registry index URL, or None when unset/empty."""
    raw = (os.environ.get(REGISTRY_ENV_VAR) or "").strip()
    return raw or None


def _read_disabled(dest_dir: Path) -> set[str]:
    """Read the disable list WITHOUT creating it (read-only layer); never raises."""
    entries: set[str] = set()
    try:
        path = dest_dir / DISABLED_FILE
        if not path.is_file():
            return entries
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                entries.add(line)
    except OSError:
        log.exception("Could not read %s; treating as empty", dest_dir / DISABLED_FILE)
    return entries


def add_disabled(dest_dir: Path | str | None, slug: str) -> bool:
    """Add ``slug`` to ``.disabled.txt`` (idempotent); True if the file changed."""
    root = Path(dest_dir) if dest_dir else plugins_root()
    root.mkdir(parents=True, exist_ok=True)
    path = root / DISABLED_FILE
    lines: list[str] = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8").splitlines()
    active = {ln.split("#", 1)[0].strip() for ln in lines}
    if slug in active:
        return False
    lines.append(slug)
    atomic_write_text(path, "\n".join(lines).rstrip("\n") + "\n")
    return True


def remove_disabled(dest_dir: Path | str | None, slug: str) -> bool:
    """Drop every bare ``slug`` line from ``.disabled.txt``; True if changed."""
    root = Path(dest_dir) if dest_dir else plugins_root()
    path = root / DISABLED_FILE
    if not path.is_file():
        return False
    kept: list[str] = []
    changed = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.split("#", 1)[0].strip() == slug:
            changed = True
            continue
        kept.append(line)
    if changed:
        atomic_write_text(path, "\n".join(kept).rstrip("\n") + ("\n" if kept else ""))
    return changed


def list_local_plugins(dest_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Inventory ``plugins/*/plugin.json`` into the shared per-plugin dict shape.

    Shape: ``{slug, version, description, permissions, enabled, source,
    entrypoint, tools, tier}``. ``enabled`` mirrors ``.disabled.txt`` (a plugin is disabled
    when its slug OR its directory name appears there — same rule as the
    loader). ``source`` is ``"registry"`` when the package carries a sync
    marker file, else ``"local"``. ``tools`` names the agent tools the manifest declares
    (P4), so the UI can show what a plugin adds. Invalid manifests are logged and skipped.

    As a side effect this populates :mod:`app.core.permissions` grants from
    each manifest's ``permissions`` list (T2.2) so ``granted(slug)`` reflects
    on-disk intent even before the loader runs.
    """
    root = Path(dest_dir) if dest_dir else plugins_root()
    disabled = _read_disabled(root)
    out: list[dict[str, Any]] = []
    if not root.is_dir():
        return out
    for manifest_path in sorted(root.glob("*/plugin.json")):
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("manifest must be an object")
        except Exception:  # noqa: BLE001
            log.warning("Skipping unreadable plugin manifest %s", manifest_path)
            continue
        slug = str(data.get("slug") or manifest_path.parent.name)
        perms = [str(p) for p in (data.get("permissions") or [])]
        # T2.2: keep permission grants in sync with manifest
        try:
            from app.core import permissions as _perm

            _perm.set_grants(slug, perms)
        except Exception:  # noqa: BLE001
            log.exception("Failed to sync permission grants for '%s'", slug)
        out.append(
            {
                "slug": slug,
                "version": str(data.get("version") or ""),
                "description": str(data.get("description") or ""),
                "permissions": perms,
                "enabled": slug not in disabled and manifest_path.parent.name not in disabled,
                "source": "registry" if (manifest_path.parent / REGISTRY_MARKER).is_file() else "local",
                "entrypoint": str(data.get("entrypoint") or ""),
                # P4: what the plugin puts in front of the model, so the Marketplace can
                # say "this adds 2 tools" instead of the user discovering it later.
                "tools": [
                    str(t.get("name"))
                    for t in (data.get("tools") or [])
                    if isinstance(t, dict) and t.get("name")
                ],
                "tier": str(data.get("tier") or "optional"),
                "has_ui": bool(data.get("ui")),
                "ui_label": str((data.get("ui") or {}).get("label") or "") if isinstance(data.get("ui"), dict) else "",
                "ui_links": list((data.get("ui") or {}).get("links") or []) if isinstance(data.get("ui"), dict) else [],
                "has_settings": bool(data.get("settings_schema")),
                "settings_schema": data.get("settings_schema") if isinstance(data.get("settings_schema"), dict) else {},
            }
        )
    return out


def live_slugs() -> set[str]:
    """Slugs currently loaded by the ext loader (empty when it was never run)."""
    try:
        from ..ext import loader

        return loader.live_slugs()
    except Exception:  # noqa: BLE001
        return set()


def _mark_sync(ok: bool) -> None:
    global _last_sync_status
    with _sync_lock:
        _last_sync_status = "ok" if ok else "unavailable"


def reset_sync_state() -> None:
    """Forget the cached last-sync result (used by tests)."""
    global _last_sync_status
    with _sync_lock:
        _last_sync_status = None


def last_sync_status() -> str | None:
    """None until the first sync attempt, then "ok"/"unavailable"."""
    with _sync_lock:
        return _last_sync_status


def registry_status(source: str | None = None) -> str:
    """Classify registry reachability: "not-configured" | "ok" | "unavailable".

    Uses the cached last-sync verdict when present; otherwise one cheap HEAD
    probe (short timeout) — plain listings never do heavy network work.
    """
    src = resolve_source() if source is None else source
    if not src:
        return "not-configured"
    cached = last_sync_status()
    if cached is not None:
        return cached
    try:
        request = Request(src, method="HEAD")
        with urlopen(request, timeout=HEAD_PROBE_TIMEOUT):
            pass
        return "ok"
    except Exception:  # noqa: BLE001
        log.warning("Registry HEAD probe failed for %s", src)
        return "unavailable"


def _fetch_bytes(url: str, timeout: float) -> bytes:
    """GET ``url`` and return the body; raises on any network/HTTP problem."""
    with urlopen(Request(url, method="GET"), timeout=timeout) as resp:
        return resp.read()


def _fetch_json(url: str, timeout: float) -> Any:
    return json.loads(_fetch_bytes(url, timeout).decode("utf-8"))


def _local_version(plugin_dir: Path) -> str | None:
    """Currently installed version for ``plugin_dir`` or None when absent."""
    manifest = plugin_dir / "plugin.json"
    if not manifest.is_file():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        version = data.get("version") if isinstance(data, dict) else None
        return str(version) if version else None
    except Exception:  # noqa: BLE001
        return None


def _extract_plugin_zip(payload: bytes, dest_slug_dir: Path, slug: str) -> None:
    """Extract a ``<slug>/...``-rooted zip into ``dest_slug_dir`` (zip-slip safe).

    Archive members may carry the leading ``<slug>/`` folder (canonical
    layout) or be relative already; both land directly inside
    ``dest_slug_dir``. Absolute paths and ``..`` traversal are rejected.
    """
    dest_resolved = dest_slug_dir.resolve()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            parts = [p for p in PurePosixPath(info.filename.replace("\\", "/")).parts if p]
            while parts and parts[0] == slug:
                parts = parts[1:]
            rel = PurePosixPath(*parts) if parts else None
            if rel is None or rel.is_absolute() or any(part == ".." for part in rel.parts):
                raise ValueError(f"unsafe zip member rejected: {info.filename!r}")
            target = dest_slug_dir.joinpath(*rel.parts)
            if not str(target.resolve()).startswith(str(dest_resolved)):
                raise ValueError(f"zip-slip blocked: {info.filename!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))


def sync_plugins(
    index_url: str,
    dest_dir: Path | str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Pull every registry entry into ``<dest>/<slug>/``; never raises.

    Returns ``{"pulled": [slug, ...], "failed": [{"slug", "error"}, ...]}``.
    Skips silently (neither pulled nor failed): entries whose on-disk version
    already matches (unless ``force``) and disabled plugins (never overwritten
    without ``force``). Index-level problems are reported with ``slug == ""``.
    """
    result: dict[str, Any] = {"pulled": [], "failed": []}
    root = Path(dest_dir) if dest_dir else plugins_root()

    try:
        index = _fetch_json(index_url, timeout)
    except Exception as exc:  # noqa: BLE001
        log.warning("Plugin registry index fetch failed (%s): %s", index_url, exc)
        _mark_sync(False)
        result["failed"].append({"slug": "", "error": f"registry index unreachable: {exc}"})
        return result
    _mark_sync(True)

    entries = index.get("plugins") if isinstance(index, dict) else None
    if not isinstance(entries, list):
        result["failed"].append({"slug": "", "error": "registry index malformed: missing 'plugins' list"})
        return result

    disabled = _read_disabled(root)
    for entry in entries:
        if not isinstance(entry, dict):
            result["failed"].append({"slug": "", "error": "registry entry must be an object"})
            continue
        slug = str(entry.get("slug") or "").strip()
        version = str(entry.get("version") or "").strip()
        url = str(entry.get("url") or "").strip()
        if not slug or not url:
            result["failed"].append({"slug": slug, "error": "entry needs 'slug' and 'url'"})
            continue
        # A registry is remote input. An unchecked slug like `../../backend` joins outside the
        # plugins root, and the extracted archive then writes there.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", slug) or ".." in slug:
            result["failed"].append({"slug": slug, "error": "invalid slug (letters, digits, . _ - only)"})
            continue
        try:
            dest_slug_dir = (root / slug).resolve()
            if root.resolve() not in dest_slug_dir.parents:
                result["failed"].append({"slug": slug, "error": "slug escapes the plugins root"})
                continue
            if not force:
                current = _local_version(dest_slug_dir)
                if version and current == version:
                    log.info("Plugin '%s' already at %s; skipping", slug, version)
                    continue
                if slug in disabled:
                    log.info("Plugin '%s' is disabled; not overwriting without force", slug)
                    continue
            kind = str(entry.get("kind") or "plugin").strip().lower()
            if kind != "plugin":
                # Skills and bundles are separate install units; refusing explicitly is
                # better than extracting a skill zip into the plugin root.
                result["failed"].append(
                    {"slug": slug, "error": f"unsupported entry kind {kind!r} (expected 'plugin')"}
                )
                continue
            min_version = str(
                entry.get("min_axiom") or entry.get("axiom_min_version") or ""
            ).strip()
            if min_version and not _version_at_least(min_version):
                result["failed"].append(
                    {
                        "slug": slug,
                        "error": f"needs Axiom >= {min_version}; this build is {_app_version()}",
                    }
                )
                continue
            payload = _fetch_bytes(url, timeout)
            expected = str(entry.get("sha256") or "").strip().lower()
            if expected:
                actual = hashlib.sha256(payload).hexdigest()
                if actual != expected:
                    # Integrity, not convenience: a zip that does not match the index is
                    # not the package that was reviewed.
                    result["failed"].append(
                        {
                            "slug": slug,
                            "error": (
                                f"sha256 mismatch: index {expected[:12]}…, downloaded "
                                f"{actual[:12]}…"
                            ),
                        }
                    )
                    continue
            _extract_plugin_zip(payload, dest_slug_dir, slug)
            atomic_write_json(
                dest_slug_dir / REGISTRY_MARKER,
                {
                    "version": version,
                    "index": index_url,
                    "sha256": expected,
                    "pulled_at": datetime.now(timezone.utc).isoformat(),
                },
                indent=2,
            )
            log.info("Pulled plugin '%s' v%s from registry", slug, version or "?")
            result["pulled"].append(slug)
        except Exception as exc:  # noqa: BLE001
            log.warning("Failed to pull plugin '%s': %s", slug, exc)
            result["failed"].append({"slug": slug, "error": f"{type(exc).__name__}: {exc}"})
    return result


def _app_version() -> str:
    try:
        from app.audit.provenance import app_version

        return str(app_version())
    except Exception:  # noqa: BLE001
        return "0.0.0"


def _version_at_least(minimum: str) -> bool:
    """True when the running build is >= ``minimum`` (semver-ish, numeric compare).

    An unparseable minimum is treated as satisfied: refusing on a malformed index entry
    would block every install for a metadata typo, and the sha check still applies.
    """

    def _parts(text: str) -> tuple[int, ...]:
        out = []
        for part in str(text or "").split("."):
            digits = "".join(ch for ch in part if ch.isdigit())
            out.append(int(digits) if digits else 0)
        return tuple(out)

    try:
        have = _parts(_app_version())
        need = _parts(minimum)
    except Exception:  # noqa: BLE001
        return True
    width = max(len(have), len(need))
    have = have + (0,) * (width - len(have))
    need = need + (0,) * (width - len(need))
    return have >= need


__all__ = [
    "DEFAULT_PLUGINS_DIR",
    "DEFAULT_TIMEOUT",
    "DISABLED_FILE",
    "REGISTRY_ENV_VAR",
    "REGISTRY_MARKER",
    "add_disabled",
    "list_local_plugins",
    "live_slugs",
    "plugins_root",
    "registry_status",
    "remove_disabled",
    "reset_sync_state",
    "resolve_source",
    "sync_plugins",
]
