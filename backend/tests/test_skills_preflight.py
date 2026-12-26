"""Preflight: the difference between "it did not work" and "it needs FINNHUB_API_KEY".

A skill declares what it needs; the check must be honest in both directions — not
blocking on a requirement that is met, and naming each missing piece individually.
"""

from __future__ import annotations

import sys

from app.skills import preflight
from app.skills.schema import parse


def _front(requires_block: str):
    front, _ = parse(
        "---\nname: X\ndescription: Y\n"
        + (f"requires:\n{requires_block}" if requires_block else "")
        + "---\nbody\n"
    )
    return front


def test_no_requirements_is_ok():
    result = preflight.check(_front(""))
    assert result.ok is True
    assert result.as_dict() == {"ok": True, "missing": {}}
    assert result.reason() == ""


def test_a_missing_env_var_is_named(monkeypatch):
    monkeypatch.delenv("AXIOM_TEST_SKILL_KEY", raising=False)
    result = preflight.check(_front("  env: [AXIOM_TEST_SKILL_KEY]\n"))
    assert result.ok is False
    assert result.missing == {"env": ["AXIOM_TEST_SKILL_KEY"]}
    assert "AXIOM_TEST_SKILL_KEY" in result.reason()


def test_a_present_env_var_passes(monkeypatch):
    monkeypatch.setenv("AXIOM_TEST_SKILL_KEY", "secret")
    assert preflight.check(_front("  env: [AXIOM_TEST_SKILL_KEY]\n")).ok is True


def test_a_blank_env_var_counts_as_missing(monkeypatch):
    """A key set to "" is how a UI clears a field; it is not a configured key."""
    monkeypatch.setenv("AXIOM_TEST_SKILL_KEY", "   ")
    assert preflight.check(_front("  env: [AXIOM_TEST_SKILL_KEY]\n")).ok is False


def test_python_packages_are_checked_against_the_interpreter():
    assert preflight.check(_front("  python: [json, sys]\n")).ok is True
    assert preflight.check(_front("  python: [a_module_that_does_not_exist_xyz]\n")).ok is False


def test_paths_are_resolved_against_the_repo_root(tmp_path):
    # An absolute path exists...
    (tmp_path / "here").mkdir()
    assert preflight.check(_front(f"  paths: [{tmp_path.as_posix()}/here]\n")).ok is True
    # ...and a repo-relative one that does not exist is missing, named as written.
    result = preflight.check(_front("  paths: [does/not/exist]\n"))
    assert result.ok is False
    assert "does/not/exist" in result.missing["paths"]


def test_every_missing_requirement_is_reported_not_just_the_first(monkeypatch):
    monkeypatch.delenv("AXIOM_TEST_SKILL_KEY", raising=False)
    result = preflight.check(
        _front("  env: [AXIOM_TEST_SKILL_KEY]\n  python: [nope_xyz]\n  paths: [nope/nope]\n")
    )
    assert set(result.missing) == {"env", "python", "paths"}
    reason = result.reason()
    assert "env:" in reason and "python:" in reason and "paths:" in reason


def test_diagnostics_reports_the_interpreter_and_repo_root():
    info = preflight.diagnostics()
    assert info["repo_root"]
    assert isinstance(info["env_keys_present"], list)
    assert sys.version_info.major == 3
