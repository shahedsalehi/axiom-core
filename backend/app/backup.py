"""Full-state backup & restore — single tar.gz covering all runtime state.

Three trees hold state, and two of them are literally named ``data_cache``:

  backend/data_cache/     caches, agent config, memos, parquet bars -> "data_cache/"
  backend/data/           user store and other data files           -> "data/"
  <repo root>/data_cache/ the SQLite database (the store of record), the event
                          bus log, priors config, market snapshots  -> "repo/data_cache/"

The repo-root tree used to be outside the inventory entirely, which meant the
database holding every migrated store (research sessions, plans, experiments,
learnings, episodes, shares) was in no backup at all. Anything outside
``backend/`` is archived under a ``repo/`` prefix — its path relative to the repo
root — so the two ``data_cache`` trees cannot collide, and restore puts each
file back where it came from.

SQLite files are copied through the online backup API instead of being read as
raw bytes, so the snapshot is consistent even while the server is writing. The
``-wal``/``-shm`` sidecars are consequently neither archived nor needed.

Design: the orchestrator only needs to do:
    from .backup import router as backup_router
    app.include_router(backup_router)
"""

from __future__ import annotations

import io
import json
import platform
import shutil
import sqlite3
import tarfile
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, UploadFile, File, Request
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _require_admin(request: Request):
    """None for an admin; otherwise the response to return.

    The auth middleware only gates ``/api/admin/*``, so a handler under another
    prefix has to enforce this itself (the same pattern the jobs router uses).
    An import problem fails CLOSED: a backup endpoint that cannot prove the caller
    is an admin must not serve the archive.
    """
    from fastapi.responses import JSONResponse

    try:
        from .main import _admin_gate

        return _admin_gate(request)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=503,
            content={"ok": False, "error": f"admin gate unavailable: {exc}"},
        )


def _repo_root() -> Path:
    """The repo root, derived from BACKEND_DIR at call time.

    Derived rather than cached so that patching BACKEND_DIR (tests do that) also
    moves the repo-root tree; a cached constant would let a test reach the real
    database.
    """
    return BACKEND_DIR.parent


# Archive prefixes, and the directory each one restores into.
_PREFIX_BACKEND = "data_cache/"
_PREFIX_DATA = "data/"
_PREFIX_REPO = "repo/"

router = APIRouter(prefix="/api/backup", tags=["backup"])


def _inventory_roots() -> list[Path]:
    """Roots that constitute the complete runtime state."""
    return [
        BACKEND_DIR / "data_cache",
        BACKEND_DIR / "data",
        _repo_root() / "data_cache",
    ]


def _root_label(root: Path) -> str:
    """Repo-relative label, so the two ``data_cache`` trees are distinguishable."""
    try:
        rel = root.relative_to(_repo_root())
    except ValueError:
        return root.name
    return rel.as_posix() or root.name


def _is_sidecar(p: Path) -> bool:
    """True for SQLite WAL sidecars, which are transient and must not be archived.

    The online backup API already yields a consistent database image, so copying
    a mid-write ``-wal`` alongside it would only risk a torn restore.
    """
    name = p.name
    return name.endswith("-wal") or name.endswith("-shm") or name.endswith("-journal")


def _arcname_for(p: Path, root: Path) -> str | None:
    """Archive name for one file, or None when it is outside every known tree.

    Files under ``backend/`` keep their path relative to it (``data_cache/...``,
    ``data/...``); anything else under the repo root is prefixed ``repo/`` so it
    restores to where it came from instead of into the wrong ``data_cache``.
    """
    try:
        rel = p.relative_to(BACKEND_DIR)
    except ValueError:
        try:
            rel = Path(_PREFIX_REPO) / p.relative_to(_repo_root())
        except ValueError:
            # Neither tree — e.g. a monkeypatched tmp root in tests.
            try:
                rel = Path(root.name) / p.relative_to(root)
            except ValueError:
                return None
    arcname = rel.as_posix()
    if not arcname.startswith((_PREFIX_BACKEND, _PREFIX_DATA, _PREFIX_REPO)):
        return None
    return arcname


def _collect_inventory_files(roots: list[Path] | None = None) -> list[tuple[Path, str]]:
    """Walk inventory roots, return (absolute_path, arcname) for each file.

    Skips __pycache__, *.pyc and SQLite sidecars.  arcname is relative to
    BACKEND_DIR, or ``repo/``-prefixed for state outside backend/.
    """
    if roots is None:
        roots = _inventory_roots()
    out: list[tuple[Path, str]] = []
    for root in roots:
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts:
                continue
            if p.suffix == ".pyc":
                continue
            if _is_sidecar(p):
                continue
            arcname = _arcname_for(p, root)
            if arcname is None:
                continue
            out.append((p, arcname))
    return out


