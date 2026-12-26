"""Rendering a skill for the model: the catalogue block and the activation notice.

Level 0 is the only level every run pays for, so it is budgeted twice: a hard character
cap, and a per-description cap. A silent truncation is worse than no catalogue at all —
the model concludes the skill does not exist — so the block always says how many were
omitted and how to see them.

Descriptions are attacker-controlled text once a skill comes from a registry, so control
characters are stripped and whitespace collapsed before they reach a prompt.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

#: Hard cap on the level-0 block. ~300 tokens for the whole library; the 55 tool schemas
#: are already ~29 KB, and a skill catalogue must not undo the context-budget work.
DEFAULT_MAX_CHARS = 1200
#: One description may not dominate the block.
MAX_DESCRIPTION_CHARS = 200

_WS_RE = re.compile(r"\s+")
#: C0/C1 controls except tab/newline (which are collapsed anyway).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

HEADER = (
    "## SKILLS\n"
    "Procedures you can load on demand. Before a task that matches one, call "
    "`use_skill(slug)`; read a bundled file with `read_skill_file(slug, path)`."
)


def clean_text(text: Any, limit: int = MAX_DESCRIPTION_CHARS) -> str:
    """One-line, control-free, length-capped text for a prompt."""
    value = _CONTROL_RE.sub("", str(text or ""))
    value = _WS_RE.sub(" ", value).strip()
    if len(value) > limit:
        value = value[: limit - 1].rstrip() + "…"
    return value


def level0_block(
    rows: Iterable[dict], max_chars: int = DEFAULT_MAX_CHARS
) -> str:
    """``- slug: description`` for every discoverable, enabled skill.

    ``rows`` are index rows (``slug``, ``description``, plus an optional parsed
    ``frontmatter``). Rows that are disabled or marked ``discoverable: false`` are
    skipped here as well as upstream, so a caller cannot leak a hidden skill by passing
    the wrong list.
    """
    lines: list[str] = []
    for row in rows:
        if row.get("enabled") is False:
            continue
        front = row.get("frontmatter") or {}
        if front.get("discoverable") is False:
            continue
        slug = str(row.get("slug") or "").strip()
        if not slug:
            continue
        description = clean_text(row.get("description"))
        lines.append(f"- {slug}: {description}" if description else f"- {slug}")
    if not lines:
        return ""

    budget = max(0, int(max_chars))
    # Header + the "N more" line are part of the budget; reserve room for the tail.
    tail = "- …{n} more (call `list_skills` to see them all)"
    reserve = len(tail.format(n=99)) + 1
    out = HEADER
    shown = 0
    for line in lines:
        allowance = budget - reserve if shown < len(lines) - 1 else budget
        if len(out) + 1 + len(line) > allowance:
            break
        out += "\n" + line
        shown += 1
    omitted = len(lines) - shown
    if omitted <= 0:
        return out
    suffix = "\n" + tail.format(n=omitted)
    if len(out) + len(suffix) > budget:
        # Not even room for the omission note: keep the header plus what fits and say
        # nothing false. The note is a courtesy, not a contract.
        return out
    return out + suffix


def activation_block(slug: str, body: str, allowed_tools: list[str] | None = None) -> str:
    """What the model is told when it activates a procedure."""
    parts = [f"## ACTIVE SKILL: {slug}", body.strip()]
    if allowed_tools:
        parts.append(
            "While this skill is active, the available tools are narrowed to: "
            + ", ".join(allowed_tools)
            + ". If you need one that is not listed, say so instead of inventing a result."
        )
    return "\n\n".join(part for part in parts if part)


__all__ = [
    "DEFAULT_MAX_CHARS",
    "HEADER",
    "MAX_DESCRIPTION_CHARS",
    "activation_block",
    "clean_text",
    "level0_block",
]
