"""Gate policy: the data-driven replacement for `runner._hitl_gate`.

The old implementation was a chain of `if name == …` branches with two that could never
fire, because they named tools that no longer exist. These tests pin both halves: the
thresholds behave exactly as before for the tools that worked, and the two dead branches
are now live under the tools' real names.
"""

from __future__ import annotations

import pytest

from app.capabilities import policy


def test_disabled_never_gates():
    assert policy.gate_reason("monte_carlo", {"n_sims": 100_000}, enabled=False) == ""


def test_cheap_tools_are_never_gated():
    assert policy.gate_reason("available_symbols", {}) == ""
    assert policy.gate_reason("report_status", {"session_id": "x"}) == ""


@pytest.mark.parametrize(
    ("tool", "args", "expected_substring"),
    [
        ("monte_carlo", {"n_sims": 400}, "400 sims"),
        ("parameter_sweep", {"values": [0.1] * 8}, "8 values"),
        ("portfolio_backtest", {"symbols": ["A", "B", "C", "D"]}, "4 symbols"),
        ("walk_forward", {"n_windows": 6}, "6 windows"),
    ],
)
def test_threshold_is_inclusive_and_the_reason_is_human(tool, args, expected_substring):
    reason = policy.gate_reason(tool, args)
    assert expected_substring in reason


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("monte_carlo", {"n_sims": 399}),
        ("parameter_sweep", {"values": [0.1] * 7}),
        ("portfolio_backtest", {"symbols": ["A", "B", "C"]}),
        ("walk_forward", {"n_windows": 5}),
    ],
)
def test_just_under_the_threshold_is_not_gated(tool, args):
    assert policy.gate_reason(tool, args) == ""


@pytest.mark.parametrize("tool", ["market_screen", "diversified_basket"])
def test_the_previously_dead_gate_now_fires(tool):
    """Regression: the old chain gated `basket`/`screen`, neither of which is a tool.

    A six-symbol universe scan therefore ran with no approval at all, while the code
    looked like it was gating one. Both spellings of the argument are checked because
    the old branch read `symbols or universe`.
    """
    assert "wide universe scan" in policy.gate_reason(tool, {"symbols": ["A"] * 6})
    assert "wide universe scan" in policy.gate_reason(tool, {"universe": ["A"] * 6})
    assert policy.gate_reason(tool, {"symbols": ["A"] * 5}) == ""


def test_missing_and_malformed_arguments_are_not_gates():
    assert policy.gate_reason("monte_carlo", {}) == ""
    assert policy.gate_reason("monte_carlo", None) == ""
    # A string where an int is expected used to raise inside `int(...)`; it must not.
    assert policy.gate_reason("monte_carlo", {"n_sims": "lots"}) == ""
    assert policy.gate_reason("parameter_sweep", {"values": None}) == ""


def test_count_of_handles_the_shapes_tools_receive():
    assert policy.count_of(True) == 0          # bool is not a size
    assert policy.count_of(7) == 7
    assert policy.count_of([1, 2, 3]) == 3
    assert policy.count_of("abcd") == 4
    assert policy.count_of(None) == 0
    assert policy.count_of({"a": 1}) == 1


def test_allowed_preserves_universe_order_not_the_allowlist_order():
    """A skill's allowlist must not be able to reorder the prompt."""
    universe = ["a", "b", "c", "d"]
    assert policy.allowed(["d", "b"], universe) == ("b", "d")
    assert policy.allowed(None, universe) == ("a", "b", "c", "d")
    assert policy.allowed(["b", "not_a_tool"], universe) == ("b",)
    assert policy.allowed([], universe) == ()
