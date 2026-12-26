"""The capability metadata table — the single source of tool policy.

Every entry in ``app.agent.tools.TOOLS`` has a row here. The table is deliberately
**explicit**: a reviewer can read one screen and know which tools mutate, which are
expensive enough to need a human gate, and which should never be de-duplicated.
``tests/test_capability_metadata.py`` asserts the key set equals the registry, so a new
tool cannot slip in with a silent default.

Three values matter more than the rest:

``mutates``
    Changes state outside the process. Everything that trades, remembers, or writes a
    snapshot. This is what MCP must never export, and what a skill's ``allowed-tools``
    should be checked against before an unattended job runs it.

``cost`` / ``timeout_s``
    ``expensive`` runs are the ones that took minutes before. ``timeout_s`` is a
    backstop enforced by :func:`app.capabilities.registry.invoke`, not a replacement for
    the handlers' own network timeouts.

``gate``
    Data-driven replacement for the old hardcoded ``_hitl_gate`` branches. ``(arg, n)``
    means "gate when this argument's count reaches n". Two of the old branches named
    tools that do not exist (``basket``/``screen``); the real names are
    ``diversified_basket``/``market_screen`` and they are gated again here.

Adding a tool: append it to ``TOOLS`` (order is prompt-visible), then add a row here.
If it changes anything outside the process, set ``mutates=True``.
"""

from __future__ import annotations

from .types import CapabilityMeta

#: Applied to any capability with no explicit row (plugin-provided tools, and a core
#: tool someone forgot to register). Conservative on purpose: unknown means "assume it
#: mutates" so the failure mode is a refused trade, not an unrecorded one.
DEFAULT_CAPABILITY = CapabilityMeta(
    category="plugin",
    mutates=True,
    cost="moderate",
    timeout_s=180.0,
)


def _m(
    category: str,
    *,
    mutates: bool = False,
    cost: str = "moderate",
    timeout_s: float = 180.0,
    never_skip_dup: bool = False,
    self_config: bool = False,
    gate: tuple[tuple[str, int], ...] = (),
    gate_label: str = "",
    result_chars: int = 0,
) -> CapabilityMeta:
    """Terse constructor; every field is keyword-only so a position slip is impossible."""
    return CapabilityMeta(
        category=category,
        mutates=mutates,
        cost=cost,
        timeout_s=timeout_s,
        never_skip_dup=never_skip_dup,
        self_config=self_config,
        gate=gate,
        gate_label=gate_label,
        result_chars=result_chars,
    )


