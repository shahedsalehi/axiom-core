"""The ``SKILL.md`` contract: a dependency-free frontmatter parser and validator.

Why not YAML: the repo has no YAML dependency, and adding one for a 20-line header would
be a supply-chain decision made to save an afternoon. The subset here is deliberately
small and *strict* — an unknown construct raises with the line number rather than being
silently misread, because a skill whose ``allowed-tools`` was dropped by a parser bug is
a skill that can call anything.

The file looks like this::

    ---
    name: triage-morning-brief
    description: Diagnose a failed or empty morning brief and propose a concrete fix.
    version: 1
    tags: [ops, diagnostics]
    discoverable: true
    allowed-tools: [report_status, list_runs, diagnose_run, rerun_session]
    requires:
      env: [FINNHUB_API_KEY]
      python: [pandas]
    ---
    # Procedure
    ...

Supported scalars: quoted or bare strings, integers, booleans, and inline lists
(``[a, b]``). Supported structure: one level of nesting (``requires:`` then indented
``env:``/``python:``/``paths:``). That is exactly what the contract needs; anything else is
an error, not a silent no-op.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

#: Slugs are also directory names, so the same rule as plugin slugs: lower-case,
#: hyphen/underscore, no path separators.
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
#: A skill body is prompt text. 12k chars is generous for a procedure and small enough
#: that activating three of them cannot swallow a context window.
MAX_BODY_CHARS = 12_000
#: A description is always in the level-0 catalogue, so it is capped hard.
MAX_DESCRIPTION_CHARS = 500
#: Nested blocks the contract understands. A typo here is a validation error.
REQUIREMENT_KEYS = ("env", "python", "paths")
MODELS = ("main", "quick")


class SkillError(ValueError):
    """A malformed skill. Always names the file and, where possible, the line."""

    def __init__(self, message: str, *, path: str = "", line: int = 0) -> None:
        where = ""
        if path:
            where = f"{path}:{line}: " if line else f"{path}: "
        super().__init__(where + message)
        self.path = path
        self.line = line


@dataclass(frozen=True)
class SkillFrontmatter:
    """The machine-readable half of a skill."""

    name: str
    description: str
    version: int = 1
    tags: tuple[str, ...] = ()
    discoverable: bool = True
    allowed_tools: tuple[str, ...] = ()
    references: tuple[str, ...] = ()
    model: str = "main"
    requires: dict[str, tuple[str, ...]] = field(default_factory=dict)
    schedule: str = ""
    deliver: tuple[str, ...] = ()
    #: Anything the parser did not recognise, preserved so a newer skill does not lose
    #: data when an older Axiom rewrites it.
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe projection (the API and the index store this)."""
        return {
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "tags": list(self.tags),
            "discoverable": self.discoverable,
            "allowed_tools": list(self.allowed_tools),
            "references": list(self.references),
            "model": self.model,
            "requires": {k: list(v) for k, v in self.requires.items()},
            "schedule": self.schedule,
            "deliver": list(self.deliver),
            "extra": dict(self.extra),
        }

    def requirements(self) -> dict[str, tuple[str, ...]]:
        """Every declared requirement, with the known groups always present."""
        return {key: tuple(self.requires.get(key, ())) for key in REQUIREMENT_KEYS}


_KNOWN_KEYS = {
    "name",
    "description",
    "version",
    "tags",
    "discoverable",
    "allowed-tools",
    "references",
    "model",
    "requires",
    "schedule",
    "deliver",
    "slug",
}


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _split_inline_list(raw: str, *, path: str, line: int) -> tuple[str, ...]:
    inner = raw.strip()
    if not (inner.startswith("[") and inner.endswith("]")):
        raise SkillError(f"expected an inline list like [a, b], got {raw!r}", path=path, line=line)
    body = inner[1:-1].strip()
    if not body:
        return ()
    return tuple(_unquote(part) for part in body.split(",") if part.strip())


def _scalar(raw: str, *, path: str, line: int) -> Any:
    """One value: list, bool, int, or string."""
    text = raw.strip()
    if not text:
        return ""
    if text.startswith("["):
        return _split_inline_list(text, path=path, line=line)
    low = text.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return _unquote(text)


def split_frontmatter(text: str, *, path: str = "") -> tuple[list[tuple[int, str]], str]:
    """Return ``([(line_no, raw)], body)`` for a document with a ``---`` header."""
    if not text.startswith("---"):
        raise SkillError("missing frontmatter: the file must start with '---'", path=path, line=1)
    lines = text.splitlines()
    end = 0
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if not end:
        raise SkillError("unterminated frontmatter: no closing '---'", path=path, line=1)
    header = [(i + 1, lines[i]) for i in range(1, end)]
    body = "\n".join(lines[end + 1:]).lstrip("\n")
    return header, body


def parse(text: str, *, path: str = "") -> tuple[SkillFrontmatter, str]:
    """Parse and validate a ``SKILL.md``. Raises :class:`SkillError`."""
    header, body = split_frontmatter(text, path=path)
    raw: dict[str, Any] = {}
    nested_key: str | None = None

    for line_no, line in header:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        key, sep, value = stripped.partition(":")
        if not sep:
            raise SkillError(f"expected 'key: value', got {stripped!r}", path=path, line=line_no)
        key = key.strip()
        if indent == 0:
            nested_key = None
            if value.strip():
                raw[key] = _scalar(value, path=path, line=line_no)
            else:
                raw[key] = {}
                nested_key = key
        else:
            if nested_key is None:
                raise SkillError(
                    f"indented key {key!r} has no parent block", path=path, line=line_no
                )
            if nested_key != "requires":
                raise SkillError(
                    f"only 'requires' may contain an indented block, not {nested_key!r}",
                    path=path,
                    line=line_no,
                )
            if key not in REQUIREMENT_KEYS:
                raise SkillError(
                    f"unknown requirement {key!r}; expected one of {', '.join(REQUIREMENT_KEYS)}",
                    path=path,
                    line=line_no,
                )
            raw[nested_key][key] = _scalar(value, path=path, line=line_no)

    return _validate(raw, body, path=path), body


