"""The dispatch path: one place where a tool actually runs.

What must hold: the three-key schema projection is unchanged, unknown names still raise
``ValueError`` (the pre-capability contract), the allowlist narrows without reordering,
a hung handler cannot pin the loop, and results stay JSON-safe.
"""

from __future__ import annotations

import math
import time

import pytest

from app.agent.tools import TOOLS, get_tool_schemas, invoke_tool
from app.capabilities import registry
from app.capabilities.types import (
    CapabilityContext,
    CapabilityTimeout,
    UnknownCapability,
)


@pytest.fixture(autouse=True)
def _clean_registry():
    """No test may leak a registered capability into the next one."""
    yield
    for row in registry.catalogue():
        if row["source"] != "core":
            registry.unregister(row["name"])


def test_schemas_are_exactly_three_keys():
    """A fourth key would change every prompt and every cached prompt."""
    rows = get_tool_schemas()
    assert len(rows) == len(TOOLS)
    for row in rows:
        assert set(row) == {"name", "description", "parameters"}


def test_schemas_allowlist_preserves_registry_order():
    allow = ["report_status", "available_symbols"]
    rows = registry.schemas(allow)
    assert [r["name"] for r in rows] == ["available_symbols", "report_status"]
    assert [r["name"] for r in registry.schemas(None)] == [t["name"] for t in TOOLS]


def test_unknown_tool_still_raises_value_error():
    """Callers and tests catch ValueError; `UnknownCapability` is both."""
    with pytest.raises(ValueError):
        invoke_tool("definitely_not_a_tool", {})
    with pytest.raises(UnknownCapability):
        invoke_tool("definitely_not_a_tool", {})


def test_a_core_tool_dispatches_through_the_plane():
    result = invoke_tool("strategy_catalog", {})
    assert isinstance(result, dict)


def test_register_unregister_and_catalogue():
    registry.register(
        "test_echo", lambda args: {"echo": args.get("x")}, description="echo", source="test"
    )
    assert invoke_tool("test_echo", {"x": 1}) == {"echo": 1}
    names = [row["name"] for row in registry.catalogue()]
    assert "test_echo" in names
    # Core tools stay first and in order; plugin/test tools are appended.
    assert names[: len(TOOLS)] == [t["name"] for t in TOOLS]
    assert registry.unregister("test_echo") is True
    assert registry.unregister("test_echo") is False
    with pytest.raises(ValueError):
        invoke_tool("test_echo", {})


def test_unregister_source_removes_only_that_plugin():
    registry.register("test_a", lambda args: {}, source="test:alpha")
    registry.register("test_b", lambda args: {}, source="test:alpha")
    registry.register("test_c", lambda args: {}, source="test:beta")
    assert registry.unregister_source("test:alpha") == 2
    with pytest.raises(ValueError):
        invoke_tool("test_a", {})
    assert invoke_tool("test_c", {}) == {}
    registry.unregister_source("test:beta")


def test_timeout_returns_rather_than_pinning_the_round():
    def _sleep(_args):
        time.sleep(0.5)
        return {"late": True}

    registry.register("test_slow", _sleep, source="test")
    started = time.monotonic()
    with pytest.raises(CapabilityTimeout):
        registry.invoke("test_slow", {}, timeout=0.02)
    assert time.monotonic() - started < 0.4  # it did not wait for the handler


def test_handler_errors_propagate_with_their_type():
    def _boom(_args):
        raise KeyError("missing")

    registry.register("test_boom", _boom, source="test")
    with pytest.raises(KeyError):
        registry.invoke("test_boom", {})


def test_results_are_json_safe_nan_becomes_none():
    registry.register(
        "test_nan",
        lambda args: {"x": float("nan"), "y": [float("inf"), 1.0], "z": math.pi},
        source="test",
    )
    out = registry.invoke("test_nan", {})
    assert out["x"] is None
    assert out["y"] == [None, 1.0]
    assert out["z"] == pytest.approx(math.pi)


def test_a_non_dict_result_is_normalised():
    """Every consumer expects a dict; a bare list would break the result frame."""
    registry.register("test_list", lambda args: [1, 2, 3], source="test")
    assert registry.invoke("test_list", {}) == {"result": [1, 2, 3]}


def test_context_source_is_stamped_only_for_non_agent_callers():
    registry.register("test_ctx", lambda args: {"ok": True}, source="test")
    plain = registry.invoke("test_ctx", {})
    assert "_source" not in plain
    tagged = registry.invoke("test_ctx", {}, ctx=CapabilityContext(source="job"))
    assert tagged["_source"] == "job"
