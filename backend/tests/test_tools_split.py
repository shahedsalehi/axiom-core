"""The tool registry: pinned so the split cannot silently change the agent.

``tools.py`` became a package (feature #96 follow-up). The risk in a split like that
is not an import error — it is a tool that quietly disappears from the model's
schema, or changes position, because **the order of ``TOOLS`` is part of the prompt**.
Bugs of that shape leave a still-working agent reasoning over a different toolbox,
which is the hardest kind to notice.

So the registry is pinned against a baseline recorded from the pre-split module:
every tool name, in order, with the handler it dispatches to. A dropped tool, a
rename or a reorder fails here instead of in a research run.

``_clean`` is pinned too, because it is imported from the package **root** by
``app/modules/crypto/summary.py`` — the old module exposed its helpers at module
scope, and narrowing that surface would have broken that caller at import time.
"""

from __future__ import annotations

import json
import pathlib
import re

import pytest

from app.agent import tools
from app.agent.tools import _base

#: (name, handler) for all 45 tools, in the order the model sees them. Recorded from
#: the pre-split `app/agent/tools.py` immediately before it became a package, by
#: AST-reading the `TOOLS` literal — not by re-running the code, so it is an
#: independent record rather than a snapshot of whatever the code happens to do.
BASELINE: list[tuple[str, str]] = [
    ("available_symbols", "t_available_symbols"),
    ("strategy_catalog", "t_strategy_catalog"),
    ("strategy_params", "t_backtest_params"),
    ("backtest", "t_backtest"),
    ("equity_curve", "t_equity_curve"),
    ("parameter_sweep", "t_sweep"),
    ("walk_forward", "t_walkforward"),
    ("train_test", "t_traintest"),
    ("strategy_significance", "t_significance"),
    ("strategy_ensemble", "t_ensemble"),
    ("hmm_regimes", "t_regimes"),
    ("lint_report", "t_lint_report"),
    ("rag_search", "t_rag_search"),
    ("web_search", "t_web_search"),
    ("option_iv_rank", "t_option_iv_rank"),
    ("option_term_structure", "t_option_term_structure"),
    ("option_snapshot", "t_option_snapshot"),
    ("alpaca_account", "t_alpaca_account"),
    ("alpaca_positions", "t_alpaca_positions"),
    ("alpaca_orders", "t_alpaca_orders"),
    ("alpaca_place_order", "t_alpaca_place_order"),
    ("alpaca_close_position", "t_alpaca_close_position"),
    ("alpaca_execute_ideas", "t_alpaca_execute_ideas"),
    ("monte_carlo", "t_montecarlo"),
    ("portfolio_backtest", "t_portfolio"),
    ("correlation", "t_correlation"),
    ("market_screen", "t_screen"),
    ("diversified_basket", "t_basket"),
    ("strategy_compare", "t_compare"),
    ("live_quotes", "t_quotes"),
    ("remember", "t_remember"),
    ("learnings", "t_learnings"),
    ("option_expiries", "t_option_expiries"),
    ("option_analytics", "t_option_analytics"),
    ("option_price", "t_option_price"),
    ("options_backtest", "t_options_backtest"),
    ("option_scenario", "t_option_scenario"),
    ("experiments", "t_experiments"),
    ("market_news", "t_market_news"),
    ("read_article", "t_read_article"),
    ("market_sentiment", "t_market_sentiment"),
    ("journal_stats", "t_journal_stats"),
    ("journal_entries", "t_journal_entries"),
    ("past_plans", "t_past_plans"),
    ("earnings_calendar", "t_earnings_calendar"),
    # --- economic simulator (app/econ) ------------------------------------ #
    # Appended deliberately at the END: TOOLS order is what the model reads, so new
    # tools go after the existing set rather than shifting positions it has learned.
    ("get_economy_state", "t_get_economy_state"),
    ("fork_and_run_scenario", "t_fork_and_run_scenario"),
    ("trace_shock_transmission", "t_trace_shock_transmission"),
    ("stress_test_portfolio", "t_econ_stress_test_portfolio"),
    ("compare_scenarios", "t_compare_scenarios"),
    # 2026-10-17: the pre-built reports, appended at the end. Before these existed the model had no
    # way to trigger a real morning/weekly/portfolio/crypto brief, so asking the chat to "run the
    # morning brief" produced an improvised brief that looked similar and was not the feature.
    ("run_morning_brief", "t_run_morning_brief"),
    ("run_weekly_brief", "t_run_weekly_brief"),
    ("run_portfolio_review", "t_run_portfolio_review"),
    ("run_crypto_brief", "t_run_crypto_brief"),
    # 2026-10-22: the daily desk run (plan P2-4), appended.
    ("run_desk", "t_run_desk"),
    ("report_status", "t_report_status"),
    # 2026-10-20: the skill library (P1), appended. Discovery → reading → activation is
    # progressive: the catalogue costs ~15 tokens per skill and the body is paid for only
    # when the model asks for it.
    ("list_skills", "t_list_skills"),
    ("read_skill", "t_read_skill"),
    ("read_skill_file", "t_read_skill_file"),
    ("use_skill", "t_use_skill"),
    # 2026-10-20: diagnostics, appended. These are what make the flagship skill
    # (`triage-morning-brief`) real rather than a paragraph of advice.
    ("list_runs", "t_list_runs"),
    ("diagnose_run", "t_diagnose_run"),
    ("session_report", "t_session_report"),
    # 2026-10-20: the control plane (P3), appended. These are the tools that let the agent
    # inspect and change Axiom itself; every write is behind the self-config ladder.
    ("self_describe", "t_self_describe"),
    ("config_get", "t_config_get"),
    ("config_set", "t_config_set"),
    ("system_health", "t_system_health"),
    ("skill_create", "t_skill_create"),
    ("skill_update", "t_skill_update"),
    ("skill_delete", "t_skill_delete"),
    ("skill_distill", "t_skill_distill"),
    ("job_list", "t_job_list"),
    ("job_create", "t_job_create"),
    ("job_update", "t_job_update"),
    ("job_pause", "t_job_pause"),
    ("job_run_now", "t_job_run_now"),
    ("job_delete", "t_job_delete"),
    ("rerun_session", "t_rerun_session"),
    # 2026-10-20: plugin authoring (P4), appended.
    ("plugin_list", "t_plugin_list"),
    ("plugin_validate", "t_plugin_validate"),
    ("plugin_scaffold", "t_plugin_scaffold"),
    # 2026-10-21: the economy report's launcher, appended (see the registry comment).
    ("run_economy_report", "t_run_economy_report"),
    # 2026-10-21: the technical snapshot, appended (TradingAgents study, P0.5).
    ("technicals_snapshot", "t_technicals_snapshot"),
    # 2026-10-21: social + EDGAR data (TradingAgents study, P3/P4), appended.
    ("social_sentiment", "t_social_sentiment"),
    ("company_facts", "t_company_facts"),
    ("insider_transactions", "t_insider_transactions"),
    # 2026-10-21: platform parity with the CLI and the new pages, appended.
    ("run_eval", "t_run_eval"),
    ("eval_status", "t_eval_status"),
    ("search_news_archive", "t_search_news_archive"),
    ("list_econ_forks", "t_list_econ_forks"),
    ("backfill_news_archive", "t_backfill_news_archive"),
    # 2026-10-29: stock/event research, appended. `event_study` gives "today's move" a
    # forward-return evidence base without pretending an unfinished bar belongs in a backtest;
    # `run_stock_research` starts the real one-symbol report instead of improvising it.
    ("event_study", "t_event_study"),
    ("run_stock_research", "t_run_stock_research"),
    ("plugin_draft_init", "t_plugin_draft_init"),
    ("plugin_draft_write", "t_plugin_draft_write"),
    ("plugin_draft_read", "t_plugin_draft_read"),
    ("plugin_verify", "t_plugin_verify"),
    ("plugin_dry_run", "t_plugin_dry_run"),
    ("plugin_propose_install", "t_plugin_propose_install"),
]


