"""Skills: discoverable procedures (``SKILL.md``) with progressive disclosure.

The library is intentionally narrow. A skill is **text plus optional reference files** —
it cannot execute anything, and activating one cannot widen the tool set. That is what
makes it safe for an agent to author its own procedures (P3 ``skill_create``) while plugin
code still needs approval.

Layout:

``schema.py``     the ``SKILL.md`` contract: parse, validate, render
``store.py``      two roots (builtin read-only, user writable) + the SQLite index
``preflight.py``  requirement declarations checked before activation
``render.py``     the budgeted level-0 prompt block
"""

from .preflight import Preflight, check as preflight_check
from .schema import (
    MAX_BODY_CHARS,
    SkillError,
    SkillFrontmatter,
    parse as parse_skill,
    render as render_skill,
    validate_slug,
)
from .store import SkillStore, reset_store, skill_store, user_root

__all__ = [
    "MAX_BODY_CHARS",
    "Preflight",
    "SkillError",
    "SkillFrontmatter",
    "SkillStore",
    "parse_skill",
    "preflight_check",
    "render_skill",
    "reset_store",
    "skill_store",
    "user_root",
    "validate_slug",
]