def _build_manifest_dict(files: list[tuple[Path, str]]) -> dict:
    """Build the _manifest.json dict for the archive."""
    file_list = []
    total = 0
    for p, arcname in files:
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        total += size
        file_list.append({"path": arcname, "size": size})
    # deterministic order
    file_list.sort(key=lambda x: x["path"])
    return {
        "app": "axiom-trading",
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_host": platform.node(),
        "file_count": len(file_list),
        "total_bytes": total,
        "files": file_list,
    }


def get_inventory_summary(roots: list[Path] | None = None) -> dict:
    """Live inventory summary for GET /api/backup/manifest."""
    if roots is None:
        roots = _inventory_roots()
    roots_info = []
    grand_files = 0
    grand_bytes = 0
    for root in roots:
        count = 0
        total = 0
        if root.exists():
            for p in root.rglob("*"):
                if not p.is_file():
                    continue
                if "__pycache__" in p.parts:
                    continue
                if p.suffix == ".pyc":
                    continue
                if _is_sidecar(p):
                    continue
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                count += 1
                total += size
        roots_info.append(
            {
                "name": root.name,
                # `name` alone is ambiguous (two roots are called data_cache);
                # `path` is repo-relative and unique.
                "path": _root_label(root),
                "file_count": count,
                "total_bytes": total,
            }
        )
        grand_files += count
        grand_bytes += total
    return {"roots": roots_info, "grand_total_files": grand_files, "grand_total_bytes": grand_bytes}


# alias for tests that may import a different name
def get_manifest_summary(*args, **kwargs):
    return get_inventory_summary(*args, **kwargs)


def manifest_summary(*args, **kwargs):
    return get_inventory_summary(*args, **kwargs)


def _snapshot_sqlite(src: Path, dest: Path) -> bool:
    """Write a consistent copy of a SQLite database via the online backup API.

    A raw byte copy of a live database can tear, and its ``-wal`` may hold
    committed pages the main file does not have yet. The backup API takes a read
    lock for the duration, so the result is a valid database either way.

    Both handles are CLOSED explicitly: a ``with sqlite3.connect(...)`` block only
    commits, so the source handle kept a read transaction (pinning the WAL) and the
    destination handle made the temp-dir cleanup fail on Windows.
    """
    try:
        with closing(sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(dest)) as target:
                source.backup(target)
        return True
    except Exception:  # noqa: BLE001 - fall back to copying the bytes
        return False


def _write_archive(path: Path, roots: list[Path] | None = None) -> dict:
    """Write the tar.gz to ``path`` and return its manifest.

    Split out from ``build_archive_bytes`` so the HTTP endpoint can stream a file
    instead of holding the whole archive in memory twice (the parquet cache makes
    that an OOM risk). The bytes API is kept for callers that genuinely need bytes.
    """
    files = _collect_inventory_files(roots)
    manifest = _build_manifest_dict(files)
    # mkdtemp + best-effort cleanup rather than TemporaryDirectory: on Windows a
    # locked or ACL-restricted temp directory makes cleanup raise, which would
    # turn a backup that already succeeded into a 500.
    tmp_dir = Path(tempfile.mkdtemp(prefix="axiom-backup-"))
    try:
        snapshots: dict[Path, Path] = {}
        for index, (p, _arc) in enumerate(files):
            if p.suffix != ".db":
                continue
            dest = tmp_dir / f"snapshot-{index}.db"
            if _snapshot_sqlite(p, dest):
                snapshots[p] = dest
        with tarfile.open(path, mode="w:gz") as tar:
            # manifest at archive root
            data = json.dumps(manifest, indent=2).encode("utf-8")
            info = tarfile.TarInfo(name="_manifest.json")
            info.size = len(data)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))
            for p, arcname in sorted(files, key=lambda x: x[1]):
                # tar.add preserves file metadata; recursive=False keeps dirs out
                tar.add(str(snapshots.get(p, p)), arcname=arcname, recursive=False)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return manifest


def build_archive_file(roots: list[Path] | None = None) -> tuple[Path, dict]:
    """Build the archive into a temp file; the caller owns and must delete it."""
    fd, name = tempfile.mkstemp(prefix="axiom-backup-", suffix=".tar.gz")
    import os

    os.close(fd)
    path = Path(name)
    try:
        manifest = _write_archive(path, roots)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path, manifest


def build_archive_bytes(roots: list[Path] | None = None) -> tuple[bytes, dict]:
    """Build tar.gz bytes and return (bytes, manifest_dict).

    SQLite databases are archived as a consistent snapshot rather than as raw
    bytes, so the archive stays valid while the server is running. Prefer
    ``build_archive_file`` for an HTTP response; this materializes the archive.
    """
    path, manifest = build_archive_file(roots)
    try:
        return path.read_bytes(), manifest
    finally:
        path.unlink(missing_ok=True)


