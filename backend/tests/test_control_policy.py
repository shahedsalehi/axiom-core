"""The self-configuration ladder and approval mode.

These are pure predicates plus one round-trip, and they decide what the agent can change
about the instance — so they are tested as a matrix, not as prose.
"""

from __future__ import annotations

import pytest

from app.agent.config import AgentConfig
from app.capabilities.policy import (
    APPROVAL_MODES,
    SELF_CONFIG_LEVELS,
    approval_required,
    level_allows,
)


@pytest.mark.parametrize(
    ("level", "need", "allowed"),
    [
        ("off", "skills", False),
        ("off", "jobs", False),
        ("off", "code", False),
        ("skills", "skills", True),
        ("skills", "jobs", False),
        ("skills", "code", False),
        ("jobs", "skills", True),   # ordered ladder: jobs implies skills
        ("jobs", "jobs", True),
        ("jobs", "code", False),
        ("code", "skills", True),
        ("code", "jobs", True),
        ("code", "code", True),
    ],
)
def test_the_ladder_is_ordered(level, need, allowed):
    assert level_allows(level, need) is allowed


@pytest.mark.parametrize("level", ["", "banana", None])
def test_an_unknown_level_allows_nothing(level):
    assert level_allows(level, "skills") is False


@pytest.mark.parametrize(
    ("mode", "need", "required"),
    [
        ("code", "skills", False),
        ("code", "jobs", False),
        ("code", "code", True),
        ("all", "skills", True),
        ("all", "jobs", True),
        ("none", "skills", False),
        ("none", "code", False),
    ],
)
def test_the_approval_mode(mode, need, required):
    assert approval_required(mode, need) is required


def test_the_shipped_defaults_are_jobs_and_code_only():
    """The 2026-10-20 decision: skills and jobs apply, code waits."""
    cfg = AgentConfig()
    assert cfg.self_config() == "jobs"
    assert cfg.self_config_approval() == "code"
    assert approval_required(cfg.self_config_approval(), "skills") is False
    assert approval_required(cfg.self_config_approval(), "code") is True


def test_an_invalid_stored_level_is_clamped_not_trusted():
    cfg = AgentConfig()
    cfg.update({"self_config": "root", "self_config_approval": "maybe"})
    assert cfg.self_config() in SELF_CONFIG_LEVELS
    assert cfg.self_config_approval() in APPROVAL_MODES


def test_both_keys_survive_an_unrelated_save():
    """The bug this guards: `update()` rebuilds the dict and drops unlisted keys."""
    cfg = AgentConfig()
    cfg.update({"self_config": "code", "self_config_approval": "all"})
    cfg.update({"temperature": 0.2})
    cfg.update({"max_rounds": 20})
    fresh = AgentConfig()
    assert fresh.self_config() == "code"
    assert fresh.self_config_approval() == "all"


def test_public_exposes_them_for_the_settings_page():
    cfg = AgentConfig()
    cfg.update({"self_config": "skills", "self_config_approval": "all"})
    public = cfg.public()
    assert public["self_config"] == "skills"
    assert public["self_config_approval"] == "all"