# ---------------------------------------------------------------------------
# Orientation & research
# ---------------------------------------------------------------------------
CAPABILITIES: dict[str, CapabilityMeta] = {
    # Catalogue tools: their payload IS the answer, so a duplicate skip would hand the
    # model a 400-char excerpt instead of the list it asked for.
    "available_symbols": _m("research", cost="cheap", timeout_s=30, never_skip_dup=True),
    "strategy_catalog": _m("research", cost="cheap", timeout_s=30, never_skip_dup=True),
    "strategy_params": _m("research", cost="cheap", timeout_s=30),
    "backtest": _m("research", cost="expensive", timeout_s=600),
    "equity_curve": _m("research", cost="moderate", timeout_s=300),
    "parameter_sweep": _m(
        "research",
        cost="expensive",
        timeout_s=900,
        gate=(("values", 8),),
        gate_label="wide parameter sweep",
    ),
    "walk_forward": _m(
        "research",
        cost="expensive",
        timeout_s=900,
        gate=(("n_windows", 6),),
        gate_label="large walk-forward",
    ),
    "train_test": _m("research", cost="expensive", timeout_s=600),
    "strategy_significance": _m("research", cost="expensive", timeout_s=600),
    "strategy_ensemble": _m("research", cost="expensive", timeout_s=900),
    "hmm_regimes": _m("research", cost="expensive", timeout_s=600),
    "lint_report": _m("research", cost="cheap", timeout_s=30),
    "web_search": _m("research", cost="moderate", timeout_s=60),
    "rag_search": _m("knowledge", cost="cheap", timeout_s=30),
    # ------------------------------------------------------------------ options
    "option_expiries": _m("options", cost="cheap", timeout_s=30),
    "option_price": _m("options", cost="cheap", timeout_s=30),
    "option_iv_rank": _m("options", cost="moderate", timeout_s=120),
    "option_term_structure": _m("options", cost="moderate", timeout_s=120),
    "option_analytics": _m("options", cost="moderate", timeout_s=120),
    "option_scenario": _m("options", cost="moderate", timeout_s=180),
    "options_backtest": _m("options", cost="expensive", timeout_s=600),
    # The snapshot is cached to disk, which is why it is (and stays) mutating.
    "option_snapshot": _m("options", mutates=True, cost="moderate", timeout_s=60),
    # ------------------------------------------------------------------- broker
    "alpaca_account": _m("broker", cost="cheap", timeout_s=30),
    "alpaca_positions": _m("broker", cost="cheap", timeout_s=30),
    "alpaca_orders": _m("broker", cost="cheap", timeout_s=30),
    "alpaca_place_order": _m("broker", mutates=True, cost="moderate", timeout_s=60),
    "alpaca_close_position": _m("broker", mutates=True, cost="moderate", timeout_s=60),
    "alpaca_execute_ideas": _m("broker", mutates=True, cost="expensive", timeout_s=120),
    # ------------------------------------------------- analytics / portfolios
    "monte_carlo": _m(
        "research",
        cost="expensive",
        timeout_s=900,
        gate=(("n_sims", 400),),
        gate_label="large Monte Carlo run",
    ),
    "portfolio_backtest": _m(
        "research",
        cost="expensive",
        timeout_s=900,
        gate=(("symbols", 4),),
        gate_label="multi-symbol portfolio run",
    ),
    "correlation": _m("research", cost="expensive", timeout_s=600),
    "market_screen": _m(
        "research",
        cost="expensive",
        timeout_s=600,
        gate=(("symbols", 6), ("universe", 6)),
        gate_label="wide universe scan",
    ),
    "diversified_basket": _m(
        "research",
        cost="expensive",
        timeout_s=900,
        gate=(("symbols", 6), ("universe", 6)),
        gate_label="wide universe scan",
    ),
    "strategy_compare": _m("research", cost="expensive", timeout_s=600),
    "live_quotes": _m("research", cost="moderate", timeout_s=60),
    # ------------------------------------------------------------------ memory
    "remember": _m("knowledge", mutates=True, cost="cheap", timeout_s=30),
    "learnings": _m("knowledge", cost="cheap", timeout_s=30),
    # ------------------------------------------------------------ experiments
    "experiments": _m("experiments", cost="cheap", timeout_s=30, never_skip_dup=True),
    # -------------------------------------------------------------------- news
    "market_news": _m("news", cost="moderate", timeout_s=60),
    "read_article": _m("news", cost="moderate", timeout_s=60),
    "market_sentiment": _m("news", cost="moderate", timeout_s=90),
    # ----------------------------------------------------------------- journal
    "journal_stats": _m("journal", cost="cheap", timeout_s=30, never_skip_dup=True),
    "journal_entries": _m("journal", cost="cheap", timeout_s=30),
    "past_plans": _m("journal", cost="cheap", timeout_s=30),
    "earnings_calendar": _m("journal", cost="moderate", timeout_s=60),
    # -------------------------------------------------------------------- econ
    "get_economy_state": _m("econ", cost="cheap", timeout_s=30),
    "fork_and_run_scenario": _m("econ", cost="expensive", timeout_s=900),
    "trace_shock_transmission": _m("econ", cost="moderate", timeout_s=300),
    "stress_test_portfolio": _m("econ", cost="expensive", timeout_s=900),
    "compare_scenarios": _m("econ", cost="moderate", timeout_s=300),
    # ----------------------------------------------------------------- reports
    # The four report starters return a session id immediately; the run happens in the
    # background. `report_status` is polled, so skipping it as a "duplicate" would
    # answer the poll with a stale excerpt — the exact shape of the loop bug this repo
    # has already fixed once.
    "run_morning_brief": _m("reports", cost="cheap", timeout_s=30),
    "run_weekly_brief": _m("reports", cost="cheap", timeout_s=30),
    "run_portfolio_review": _m("reports", cost="cheap", timeout_s=30),
    "run_desk": _m("reports", cost="cheap", timeout_s=30),
    "run_stock_research": _m("reports", cost="cheap", timeout_s=30),
    "run_crypto_brief": _m("reports", cost="cheap", timeout_s=30),
    "report_status": _m("reports", cost="cheap", timeout_s=30, never_skip_dup=True),
    # ------------------------------------------------------------------ skills
    # Reading and activating a procedure is not "configuring Axiom" — it changes what the
    # model is told, not what the system does — so `self_config` stays False here. The
    # authoring tools (P3) are the ones behind the ladder.
    "list_skills": _m("skills", cost="cheap", timeout_s=30, never_skip_dup=True),
    "read_skill": _m("skills", cost="cheap", timeout_s=30, result_chars=14_000),
    "read_skill_file": _m("skills", cost="cheap", timeout_s=30, result_chars=24_000),
    "use_skill": _m("skills", cost="cheap", timeout_s=30, result_chars=14_000),
    # ------------------------------------------------------------- diagnostics
    # Read-only self-inspection. `list_runs` is never skipped: it is a query whose answer
    # changes as runs finish, and a cached excerpt would be a stale answer to a live
    # question.
    "list_runs": _m("control", cost="cheap", timeout_s=30, never_skip_dup=True),
    "diagnose_run": _m("control", cost="cheap", timeout_s=30, result_chars=16_000),
    "session_report": _m("control", cost="cheap", timeout_s=60, result_chars=24_000),
    # ------------------------------------------------------- control plane (P3)
    # `self_config=True` is what the ladder reads. Reads stay False; every write is True
    # and therefore also excluded from MCP and from a restricted job's tool set.
    "self_describe": _m("control", cost="cheap", timeout_s=30, never_skip_dup=True),
    "config_get": _m("control", cost="cheap", timeout_s=30),
    "config_set": _m("control", mutates=True, cost="cheap", timeout_s=30, self_config=True),
    "system_health": _m("control", cost="cheap", timeout_s=60, result_chars=8_000),
    "skill_create": _m("control", mutates=True, cost="cheap", timeout_s=60, self_config=True),
    "skill_update": _m("control", mutates=True, cost="cheap", timeout_s=60, self_config=True),
    "skill_delete": _m("control", mutates=True, cost="cheap", timeout_s=30, self_config=True),
    "skill_distill": _m("control", mutates=True, cost="cheap", timeout_s=60, self_config=True),
    "job_list": _m("control", cost="cheap", timeout_s=30, never_skip_dup=True),
    "job_create": _m("control", mutates=True, cost="cheap", timeout_s=30, self_config=True),
    "job_update": _m("control", mutates=True, cost="cheap", timeout_s=30, self_config=True),
    "job_pause": _m("control", mutates=True, cost="cheap", timeout_s=30, self_config=True),
    "job_run_now": _m("control", mutates=True, cost="cheap", timeout_s=30, self_config=True),
    "job_delete": _m("control", mutates=True, cost="cheap", timeout_s=30, self_config=True),
    "rerun_session": _m("control", mutates=True, cost="cheap", timeout_s=30, self_config=True),
    # --------------------------------------------------------- plugin authoring (P4)
    "plugin_list": _m("control", cost="cheap", timeout_s=30, never_skip_dup=True),
    "plugin_validate": _m("control", cost="cheap", timeout_s=30),
    "plugin_scaffold": _m("control", mutates=True, cost="cheap", timeout_s=60, self_config=True),
    "plugin_draft_init": _m("control", mutates=True, cost="cheap", timeout_s=30, self_config=True),
    "plugin_draft_write": _m("control", mutates=True, cost="cheap", timeout_s=30, self_config=True),
    "plugin_draft_read": _m("control", cost="cheap", timeout_s=30, never_skip_dup=True),
    "plugin_verify": _m("control", cost="moderate", timeout_s=150, self_config=True),
    "plugin_dry_run": _m("control", cost="moderate", timeout_s=60, self_config=True),
    "plugin_propose_install": _m("control", mutates=True, cost="cheap", timeout_s=60, self_config=True),
    # The economy report's launcher. Cheap to *start*; the investigation runs in the
    # background, so a 30 s timeout is the start call, not the report.
    "run_economy_report": _m("reports", cost="cheap", timeout_s=30),
    # The payload IS the answer: a 40-row table with percentiles is not a summary.
    "technicals_snapshot": _m("research", cost="cheap", timeout_s=30, result_chars=16_000),
    # Payload-is-the-answer: a few hundred posts and a decade of filed facts.
    "social_sentiment": _m("news", cost="cheap", timeout_s=45, result_chars=14_000),
    "company_facts": _m("research", cost="cheap", timeout_s=45, result_chars=16_000),
    "insider_transactions": _m("research", cost="cheap", timeout_s=45, result_chars=12_000),
    # Starts a background grid. The COST is in the grid (3 LLM calls per cell), not in this
    # call, which returns a run id immediately - so "moderate", not "expensive".
    "run_eval": _m("research", mutates=True, cost="moderate", timeout_s=30),
    "eval_status": _m("research", cost="cheap", timeout_s=30, never_skip_dup=True, result_chars=20_000),
    "search_news_archive": _m("news", cost="cheap", timeout_s=30, never_skip_dup=True, result_chars=16_000),
    "list_econ_forks": _m("econ", cost="cheap", timeout_s=30, never_skip_dup=True),
    # Starts a background, paced archive backfill; repeated calls poll its state.
    "backfill_news_archive": _m("news", mutates=True, cost="moderate", timeout_s=30, never_skip_dup=True),
    "event_study": _m("research", cost="moderate", timeout_s=60),
}


def metadata_for(name: str) -> CapabilityMeta:
    """Metadata for ``name``, falling back to the conservative default.

    A core tool with no row is a bug the test suite catches; at runtime the fallback
    still gives a *safe* answer (assume it mutates) rather than an optimistic one.
    """
    return CAPABILITIES.get(name, DEFAULT_CAPABILITY)
