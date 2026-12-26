"""The SKILL.md contract: parse, validate, render.

The parser is small on purpose, so the tests are the specification. The failure mode that
matters is a *silent* one — a parser that drops ``allowed-tools`` would produce a skill
that can call anything — so most of these assert that a malformed file raises.
"""

from __future__ import annotations

import pytest

from app.skills import schema
from app.skills.schema import SkillError, parse, render

VALID = """---
name: Demo
description: A demo procedure.
version: 2
tags: [a, b]
discoverable: true
allowed-tools: [backtest, walk_forward]
references: [playbook.md]
model: quick
schedule: "0 7 * * 1-5"
deliver: [activity]
requires:
  env: [FINNHUB_API_KEY]
  python: [pandas]
  paths: [data_cache/raw]
---
# Steps
1. Do the thing.
"""


def test_a_full_document_round_trips():
    front, body = parse(VALID)
    assert front.name == "Demo"
    assert front.description == "A demo procedure."
    assert front.version == 2
    assert front.tags == ("a", "b")
    assert front.allowed_tools == ("backtest", "walk_forward")
    assert front.references == ("playbook.md",)
    assert front.model == "quick"
    assert front.schedule == "0 7 * * 1-5"
    assert front.deliver == ("activity",)
    assert front.requires == {
        "env": ("FINNHUB_API_KEY",),
        "python": ("pandas",),
        "paths": ("data_cache/raw",),
    }
    assert "Do the thing" in body


def test_render_round_trips_and_is_stable():
    front, body = parse(VALID)
    text = render(front, body)
    again, body2 = parse(text)
    assert again == front
    assert body2 == body
    # A no-op re-render must produce identical text, or every edit shows a diff.
    assert render(again, body2) == text


def test_unknown_keys_are_preserved_not_dropped():
    front, _ = parse(VALID.replace("deliver:", "future-key: keepme\ndeliver:"))
    assert front.extra.get("future-key") == "keepme"


def test_requires_defaults_are_present_even_when_not_declared():
    front, _ = parse("---\nname: X\ndescription: Y\n---\nbody\n")
    assert front.requirements() == {"env": (), "python": (), "paths": ()}
    assert front.version == 1
    assert front.model == "main"
    assert front.discoverable is True


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("name: X\n", "missing frontmatter"),
        ("---\nname: X\n", "unterminated"),
        ("---\ndescription: Y\n---\n", "'name' is required"),
        ("---\nname: X\n---\n", "'description' is required"),
        ("---\nname: X\ndescription: Y\nversion: 0\n---\n", "version"),
        ("---\nname: X\ndescription: Y\nversion: two\n---\n", "version"),
        ("---\nname: X\ndescription: Y\nmodel: turbo\n---\n", "'model'"),
        ("---\nname: X\ndescription: Y\ndiscoverable: maybe\n---\n", "discoverable"),
        ("---\nname: X\ndescription: Y\nallowed-tools: [Backtest]\n---\n", "tool names"),
        ("---\nname: X\ndescription: Y\nallowed-tools: [a, a]\n---\n", "duplicate"),
        ("---\nname: X\ndescription: Y\nrequires:\n  cargo: [x]\n---\n", "unknown requirement"),
        ("---\nname: X\ndescription: Y\n  env: [A]\n---\n", "no parent block"),
        ("---\nname: X\ndescription: Y\nrequires:\n  env: 3\n---\n", "list of strings"),
    ],
)
def test_malformed_documents_raise_with_a_reason(text, needle):
    with pytest.raises(SkillError) as exc:
        parse(text)
    assert needle in str(exc.value)


def test_the_description_cap_is_enforced():
    long = "x" * (schema.MAX_DESCRIPTION_CHARS + 1)
    with pytest.raises(SkillError) as exc:
        parse(f"---\nname: X\ndescription: {long}\n---\n")
    assert "cap" in str(exc.value)


def test_scalars_are_coerced_predictably():
    front, _ = parse(
        "---\nname: X\ndescription: Y\n"
        "discoverable: false\nversion: 3\nfuture-int: 4\nfuture-bool: true\n"
        "future-str: 'quoted value'\n---\n"
    )
    assert front.discoverable is False
    assert front.version == 3
    assert front.extra["future-int"] == 4
    assert front.extra["future-bool"] is True
    assert front.extra["future-str"] == "quoted value"


def test_comments_and_blank_lines_are_ignored():
    front, _ = parse("---\n# a comment\nname: X\n\ndescription: Y\n---\nbody\n")
    assert front.name == "X"


def test_body_is_capped():
    body = "z" * (schema.MAX_BODY_CHARS + 500)
    front, _ = parse(f"---\nname: X\ndescription: Y\n---\n{body}")
    capped = schema.body_of(front, f"---\nname: X\ndescription: Y\n---\n{body}")
    assert len(capped) <= schema.MAX_BODY_CHARS + 40
    assert "truncated" in capped


@pytest.mark.parametrize(
    ("slug", "ok"),
    [("triage-morning-brief", True), ("a", True), ("A", False), ("-x", False),
     ("with space", False), ("../evil", False), ("", False)],
)
def test_slug_validation(slug, ok):
    try:
        schema.validate_slug(slug)
        got = True
    except SkillError:
        got = False
    assert got is ok


def test_set_hash_is_order_independent_and_empty_for_no_skills():
    assert schema.set_hash(["b", "a"]) == schema.set_hash(["a", "b"])
    assert schema.set_hash([]) == ""
    assert schema.set_hash(["a"]) != schema.set_hash(["a", "b"])


def test_the_shipped_skills_all_validate():
    """The three builtins are the format's reference implementation."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "app" / "skills" / "builtin"
    files = sorted(root.glob("*/SKILL.md"))
    assert len(files) == 3
    for path in files:
        front, body = parse(path.read_text(encoding="utf-8"), path=str(path))
        assert front.name and front.description
        assert body.strip()
        for tool in front.allowed_tools:
            assert re.match(r"^[a-z0-9_]+$", tool)
