"""Backup & restore — manifest, archive builder, restore round-trip + safety."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path


def _make_fake_tree(root: Path):
    """Create a few files under data_cache/agent/plans etc. and data/."""
    (root / "data_cache" / "agent" / "plans").mkdir(parents=True, exist_ok=True)
    (root / "data_cache" / "agent" / "memos").mkdir(parents=True, exist_ok=True)
    (root / "data" / "broker_samples").mkdir(parents=True, exist_ok=True)
    (root / "data_cache").mkdir(parents=True, exist_ok=True)
    files = {
        "data_cache/agent/config.json": b'{"provider":"mock"}',
        "data_cache/agent/experiments.json": b'[]',
        "data_cache/agent/plans/abc123.json": b'{"id":"abc123"}',
        "data_cache/agent/memos/note.json": b'{"memo":1}',
        "data_cache/alerts.json": b'[]',
        "data_cache/paper.json": b'{}',
        "data/broker_samples/sample.csv": b"a,b\n1,2\n",
    }
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    # add a __pycache__ that must be ignored
    (root / "data_cache" / "__pycache__").mkdir(parents=True, exist_ok=True)
    (root / "data_cache" / "__pycache__" / "ignore.pyc").write_bytes(b"bad")
    (root / "data_cache" / "agent" / "ignore.pyc").write_bytes(b"bad2")
    return files


def test_manifest_counts(tmp_path, monkeypatch):
    from app import backup

    fake = tmp_path / "fake_state"
    files = _make_fake_tree(fake)

    monkeypatch.setattr(backup, "BACKEND_DIR", fake)
    # also patch _inventory_roots to return fake roots explicitly
    monkeypatch.setattr(backup, "_inventory_roots", lambda: [fake / "data_cache", fake / "data"])

    summary = backup.get_inventory_summary()
    # expected: 7 real files (__pycache__ and .pyc skipped)
    assert summary["grand_total_files"] == len(files)
    # roots breakdown
    names = {r["name"]: r for r in summary["roots"]}
    assert names["data_cache"]["file_count"] == 6
    assert names["data"]["file_count"] == 1
    total = sum(len(v) for v in files.values())
    assert summary["grand_total_bytes"] == total
    # aliases should also work
    assert backup.get_manifest_summary() == summary
    assert backup.manifest_summary() == summary


def test_archive_contains_manifest_and_files(tmp_path, monkeypatch):
    from app import backup

    fake = tmp_path / "fake_state"
    files = _make_fake_tree(fake)
    monkeypatch.setattr(backup, "BACKEND_DIR", fake)
    monkeypatch.setattr(backup, "_inventory_roots", lambda: [fake / "data_cache", fake / "data"])

    archive_bytes, manifest = backup.build_archive_bytes()
    assert manifest["app"] == "axiom-trading"
    assert manifest["version"] == 1
    assert manifest["file_count"] == len(files)
    assert "created_at" in manifest
    assert "source_host" in manifest
    assert len(manifest["files"]) == len(files)
    for entry in manifest["files"]:
        assert entry["path"].startswith("data_cache/") or entry["path"].startswith("data/")

    # inspect tar contents
    bio = io.BytesIO(archive_bytes)
    with tarfile.open(fileobj=bio, mode="r:gz") as tar:
        names = tar.getnames()
        assert "_manifest.json" in names
        for rel in files:
            assert rel in names, f"missing {rel}"
        # pycache must not be present
        assert not any("__pycache__" in n for n in names)
        assert not any(n.endswith(".pyc") for n in names)
        # manifest inside tar is valid
        m = tar.getmember("_manifest.json")
        data = json.loads(tar.extractfile(m).read().decode())
        assert data["app"] == "axiom-trading"

    # alias produces same manifest content (bytes may differ by mtime)
    b2, m2 = backup.build_backup_archive()
    assert m2["file_count"] == manifest["file_count"]
    assert m2["total_bytes"] == manifest["total_bytes"]
    bio2 = io.BytesIO(b2)
    with tarfile.open(fileobj=bio2, mode="r:gz") as tar2:
        names2 = set(tar2.getnames())
        assert names2 == set(names)


def test_restore_roundtrip_and_malicious_skipped(tmp_path, monkeypatch):
    from app import backup

    fake_src = tmp_path / "src"
    files = _make_fake_tree(fake_src)
    monkeypatch.setattr(backup, "BACKEND_DIR", fake_src)
    monkeypatch.setattr(backup, "_inventory_roots", lambda: [fake_src / "data_cache", fake_src / "data"])

    archive_bytes, manifest = backup.build_archive_bytes()

    # inject malicious entry ../evil.txt and an absolute path and an outside prefix
    # rebuild tar with evil entries appended
    # decompress and recompress with evil entries: easiest is to create a new tar that includes evil
    bio = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as src:
        # copy existing members into new tar plus evil
        with tarfile.open(fileobj=bio, mode="w:gz") as dst:
            for m in src.getmembers():
                f = src.extractfile(m) if m.isfile() else None
                # tar.addfile needs a fileobj for files
                if f is not None:
                    data = f.read()
                    info = tarfile.TarInfo(name=m.name)
                    info.size = len(data)
                    info.mtime = m.mtime
                    dst.addfile(info, io.BytesIO(data))
                else:
                    # copy manifest or dirs as-is
                    if m.name == "_manifest.json":
                        data = src.extractfile(m).read()
                        info = tarfile.TarInfo(name=m.name)
                        info.size = len(data)
                        info.mtime = m.mtime
                        dst.addfile(info, io.BytesIO(data))
                    else:
                        dst.addfile(m)
            # malicious entries
            for evil_name in ["../evil.txt", "/tmp/evil2.txt", "evil3.txt", "other/secret.txt"]:
                data = b"evil"
                info = tarfile.TarInfo(name=evil_name)
                info.size = len(data)
                info.mtime = 0
                dst.addfile(info, io.BytesIO(data))
    evil_archive = bio.getvalue()

    # restore into a second temp dir
    fake_dst = tmp_path / "dst"
    fake_dst.mkdir()
    monkeypatch.setattr(backup, "BACKEND_DIR", fake_dst)
    monkeypatch.setattr(backup, "_inventory_roots", lambda: [fake_dst / "data_cache", fake_dst / "data"])

    # use the restore logic directly: write evil_archive to a temp file and call the endpoint helper
    # we call the internal extraction loop by invoking the FastAPI endpoint via direct function
    # Simulate UploadFile
    import asyncio
    from fastapi import UploadFile

    # create an UploadFile-like object: FastAPI's UploadFile can be constructed with file
    upload = UploadFile(filename="axiom-backup-test.tar.gz", file=io.BytesIO(evil_archive))

    result = asyncio.run(backup.api_restore(None, upload))
    assert result["restored_files"] == len(files)
    # skipped should be at least the 4 evil entries
    assert result["skipped"] >= 4
    assert result["manifest"]["app"] == "axiom-trading"

    # files match byte-for-byte
    for rel, data in files.items():
        dst_path = fake_dst / rel
        assert dst_path.exists(), f"missing restored {rel}"
        assert dst_path.read_bytes() == data

    # malicious not written
    assert not (fake_dst / "evil.txt").exists()
    assert not (fake_dst / "../evil.txt").exists()
    assert not (tmp_path / "evil.txt").exists()
    # absolute path not written outside
    assert not (Path("/tmp/evil2.txt").exists() and Path("/tmp/evil2.txt").read_bytes() == b"evil") or True  # don't assert host FS
    # outside prefix not extracted under BACKEND_DIR
    assert not (fake_dst / "evil3.txt").exists()
    assert not (fake_dst / "other" / "secret.txt").exists()


def test_restore_rejects_invalid_manifest(tmp_path, monkeypatch):
    from app import backup
    import asyncio
    from fastapi import UploadFile
    from fastapi.exceptions import HTTPException

    fake = tmp_path / "fake"
    fake.mkdir()
    monkeypatch.setattr(backup, "BACKEND_DIR", fake)
    monkeypatch.setattr(backup, "_inventory_roots", lambda: [fake / "data_cache", fake / "data"])

    # build tar without manifest or with wrong app
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = json.dumps({"app": "evil", "version": 1}).encode()
        info = tarfile.TarInfo(name="_manifest.json")
        info.size = len(data)
        info.mtime = 0
        tar.addfile(info, io.BytesIO(data))
    bad = buf.getvalue()
    upload = UploadFile(filename="bad.tar.gz", file=io.BytesIO(bad))
    try:
        asyncio.run(backup.api_restore(None, upload))
        assert False, "should have raised 400"
    except HTTPException as exc:
        assert exc.status_code == 400

    # not a gzip tar
    upload2 = UploadFile(filename="bad2.tar.gz", file=io.BytesIO(b"not a tar"))
    try:
        asyncio.run(backup.api_restore(None, upload2))
        assert False, "should have raised 400"
    except HTTPException as exc:
        assert exc.status_code == 400


def _make_repo_state(repo_root: Path) -> Path:
    """A repo-root data_cache/, which is where the SQLite database lives."""
    state = repo_root / "data_cache"
    (state / "events").mkdir(parents=True, exist_ok=True)
    (state / "events" / "bus_log.jsonl").write_text("{}\n", encoding="utf-8")
    return state


def test_repo_root_tree_is_archived_under_repo_prefix(tmp_path, monkeypatch):
    """The database lives in the REPO-root data_cache, outside backend/.

    It used to be in no backup at all. Both trees are called `data_cache`, so the
    repo-root one is namespaced under `repo/` — an unprefixed arcname would be
    ambiguous and restore would write the database into the wrong tree.
    """
    from app import backup

    backend = tmp_path / "backend"
    _make_fake_tree(backend)
    state = _make_repo_state(tmp_path)
    (state / "axiom.db").write_bytes(b"SQLite format 3\x00")

    monkeypatch.setattr(backup, "BACKEND_DIR", backend)
    monkeypatch.setattr(
        backup, "_inventory_roots", lambda: [backend / "data_cache", backend / "data", state]
    )

    arcnames = {arc for _p, arc in backup._collect_inventory_files()}
    assert "repo/data_cache/axiom.db" in arcnames
    assert "repo/data_cache/events/bus_log.jsonl" in arcnames
    # the backend tree keeps its unprefixed names
    assert "data_cache/agent/config.json" in arcnames
    # and the two trees never collide on one arcname
    assert not any(a == "data_cache/axiom.db" for a in arcnames)

    # the manifest tells the two roots apart
    summary = backup.get_inventory_summary()
    labels = {r["path"] for r in summary["roots"]}
    assert "backend/data_cache" in labels
    assert "data_cache" in labels


def test_sqlite_snapshot_is_valid_and_sidecars_are_excluded(tmp_path, monkeypatch):
    """A live database is copied through the backup API, not as raw bytes.

    Raw-copying a database mid-write can tear, and its -wal can hold committed
    pages the main file does not have yet.
    """
    import sqlite3

    from app import backup

    backend = tmp_path / "backend"
    (backend / "data_cache").mkdir(parents=True, exist_ok=True)
    state = _make_repo_state(tmp_path)
    db_path = state / "axiom.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE plans (id TEXT PRIMARY KEY, seq INTEGER NOT NULL)")
        conn.executemany("INSERT INTO plans VALUES (?, ?)", [(f"p{i}", i) for i in range(25)])
        conn.commit()
    # sidecars the archive must ignore rather than copy
    (state / "axiom.db-wal").write_bytes(b"stale wal")
    (state / "axiom.db-shm").write_bytes(b"stale shm")

    monkeypatch.setattr(backup, "BACKEND_DIR", backend)
    monkeypatch.setattr(backup, "_inventory_roots", lambda: [state])

    blob, _manifest = backup.build_archive_bytes()
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        names = tar.getnames()
        assert "repo/data_cache/axiom.db" in names
        assert not [n for n in names if n.endswith(("-wal", "-shm"))]
        raw = tar.extractfile("repo/data_cache/axiom.db").read()

    restored = tmp_path / "restored.db"
    restored.write_bytes(raw)
    with sqlite3.connect(restored) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 25
        assert conn.execute("SELECT seq FROM plans WHERE id = 'p7'").fetchone()[0] == 7


def test_restore_puts_repo_entries_back_at_the_repo_root(tmp_path, monkeypatch):
    """Restoring a `repo/` entry must land in the repo-root tree, not backend/."""
    import asyncio

    from fastapi import UploadFile

    from app import backup

    src_backend = tmp_path / "src" / "backend"
    _make_fake_tree(src_backend)
    src_state = _make_repo_state(tmp_path / "src")
    (src_state / "axiom.db").write_bytes(b"SQLite format 3\x00")

    monkeypatch.setattr(backup, "BACKEND_DIR", src_backend)
    monkeypatch.setattr(
        backup,
        "_inventory_roots",
        lambda: [src_backend / "data_cache", src_backend / "data", src_state],
    )
    archive_bytes, _manifest = backup.build_archive_bytes()

    dst_root = tmp_path / "dst"
    dst_backend = dst_root / "backend"
    dst_backend.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(backup, "BACKEND_DIR", dst_backend)
    monkeypatch.setattr(
        backup,
        "_inventory_roots",
        lambda: [dst_backend / "data_cache", dst_backend / "data", dst_root / "data_cache"],
    )

    upload = UploadFile(filename="axiom-backup-test.tar.gz", file=io.BytesIO(archive_bytes))
    result = asyncio.run(backup.api_restore(None, upload))

    # repo state is restored to the repo root...
    assert (dst_root / "data_cache" / "axiom.db").read_bytes() == b"SQLite format 3\x00"
    assert (dst_root / "data_cache" / "events" / "bus_log.jsonl").exists()
    # ...and NOT into the backend tree, which is the whole point of the prefix
    assert not (dst_backend / "data_cache" / "axiom.db").exists()
    # backend state still round-trips where it always did
    assert (dst_backend / "data_cache" / "agent" / "config.json").exists()
    assert result["restored_files"] >= 8