def _as_str_list(value: Any, *, key: str, path: str) -> tuple[str, ...]:
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, tuple):
        return tuple(str(v) for v in value)
    raise SkillError(f"{key} must be a list of strings", path=path)


def _validate(raw: dict[str, Any], body: str, *, path: str) -> SkillFrontmatter:
    name = str(raw.get("name") or "").strip()
    description = str(raw.get("description") or "").strip()
    if not name:
        raise SkillError("'name' is required", path=path)
    if not description:
        raise SkillError("'description' is required", path=path)
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise SkillError(
            f"'description' is {len(description)} chars; the cap is {MAX_DESCRIPTION_CHARS}",
            path=path,
        )

    version = raw.get("version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise SkillError("'version' must be an integer >= 1", path=path)

    model = str(raw.get("model") or "main").strip().lower()
    if model not in MODELS:
        raise SkillError(f"'model' must be one of {', '.join(MODELS)}", path=path)

    discoverable = raw.get("discoverable", True)
    if not isinstance(discoverable, bool):
        raise SkillError("'discoverable' must be true or false", path=path)

    allowed = _as_str_list(raw.get("allowed-tools"), key="allowed-tools", path=path)
    if any(not re.fullmatch(r"[a-z0-9_]+", tool) for tool in allowed):
        raise SkillError("'allowed-tools' entries must be tool names (lower_snake)", path=path)
    if len(set(allowed)) != len(allowed):
        raise SkillError("'allowed-tools' contains a duplicate", path=path)

    requires: dict[str, tuple[str, ...]] = {}
    raw_requires = raw.get("requires") or {}
    if not isinstance(raw_requires, dict):
        raise SkillError("'requires' must be a block with env/python/paths", path=path)
    for key, value in raw_requires.items():
        if key not in REQUIREMENT_KEYS:
            raise SkillError(f"unknown requirement {key!r}", path=path)
        requires[key] = _as_str_list(value, key=key, path=path)

    extra = {k: v for k, v in raw.items() if k not in _KNOWN_KEYS}

    return SkillFrontmatter(
        name=name,
        description=description,
        version=version,
        tags=_as_str_list(raw.get("tags"), key="tags", path=path),
        discoverable=discoverable,
        allowed_tools=allowed,
        references=_as_str_list(raw.get("references"), key="references", path=path),
        model=model,
        requires=requires,
        schedule=str(raw.get("schedule") or "").strip(),
        deliver=_as_str_list(raw.get("deliver"), key="deliver", path=path),
        extra=extra,
    )


def validate_slug(slug: str) -> str:
    clean = str(slug or "").strip()
    if not SLUG_RE.match(clean):
        raise SkillError(
            "slug must be lower-case letters, digits, '-' or '_' (max 64), e.g. "
            "'triage-morning-brief'"
        )
    return clean


def body_of(front: SkillFrontmatter, text: str) -> str:
    """The procedure text, capped and normalised."""
    _, body = split_frontmatter(text)
    out = body.strip()
    if len(out) > MAX_BODY_CHARS:
        out = out[:MAX_BODY_CHARS] + "\n\n…[skill body truncated]"
    return out


def render(front: SkillFrontmatter, body: str) -> str:
    """Serialise back to ``SKILL.md`` text (used by create/update and rollback).

    Round-trips the fields the parser understands, in a stable order, so a diff after a
    no-op edit is empty. Unknown keys are written after the known ones.
    """
    lines = ["---", f"name: {front.name}", f"description: {front.description}"]
    lines.append(f"version: {front.version}")
    lines.append(f"model: {front.model}")
    lines.append(f"discoverable: {'true' if front.discoverable else 'false'}")
    if front.tags:
        lines.append("tags: [" + ", ".join(front.tags) + "]")
    if front.allowed_tools:
        lines.append("allowed-tools: [" + ", ".join(front.allowed_tools) + "]")
    if front.references:
        lines.append("references: [" + ", ".join(front.references) + "]")
    if front.schedule:
        lines.append(f'schedule: "{front.schedule}"')
    if front.deliver:
        lines.append("deliver: [" + ", ".join(front.deliver) + "]")
    if front.requires:
        lines.append("requires:")
        for key in REQUIREMENT_KEYS:
            values = front.requires.get(key)
            if values:
                lines.append(f"  {key}: [" + ", ".join(values) + "]")
    for key, value in front.extra.items():
        lines.append(f"{key}: {value}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + body.strip() + "\n"


def sha_of(text: str) -> str:
    """Stable content hash, short enough to store in a column and read in a diff."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def set_hash(slugs: list[str] | tuple[str, ...]) -> str:
    """A stable identity for an active skill *set* (empty set → ``""``).

    Order-independent, so activating A then B is the same provenance as B then A. Stamped
    on the session next to ``prompt_bundle`` so a report can be traced to the procedures
    that were in force.
    """
    clean = sorted({str(slug).strip() for slug in slugs if str(slug).strip()})
    return sha_of("\n".join(clean)) if clean else ""


__all__ = [
    "MAX_BODY_CHARS",
    "MAX_DESCRIPTION_CHARS",
    "MODELS",
    "REQUIREMENT_KEYS",
    "SLUG_RE",
    "SkillError",
    "SkillFrontmatter",
    "body_of",
    "parse",
    "render",
    "sha_of",
    "set_hash",
    "split_frontmatter",
    "validate_slug",
]