# additional aliases for test compatibility
def build_backup_archive(*args, **kwargs):
    return build_archive_bytes(*args, **kwargs)


def _build_archive_bytes(*args, **kwargs):
    return build_archive_bytes(*args, **kwargs)


@router.get("/manifest")
def api_manifest(request: Request):
    """What would be backed up — live file counts per root."""
    denied = _require_admin(request)
    if denied is not None:
        return denied
    return get_inventory_summary()


def _file_chunks(path: Path, chunk_size: int = 1024 * 1024):
    """Yield a file in bounded chunks so a large backup never sits in memory."""
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            yield chunk


@router.get("/download")
def api_download(request: Request, filename: str | None = Query(None)):
    """Download a tar.gz of all runtime state + _manifest.json."""
    # A backup contains every API key, every password hash and every user's
    # research, so it is an administrator action, not a member one.
    denied = _require_admin(request)
    if denied is not None:
        return denied
    path, _ = build_archive_file()
    if not filename:
        now = datetime.now(timezone.utc)
        filename = f"axiom-backup-{now.strftime('%Y%m%d-%H%M')}.tar.gz"
    # ensure .tar.gz suffix
    if not filename.endswith(".tar.gz"):
        if filename.endswith(".tar") or filename.endswith(".gz"):
            pass
        else:
            # keep as-is; browser will use whatever is provided
            pass
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return StreamingResponse(
        _file_chunks(path),
        media_type="application/gzip",
        headers=headers,
        # The archive is a temp file; delete it whether the client finished or not.
        background=BackgroundTask(path.unlink, missing_ok=True),
    )


@router.post("/restore")
async def api_restore(request: Request, file: UploadFile = File(...)):
    """Restore a backup archive — extracts only the known runtime-state trees."""
    denied = _require_admin(request)
    if denied is not None:
        return denied
    data = await file.read()
    # validate gzip tar
    try:
        bio = io.BytesIO(data)
        tar = tarfile.open(fileobj=bio, mode="r:gz")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Not a valid gzip tar archive: {exc}") from exc

    # validate manifest
    try:
        m = tar.getmember("_manifest.json")
    except KeyError:
        raise HTTPException(status_code=400, detail="Archive missing _manifest.json — not a valid Axiom backup.")
    try:
        f = tar.extractfile(m)
        manifest = json.loads(f.read().decode("utf-8")) if f else {}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Invalid _manifest.json: {exc}") from exc
    if manifest.get("app") != "axiom-trading":
        raise HTTPException(status_code=400, detail="Manifest app != 'axiom-trading' — not a valid Axiom backup.")

    # (archive prefix, directory to restore into, whether to strip the prefix)
    restore_map = [
        (_PREFIX_BACKEND, BACKEND_DIR, False),
        (_PREFIX_DATA, BACKEND_DIR, False),
        (_PREFIX_REPO, _repo_root(), True),
    ]
    restored = 0
    skipped = 0
    for member in tar.getmembers():
        name = member.name
        if name == "_manifest.json":
            continue
        # skip absolute paths and traversal components
        if name.startswith("/") or name.startswith("\\"):
            skipped += 1
            continue
        # Path parts check for ..
        if ".." in Path(name).parts:
            skipped += 1
            continue
        match = next((entry for entry in restore_map if name.startswith(entry[0])), None)
        if match is None:
            skipped += 1
            continue
        prefix, base, strip = match
        relative = name[len(prefix) :] if strip else name
        # extra safety: the resolved path must stay inside its base directory
        out_path = (base / relative).resolve()
        try:
            out_path.relative_to(base.resolve())
        except ValueError:
            skipped += 1
            continue
        # handle directories
        if member.isdir():
            try:
                out_path.mkdir(parents=True, exist_ok=True)
            except Exception:  # noqa: BLE001
                skipped += 1
            continue
        # only regular files
        extracted = tar.extractfile(member)
        if extracted is None:
            skipped += 1
            continue
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with open(out_path, "wb") as out:
                out.write(extracted.read())
            if out_path.suffix == ".db":
                # A stale -wal/-shm from the previous database does not match the
                # restored header salt: SQLite can reject the file as malformed.
                for side in ("-wal", "-shm"):
                    try:
                        Path(str(out_path) + side).unlink(missing_ok=True)
                    except OSError:
                        pass
            restored += 1
        except Exception:  # noqa: BLE001
            skipped += 1
            continue
    tar.close()
    try:
        from .core import db as _db

        _db.reset_schema_ready()
    except Exception:  # noqa: BLE001 — the restored files are already in place
        pass
    return {"restored_files": restored, "skipped": skipped, "manifest": manifest}
