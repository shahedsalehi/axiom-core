"""The skills index: files are truth, SQLite is a catalogue.

A skill lives at ``<root>/<slug>/SKILL.md``. That file is the only authority on what the
skill *says*; the ``skills`` table exists so a listing, a catalogue block or a UI filter
does not have to stat and parse every directory, and ``skill_versions`` exists so a write
is reversible in one call. Nothing here writes a skill body into SQLite as the primary
copy — the same split the repo already uses for bars (parquet = truth, DuckDB = a view).

Two roots, one namespace:

* ``builtin`` — shipped inside the package, **read-only**. Editing one forks a copy into
  the user root; the fork shadows the original from then on.
* ``user`` — ``data_cache/skills`` (``AXIOM_SKILLS_ROOT`` overrides), writable.

Concurrency: single-process, like the rest of the agent stores. Every write is an atomic
replace (``io_utils.atomic_write_text``), so a crash cannot leave a half ``SKILL.md``, and
the index update follows the file. If the process dies between the two, ``refresh()``
reconciles on the next boot, because the file is the truth.
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..core import db, io_utils
from . import schema
from .schema import SkillError, SkillFrontmatter

log = logging.getLogger("axiom.skills.store")

#: Shipped skills. Inside the package so a ``pip install`` carries them.
BUILTIN_ROOT = Path(__file__).resolve().parent / "builtin"
#: Writable skills. Repo-root ``data_cache`` (gitignored), overridable for tests.
DEFAULT_USER_ROOT = Path(__file__).resolve().parents[3] / "data_cache" / "skills"
ENV_ROOT = "AXIOM_SKILLS_ROOT"

SKILL_FILE = "SKILL.md"
TRASH_DIR = ".trash"
#: A reference file is prompt material, not a data dump.
MAX_FILE_BYTES = 200_000

_INDEX_COLUMNS = (
    "slug, name, description, version, sha, path, source, tags, frontmatter, "
    "enabled, owner_user, created_at, updated_at, last_seen_at"
)


def user_root() -> Path:
    """The writable root, resolved at call time so a test can redirect it."""
    import os

    raw = (os.environ.get(ENV_ROOT) or "").strip()
    return Path(raw) if raw else DEFAULT_USER_ROOT


class SkillStore:
    """Read/write skills across both roots, with a SQLite index and version history."""

    def __init__(
        self,
        *,
        user_dir: Path | str | None = None,
        builtin_dir: Path | str | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        self.user_dir = Path(user_dir) if user_dir is not None else user_root()
        self.builtin_dir = Path(builtin_dir) if builtin_dir is not None else BUILTIN_ROOT
        self._db_path = db_path

    # ------------------------------------------------------------------ plumbing --

    @contextmanager
    def _conn(self) -> Iterator[Any]:
        # `connect_ready`, not `connect`: a skills-only caller (the CLI, a test that
        # builds a store without booting the app) must land on a database whose schema
        # exists, not on "no such table: skills".
        with db.connect_ready(self._db_path) as conn:
            yield conn

    def _root(self, source: str) -> Path:
        return self.builtin_dir if source == "builtin" else self.user_dir

    def _path(self, slug: str, source: str) -> Path:
        return self._root(source) / slug / SKILL_FILE

    def _resolve(self, slug: str) -> tuple[Path, str] | None:
        """Which file answers for ``slug``: the user copy wins, then the builtin."""
        user_path = self._path(slug, "local")
        if user_path.is_file():
            source = "marketplace" if (user_path.parent / ".registry").is_file() else "local"
            return user_path, source
        builtin_path = self._path(slug, "builtin")
        if builtin_path.is_file():
            return builtin_path, "builtin"
        return None

    # --------------------------------------------------------------------- reading --

    def refresh(self) -> dict[str, Any]:
        """Reconcile the index with the two roots.

        Returns ``{scanned, added, updated, removed, errors}``. A file that fails to parse
        is **not** allowed to remove its last good row: a half-saved file in an editor
        must not make a working skill vanish, and — just as important — it must not make a
        *shadowed builtin* reappear under the same slug. The error is reported instead.

        Shadowing is resolved by collecting candidates root-by-root (builtin first, user
        second, so the user copy wins) and only then parsing. Parsing during the scan
        would let a broken user file fall through to the builtin, silently changing what
        the slug means.
        """
        started = time.time()
        candidates: dict[str, tuple[Path, str]] = {}
        for root, default_source in ((self.builtin_dir, "builtin"), (self.user_dir, "local")):
            if not root.is_dir():
                continue
            for directory in sorted(root.iterdir()):
                if not directory.is_dir() or directory.name.startswith("."):
                    continue
                path = directory / SKILL_FILE
                if not path.is_file():
                    continue
                source = default_source
                if source == "local" and (directory / ".registry").is_file():
                    source = "marketplace"
                # Later root wins: the user copy shadows the builtin.
                candidates[directory.name] = (path, source)

        added = updated = 0
        errors: list[dict[str, str]] = []
        seen: set[str] = set()
        for slug, (path, source) in candidates.items():
            seen.add(slug)
            try:
                text = path.read_text(encoding="utf-8")
                front, _body = schema.parse(text, path=str(path))
                if not schema.SLUG_RE.match(slug):
                    raise SkillError(f"directory name is not a valid slug: {slug!r}")
            except (OSError, SkillError, UnicodeDecodeError) as exc:
                errors.append({"slug": slug, "path": str(path), "error": str(exc)})
                continue
            created = self._upsert(front, text, path, source, slug)
            if created == "added":
                added += 1
            elif created == "updated":
                updated += 1

        removed = self._drop_missing(seen)
        report = {
            "scanned": len(seen) + len(errors),
            "added": added,
            "updated": updated,
            "removed": removed,
            "errors": errors,
            "duration_ms": round((time.time() - started) * 1000, 1),
        }
        if added or updated or removed or errors:
            log.info(
                "skills refresh: %s added, %s updated, %s removed, %s errors",
                added, updated, removed, len(errors),
            )
        return report

    def _upsert(
        self, front: SkillFrontmatter, text: str, path: Path, source: str, slug: str
    ) -> str:
        """Insert or refresh one row. Returns 'added' | 'updated' | 'unchanged'."""
        now = time.time()
        sha = schema.sha_of(text)
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT sha, version, deleted_at FROM skills WHERE slug = :slug", {"slug": slug}
            ).fetchone()
            if existing is not None and existing["sha"] == sha and not existing["deleted_at"]:
                # Nothing changed on disk. Do NOT touch last_seen_at here: refresh() runs
                # on every agent run, and rewriting every row each time is write
                # amplification for a diagnostic column.
                return "unchanged"
            # The file's own `version` is authored; the index keeps it for display only.
            conn.execute(
                "INSERT INTO skills ("
                "slug, seq, name, description, version, sha, path, source, tags, "
                "frontmatter, enabled, owner_user, created_at, updated_at, last_seen_at) "
                "VALUES (:slug, (SELECT COALESCE(MAX(seq), 0) + 1 FROM skills), :name, "
                ":description, :version, :sha, :path, :source, :tags, :frontmatter, 1, "
                ":owner, :now, :now, :now) "
                "ON CONFLICT(slug) DO UPDATE SET "
                "name = excluded.name, description = excluded.description, "
                "version = excluded.version, sha = excluded.sha, path = excluded.path, "
                "source = excluded.source, tags = excluded.tags, "
                "frontmatter = excluded.frontmatter, updated_at = excluded.updated_at, "
                "last_seen_at = excluded.last_seen_at, enabled = 1, deleted_at = 0",
                {
                    "slug": slug,
                    "name": front.name,
                    "description": front.description,
                    "version": front.version,
                    "sha": sha,
                    "path": str(path),
                    "source": source,
                    "tags": json.dumps(list(front.tags)),
                    "frontmatter": json.dumps(front.as_dict()),
                    "owner": "",
                    "now": now,
                },
            )
        return "updated" if existing is not None else "added"

    def _drop_missing(self, seen: set[str]) -> int:
        """Tombstone index rows whose directory is gone (the file was already removed).

        Never DELETE the parent: `skill_versions.slug` is ON DELETE CASCADE, so deleting the
        index row would erase the published history the store promises to keep.
        """
        with self._conn() as conn:
            rows = conn.execute("SELECT slug FROM skills WHERE deleted_at = 0").fetchall()
            doomed = [row["slug"] for row in rows if row["slug"] not in seen]
            now = time.time()
            for slug in doomed:
                conn.execute(
                    "UPDATE skills SET enabled = 0, deleted_at = :now, updated_at = :now "
                    "WHERE slug = :slug",
                    {"slug": slug, "now": now},
                )
        return len(doomed)

    def list(
        self,
        *,
        enabled: bool | None = None,
        source: str | None = None,
        tag: str | None = None,
        include_deleted: bool = False,
    ) -> list[dict]:
        """Index rows, newest-updated first. No file reads, so this is the catalogue path."""
        clauses: list[str] = []
        params: dict[str, Any] = {}
        if not include_deleted:
            clauses.append("deleted_at = 0")
        if enabled is not None:
            clauses.append("enabled = :enabled")
            params["enabled"] = 1 if enabled else 0
        if source:
            clauses.append("source = :source")
            params["source"] = source
        sql = f"SELECT {_INDEX_COLUMNS} FROM skills"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY slug"
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        out = [_row(row) for row in rows]
        if tag:
            out = [row for row in out if tag in row["tags"]]
        return out

    def get(self, slug: str) -> dict | None:
        """The full skill: frontmatter, body, files, preflight, and the index row."""
        from . import preflight

        resolved = self._resolve(slug)
        if resolved is None:
            return None
        path, source = resolved
        try:
            text = path.read_text(encoding="utf-8")
            front, _ = schema.parse(text, path=str(path))
        except (OSError, UnicodeDecodeError, SkillError) as exc:
            return {
                "slug": slug,
                "path": str(path),
                "source": source,
                "error": str(exc),
                "frontmatter": {},
                "body": "",
                "files": [],
                "enabled": False,
                "preflight": {"ok": False, "missing": {}},
            }
        index = self._index_row(slug)
        check = preflight.check(front)
        return {
            "slug": slug,
            "path": str(path),
            "source": index.get("source", source),
            "shadowed": bool(index.get("source") == "local" and self._path(slug, "builtin").is_file()),
            "version": index.get("version", front.version),
            "sha": schema.sha_of(text),
            "enabled": bool(index.get("enabled", True)),
            "tags": list(front.tags),
            "frontmatter": front.as_dict(),
            "body": schema.body_of(front, text),
            "files": self._files(path.parent),
            "preflight": check.as_dict(),
            "preflight_reason": check.reason(),
            "updated_at": index.get("updated_at", 0),
        }

    def _index_row(self, slug: str) -> dict:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {_INDEX_COLUMNS} FROM skills WHERE slug = :slug", {"slug": slug}
            ).fetchone()
        return _row(row) if row is not None else {}

    def body(self, slug: str) -> str:
        """The procedure text, or ``""`` when the skill is missing/unreadable."""
        doc = self.get(slug)
        return str(doc.get("body") or "") if doc else ""

    def _files(self, directory: Path) -> list[dict]:
        """Reference files beside SKILL.md, with sizes. Never recursive past one level."""
        out: list[dict] = []
        try:
            for child in sorted(directory.iterdir()):
                if child.name == SKILL_FILE or child.name.startswith("."):
                    continue
                if child.is_file():
                    out.append(
                        {
                            "name": child.name,
                            "bytes": child.stat().st_size,
                            "readable": child.stat().st_size <= MAX_FILE_BYTES,
                        }
                    )
                elif child.is_dir() and child.name in ("scripts", "references", "assets"):
                    for nested in sorted(child.iterdir()):
                        if nested.is_file():
                            out.append(
                                {
                                    "name": f"{child.name}/{nested.name}",
                                    "bytes": nested.stat().st_size,
                                    "readable": nested.stat().st_size <= MAX_FILE_BYTES,
                                }
                            )
        except OSError:
            log.debug("could not list files for %s", directory, exc_info=True)
        return out

    def read_file(self, slug: str, relpath: str) -> dict:
        """Read one bundled file. Path traversal is refused, not sanitised."""
        resolved = self._resolve(slug)
        if resolved is None:
            raise SkillError(f"no such skill: {slug}")
        path, _source = resolved
        base = path.parent.resolve()
        target = (base / str(relpath or "")).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            raise SkillError("path escapes the skill directory", path=str(target)) from None
        if not target.is_file():
            raise SkillError(f"no such file in skill '{slug}': {relpath}", path=str(target))
        if target.stat().st_size > MAX_FILE_BYTES:
            raise SkillError(
                f"file is larger than {MAX_FILE_BYTES} bytes", path=str(target)
            )
        return {
            "slug": slug,
            "path": str(target.relative_to(base)),
            "text": target.read_text(encoding="utf-8", errors="replace"),
            "bytes": target.stat().st_size,
        }

    def catalogue(self) -> list[dict]:
        """Enabled + discoverable skills, in slug order, for the level-0 prompt block."""
        return [
            row
            for row in self.list(enabled=True)
            if bool((row.get("frontmatter") or {}).get("discoverable", True))
        ]

    # --------------------------------------------------------------------- writing --

    def create(
        self,
        slug: str,
        text: str,
        *,
        author: str = "agent",
        note: str = "",
        owner: str = "",
    ) -> dict:
        """Create a user skill. Refuses to overwrite an existing one (use ``update``)."""
        slug = schema.validate_slug(slug)
        front, body = schema.parse(text, path=f"{slug}/{SKILL_FILE}")
        target = self._path(slug, "local")
        if target.exists():
            raise SkillError(f"skill '{slug}' already exists; use update", path=str(target))
        self._write(slug, front, body, note=note, author=author, owner=owner)
        return self.get(slug) or {}

    def update(
        self,
        slug: str,
        text: str | None = None,
        *,
        body: str | None = None,
        note: str = "",
        author: str = "agent",
        fork: bool = False,
    ) -> dict:
        """Write a new version.

        ``text`` replaces the whole document; ``body`` replaces only the procedure and
        keeps the existing frontmatter (the common edit). A builtin is read-only: the
        caller must pass ``fork=True`` to copy it into the user root first.
        """
        slug = schema.validate_slug(slug)
        resolved = self._resolve(slug)
        if resolved is None:
            raise SkillError(f"no such skill: {slug}")
        path, source = resolved
        existing_text = path.read_text(encoding="utf-8")

        if source == "builtin" and not fork:
            raise SkillError(
                f"'{slug}' is a builtin and is read-only; pass fork=true to edit a copy "
                "in your own skills root"
            )
        if source == "builtin" and fork:
            front, existing_body = schema.parse(existing_text, path=str(path))
            self._write(slug, front, existing_body, note="forked from builtin", author=author)
            path = self._path(slug, "local")
            existing_text = path.read_text(encoding="utf-8")

        if text is not None:
            new_text = text
            front, body = schema.parse(new_text, path=f"{slug}/{SKILL_FILE}")
        else:
            front, existing_body = schema.parse(existing_text, path=str(path))
            body = existing_body if body is None else body
        # Apply the cap to BOTH branches. `update(text=...)` used to bypass it, write an
        # oversized file, and only fail later when activation silently truncated the body.
        if len(body) > schema.MAX_BODY_CHARS:
            raise SkillError(f"body is {len(body)} chars; the cap is {schema.MAX_BODY_CHARS}")
        self._write(slug, front, body, note=note, author=author)
        return self.get(slug) or {}

    def _write(
        self,
        slug: str,
        front: SkillFrontmatter,
        body: str,
        *,
        note: str,
        author: str,
        owner: str = "",
    ) -> str:
        directory = self.user_dir / slug
        directory.mkdir(parents=True, exist_ok=True)
        text = schema.render(front, body)
        target = directory / SKILL_FILE
        io_utils.atomic_write_text(target, text)
        # Upsert BEFORE the snapshot: skill_versions has a FK to skills(slug), so the
        # parent row must exist first. Both follow the write, because the file is truth.
        self._upsert(front, text, target, "local", slug)
        self._snapshot(slug, text, note=note, author=author)
        if owner:
            with self._conn() as conn:
                conn.execute(
                    "UPDATE skills SET owner_user = :owner WHERE slug = :slug",
                    {"owner": owner, "slug": slug},
                )
        return slug

    def _snapshot(self, slug: str, text: str, *, note: str, author: str) -> int:
        """Append a version row for the content being written. Returns the version."""
        sha = schema.sha_of(text)
        now = time.time()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM skill_versions WHERE slug = :slug",
                {"slug": slug},
            ).fetchone()
            version = int(row["v"]) + 1
            conn.execute(
                "INSERT INTO skill_versions "
                "(id, slug, version, body, sha, change_note, author, created_at) "
                "VALUES (:id, :slug, :version, :body, :sha, :note, :author, :now)",
                {
                    "id": f"{slug}:{version}",
                    "slug": slug,
                    "version": version,
                    "body": text,
                    "sha": sha,
                    "note": note,
                    "author": author,
                    "now": now,
                },
            )
        return version

    def versions(self, slug: str) -> list[dict]:
        """Version history, newest first (never includes the body — list views are cheap)."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT version, sha, change_note, author, created_at "
                "FROM skill_versions WHERE slug = :slug ORDER BY version DESC",
                {"slug": slug},
            ).fetchall()
        return [
            {
                "version": row["version"],
                "sha": row["sha"],
                "change_note": row["change_note"],
                "author": row["author"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def version_body(self, slug: str, version: int) -> str:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT body FROM skill_versions WHERE slug = :slug AND version = :version",
                {"slug": slug, "version": int(version)},
            ).fetchone()
        if row is None:
            raise SkillError(f"'{slug}' has no version {version}")
        return str(row["body"])

    def rollback(self, slug: str, version: int, *, note: str = "", author: str = "agent") -> dict:
        """Write an old version back as the *new* current version (history is append-only)."""
        text = self.version_body(slug, version)
        front, body = schema.parse(text, path=f"{slug}/{SKILL_FILE}")
        self._write(slug, front, body, note=note or f"rollback to v{version}", author=author)
        return self.get(slug) or {}

    def set_enabled(self, slug: str, enabled: bool) -> dict:
        """Toggle a skill. Works for a builtin too (the override lives in the index)."""
        if self._resolve(slug) is None and self._index_row(slug) == {}:
            raise SkillError(f"no such skill: {slug}")
        with self._conn() as conn:
            conn.execute(
                "UPDATE skills SET enabled = :enabled, updated_at = :now WHERE slug = :slug",
                {"enabled": 1 if enabled else 0, "now": time.time(), "slug": slug},
            )
        return self.get(slug) or {}

    def delete(self, slug: str) -> dict:
        """Remove a user skill by *moving* it to ``.trash`` — recoverable, never unlinked."""
        resolved = self._resolve(slug)
        if resolved is None:
            raise SkillError(f"no such skill: {slug}")
        path, source = resolved
        if source == "builtin":
            raise SkillError(
                f"'{slug}' is a builtin; disable it instead (the package is read-only)"
            )
        trash = self.user_dir / TRASH_DIR
        trash.mkdir(parents=True, exist_ok=True)
        target = trash / f"{slug}-{int(time.time())}"
        shutil.move(str(path.parent), str(target))
        with self._conn() as conn:
            # Tombstone, not DELETE: the FK cascade would take the version history with it.
            conn.execute(
                "UPDATE skills SET enabled = 0, deleted_at = :now, updated_at = :now "
                "WHERE slug = :slug",
                {"slug": slug, "now": time.time()},
            )
        return {"deleted": slug, "moved_to": str(target)}

    def fingerprint(self) -> tuple[int, float]:
        """Change detector for caches that depend on the skill set (count, max updated)."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), 0) AS ts FROM skills"
            ).fetchone()
        return int(row["n"]), float(row["ts"])

    def block(self, max_chars: int = 1200) -> str:
        """The level-0 catalogue block for the system prompt (see ``render``)."""
        from .render import level0_block

        return level0_block(self.catalogue(), max_chars=max_chars)


def _row(row: Any) -> dict:
    """Index row → JSON-safe dict."""
    def _json(value: Any, fallback: Any) -> Any:
        try:
            return json.loads(value) if value else fallback
        except (TypeError, ValueError):
            return fallback

    return {
        "slug": row["slug"],
        "name": row["name"],
        "description": row["description"],
        "version": row["version"],
        "sha": row["sha"],
        "path": row["path"],
        "source": row["source"],
        "tags": _json(row["tags"], []),
        "frontmatter": _json(row["frontmatter"], {}),
        "enabled": bool(row["enabled"]),
        "owner_user": row["owner_user"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_seen_at": row["last_seen_at"],
    }


_STORE: SkillStore | None = None


def skill_store() -> SkillStore:
    """Process-wide store. Tests patch this factory, never the instance."""
    global _STORE
    if _STORE is None:
        _STORE = SkillStore()
    return _STORE


def reset_store() -> None:
    """Drop the singleton (tests, and after a root change)."""
    global _STORE
    _STORE = None


__all__ = [
    "BUILTIN_ROOT",
    "DEFAULT_USER_ROOT",
    "ENV_ROOT",
    "SKILL_FILE",
    "SkillStore",
    "reset_store",
    "skill_store",
    "user_root",
]