# ------------------------------------------------------------------ the registry --


def test_registry_matches_the_presplit_baseline_exactly():
    """Names, handlers AND order — all three are behaviour, not cosmetics."""
    actual = [(t["name"], t["handler"].__name__) for t in tools.TOOLS]
    assert actual == BASELINE


def test_registry_size_is_unchanged():
    # 55 at the 2026-10-17 split; +4 skills, +3 diagnostics (P1), +15 control (P3) and
    # +3 plugin authoring (P4), all appended, plus the technical snapshot, platform parity
    # and the 2026-10-29 stock/event pair.
    assert len(tools.TOOLS) == len(BASELINE) == 99


def test_the_first_tools_are_the_orientation_ones():
    """These are what the model reads first, so their position carries meaning."""
    assert [t["name"] for t in tools.TOOLS[:3]] == [
        "available_symbols",
        "strategy_catalog",
        "strategy_params",
    ]


def test_every_tool_has_a_unique_name_and_a_callable_handler():
    names = [t["name"] for t in tools.TOOLS]
    assert len(names) == len(set(names)), "duplicate tool name"
    for t in tools.TOOLS:
        assert callable(t["handler"]), t["name"]
        assert isinstance(t.get("description", ""), str)
        schema = t.get("parameters")
        assert isinstance(schema, dict), t["name"]
        assert schema.get("type") == "object", t["name"]


def test_schemas_expose_exactly_the_registry():
    schemas = tools.get_tool_schemas()
    assert [s["name"] for s in schemas] == [t["name"] for t in tools.TOOLS]
    for s in schemas:
        assert set(s) == {"name", "description", "parameters"}


def test_unknown_tool_raises_value_error():
    with pytest.raises(ValueError, match="Unknown tool"):
        tools.invoke_tool("definitely_not_a_tool", {})


