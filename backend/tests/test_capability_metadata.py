"""The metadata table is the single source of tool policy — prove it still is.

These are *equivalence* tests as much as unit tests: they pin the derived lists against
the hand-maintained ones they replaced, so "the refactor changed nothing" is checked
rather than asserted. Two of the old lists had already drifted (``tool_calls`` /
``market_context`` are not tools; ``basket`` / ``screen`` were renamed), and those
specific drifts are pinned too.
"""

from __future__ import annotations

import pytest

from app.agent.tools import TOOLS
from app.capabilities.metadata import CAPABILITIES, DEFAULT_CAPABILITY, metadata_for
from app.capabilities.policy import (
    APPROVAL_MODES,
    SELF_CONFIG_LEVELS,
    expensive_tools,
    mutating_tools,
    never_skip_duplicates,
    self_config_tools,
)

KNOWN_CATEGORIES = {
    "research",
    "options",
    "broker",
    "knowledge",
    "news",
    "journal",
    "experiments",
    "econ",
    "reports",
    "control",
    "skills",
}


def test_every_registry_tool_has_metadata_and_nothing_else():
    names = {t["name"] for t in TOOLS}
    assert set(CAPABILITIES) == names
    # 55 core + 4 skill + 3 diagnostics (P1) + 15 control (P3) + 3 plugin authoring (P4)
    # + 1 economy report launcher, + 1 technical snapshot.
    assert len(TOOLS) == 99


def test_mutating_set_matches_the_list_it_replaced():
    """`axiom_mcp.curation.MUTATING` is now derived from the metadata table.

    It used to be the five state-changing *market* tools. P3 added the control-plane writes
    (skills, jobs, settings), so the set is larger — and the five that made the old list are
    still exactly the ones that trade or write memory.
    """
    from axiom_mcp.curation import MUTATING

    old_market_set = {
        "alpaca_place_order",
        "alpaca_close_position",
        "alpaca_execute_ideas",
        "remember",
        "option_snapshot",
    }
    assert old_market_set <= mutating_tools()
    assert mutating_tools() == MUTATING
    # The self-configuration writes are mutating too, which is what keeps them out of MCP
    # and out of a restricted job's tool set.
    assert {"skill_create", "job_create", "config_set"} <= mutating_tools()


def test_never_skip_is_the_valid_list_plus_the_poll_tool():
    """The old literal named two tools that do not exist; both are gone.

    `report_status` is *added* deliberately: it is a poll, so skipping a repeat would
    answer "is the brief done?" with a stale excerpt — the same failure shape as the
    duplicate-guard loop this repo already fixed once.
    """
    never_skip = never_skip_duplicates()
    assert {"available_symbols", "strategy_catalog", "journal_stats", "experiments"} <= never_skip
    assert "report_status" in never_skip
    assert "tool_calls" not in never_skip
    assert "market_context" not in never_skip
    # Every name it claims is a real tool, which the old list could not say.
    assert never_skip <= {t["name"] for t in TOOLS}


def test_every_category_is_one_we_know_about():
    unknown = {name: meta.category for name, meta in CAPABILITIES.items()
               if meta.category not in KNOWN_CATEGORIES}
    assert unknown == {}


def test_expensive_tools_are_the_ones_with_a_long_timeout():
    expensive = expensive_tools()
    assert {"backtest", "monte_carlo", "options_backtest", "fork_and_run_scenario"} <= expensive
    # Research/econ/options work is CPU-bound and can genuinely take minutes. Broker
    # calls are also "expensive" (a failed fill is expensive) but are network-bound and
    # must fail fast, so they are excluded from the timeout expectation.
    for name in expensive:
        meta = CAPABILITIES[name]
        if meta.category == "broker":
            continue
        assert meta.timeout_s >= 600, f"{name} is 'expensive' but times out early"


def test_gate_thresholds_are_the_ones_the_old_code_hardcoded():
    """Value-for-value, so a later edit to the table cannot silently raise a gate."""
    expected = {
        "monte_carlo": (("n_sims", 400),),
        "parameter_sweep": (("values", 8),),
        "portfolio_backtest": (("symbols", 4),),
        "walk_forward": (("n_windows", 6),),
        "market_screen": (("symbols", 6), ("universe", 6)),
        "diversified_basket": (("symbols", 6), ("universe", 6)),
    }
    for name, gate in expected.items():
        assert CAPABILITIES[name].gate == gate, name


def test_unknown_names_get_the_conservative_default():
    meta = metadata_for("some_plugin_tool_we_never_saw")
    assert meta is DEFAULT_CAPABILITY
    assert meta.mutates is True
    assert meta.category == "plugin"


def test_default_has_no_policy_side_effects():
    """The default must not claim to be self-config or never-skip."""
    assert DEFAULT_CAPABILITY.self_config is False
    assert DEFAULT_CAPABILITY.never_skip_dup is False


def test_a_mutating_tool_cannot_be_added_without_a_row():
    """The invariant: registry and metadata move together.

    Written as a guard on the *registry* rather than on `mutating_tools()` because the
    failure it prevents is "someone appended a tool and forgot the metadata", which is
    invisible at runtime (the default is safe, but the catalogue lies about the tool).
    """
    names = {t["name"] for t in TOOLS}
    missing = names - set(CAPABILITIES)
    assert not missing, f"tools added without metadata: {sorted(missing)}"


def test_policy_vocabularies_are_ordered():
    assert SELF_CONFIG_LEVELS == ("off", "skills", "jobs", "code")
    assert APPROVAL_MODES == ("code", "all", "none")


def test_no_core_tool_is_marked_self_config_yet():
    """P3 added the control tools; every write must be behind the ladder.

    The read-only ones must NOT be, or `self_config: off` would hide the tools the agent
    needs to explain why it cannot change anything.
    """
    self_config = self_config_tools()
    assert "skill_create" in self_config
    assert "job_create" in self_config
    assert "config_set" in self_config
    assert "self_describe" not in self_config
    assert "job_list" not in self_config


@pytest.mark.parametrize("name", ["alpaca_place_order", "alpaca_close_position",
                                  "alpaca_execute_ideas", "remember", "option_snapshot"])
def test_each_mutating_tool_is_flagged_and_not_never_skip(name):
    meta = CAPABILITIES[name]
    assert meta.mutates is True
    assert meta.never_skip_dup is False