def test_the_registry_order_is_not_alphabetical():
    """Guards against a well-meaning tidy-up: the order encodes prompt layout."""
    names = [t["name"] for t in tools.TOOLS]
    assert names != sorted(names), "TOOLS was alphabetised — that changes the prompt"


# -------------------------------------------------------------------- the surface --


def test_root_exports_the_registry_entry_points():
    for name in ("TOOLS", "get_tool_schemas", "invoke_tool"):
        assert hasattr(tools, name), f"tools.{name} disappeared"


def test_helpers_stay_importable_from_the_package_root():
    """``modules/crypto/summary.py`` does ``from ...agent.tools import _clean``.

    The pre-split module exposed every helper at module scope; a package that
    re-exported only the registry would break that caller at import time.
    """
    from app.agent.tools import _clean

    assert _clean({"a": float("nan"), "b": 1.5, "c": [float("inf")]}) == {
        "a": None,
        "b": 1.5,
        "c": [None],
    }


def test_every_base_export_is_reachable_from_the_root():
    """``_base.__all__`` IS the contract: if it lists a name, the root must expose it."""
    missing = [n for n in _base.__all__ if not hasattr(tools, n)]
    assert not missing, f"in _base.__all__ but not exported: {missing}"


def test_crypto_summary_can_still_import_clean():
    """The concrete caller, not just the capability — a real regression test."""
    from app.modules.crypto import summary

    assert callable(summary._clean)


# --------------------------------------------------------------- structural guards --


def test_the_package_replaced_the_module():
    assert hasattr(tools, "__path__"), "tools is not a package"
    sibling = pathlib.Path(tools.__file__).parent.parent / "tools.py"
    assert not sibling.exists(), f"{sibling} shadows the package"


def test_no_module_uses_a_two_dot_relative_import():
    """A ``from ..x`` inside the package means ``app.agent.x``, not ``app.x``.

    Two of these (``..agent.journal``, ``..agent.experiments``) produced a
    ``ModuleNotFoundError: app.agent.agent`` that only appeared when the tool was
    actually CALLED — so an import-time smoke test would not have caught them.
    """
    pkg = pathlib.Path(tools.__file__).parent
    offenders = []
    for py in sorted(pkg.glob("*.py")):
        for i, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"from \.\.(?!\.)", line):
                offenders.append(f"{py.name}:{i}: {line.strip()}")
    assert not offenders, "two-dot relative import(s):\n" + "\n".join(offenders)


def test_handlers_do_not_import_the_old_module_path():
    """``from ..agent.tools import x`` was the pre-split idiom and is now wrong.

    Matched as an *import statement*, not as prose — the package docstring quotes the
    historical idiom to explain it, and flagging that would be a false positive.
    """
    pkg = pathlib.Path(tools.__file__).parent
    pattern = re.compile(r"^\s*(?:from|import)\s+[\w.]*agent\.tools\b")
    offenders = []
    for py in sorted(pkg.glob("*.py")):
        for i, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.match(line) and "app.agent.tools" not in line:
                offenders.append(f"{py.name}:{i}: {line.strip()}")
    assert not offenders, "stale import(s):\n" + "\n".join(offenders)


def test_handler_modules_exist_and_are_importable():
    """The split is only useful if the groups stay addressable."""
    for name in (
        "research",
        "knowledge",
        "options",
        "broker",
        "news",
        "journal",
        "experiments",
    ):
        mod = getattr(tools, name, None)
        assert mod is not None, f"tools.{name} module missing"
        assert hasattr(mod, "__name__")


def test_research_module_imports_strategies_at_module_scope():
    """`strategies` lives in research.py, not _base, for a real reason.

    Two research handlers bind `strategies` as a LOCAL variable (the list of
    strategies a sweep covers). Importing it in `_base` would put a module-level
    name of the same spelling in play and change which object those functions see.
    """
    from app.agent.tools import research

    assert hasattr(research, "strategies")
    assert hasattr(research.strategies, "list_strategies")
    # and _base must NOT carry it, or the shadowing returns
    assert "strategies" not in _base.__all__


# ------------------------------------------------------------------- dispatch --


def test_dispatch_returns_json_safe_output():
    """Every tool result goes through ``_clean``, so JSON safety is structural.

    ``available_symbols`` is the cheapest real tool that needs no network — it reads
    the local cache index — and ``json.dumps`` refuses nan/inf by default, so this is
    the actual guarantee rather than a comparison against None.
    """
    out = tools.invoke_tool("available_symbols", {})
    assert isinstance(out, dict)
    json.dumps(out)


def test_dispatch_cleans_non_finite_numbers_from_a_handler():
    """Pin the cleaning itself, independent of any one tool's availability."""
    from app.agent.tools._registry import TOOLS

    original = TOOLS[0]["handler"]
    try:
        TOOLS[0]["handler"] = lambda _params: {"x": float("nan"), "y": [float("inf")]}
        assert tools.invoke_tool(TOOLS[0]["name"], {}) == {"x": None, "y": [None]}
    finally:
        TOOLS[0]["handler"] = original
