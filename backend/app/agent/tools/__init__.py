"""Tool registry: exposes the real Axiom engine functions to the agent.

Each tool is ``{"name", "description", "parameters"(json-schema), "handler"}``.
Handlers call the same code paths as the REST API (engine/analytics/portfolio), so
the agent's results are identical to anything you'd get in the UI.

**This used to be one 63 KB module.** It is now a package (feature #96 follow-up):

    _base.py       shared imports, constants and helpers
    research.py    data, backtests, robustness analytics, portfolios
    knowledge.py   the agent's own long-term memory
    options.py     chains, pricing, analytics, scenarios
    broker.py      Alpaca paper execution
    news.py        news, sentiment, full-text reading
    journal.py     the trade journal
    experiments.py the experiment ledger
    _registry.py   TOOLS (order preserved) + get_tool_schemas + invoke_tool

**The public surface is unchanged.** ``from .tools import invoke_tool,
get_tool_schemas, TOOLS`` still resolves for ``runner.py`` and ``plan_executor.py``,
and — importantly — so do the module-level *helpers*, because code outside the
package reaches for them: ``modules/crypto/summary.py`` does
``from ...agent.tools import _clean``. Everything ``_base`` defines is therefore
re-exported here verbatim; the old module exposed it all too, and narrowing that
surface would break callers silently at import time.

``__all__`` leads with the three real entry points and then lists the helpers, so a
name that goes missing fails a test rather than a user request.
"""

from __future__ import annotations

from . import broker as broker
from . import econ as econ
from . import experiments as experiments
from . import journal as journal
from . import knowledge as knowledge
from . import news as news
from . import options as options
from . import research as research
from ._base import *  # noqa: F403
from ._base import __all__ as _BASE_ALL
from .reports import t_report_status as t_report_status
from .reports import t_run_crypto_brief as t_run_crypto_brief
from .reports import t_run_morning_brief as t_run_morning_brief
from .reports import t_run_portfolio_review as t_run_portfolio_review
from .reports import t_run_stock_research as t_run_stock_research
from .reports import t_run_weekly_brief as t_run_weekly_brief
from .technicals import t_technicals_snapshot as t_technicals_snapshot
from .fundamentals import t_company_facts as t_company_facts
from .fundamentals import t_insider_transactions as t_insider_transactions
from .fundamentals import t_social_sentiment as t_social_sentiment
from .ops import t_backfill_news_archive as t_backfill_news_archive
from .ops import t_eval_status as t_eval_status
from .ops import t_list_econ_forks as t_list_econ_forks
from .ops import t_run_eval as t_run_eval
from .ops import t_search_news_archive as t_search_news_archive
from ._registry import TOOLS as TOOLS
from ._registry import get_tool_schemas as get_tool_schemas
from ._registry import invoke_tool as invoke_tool

#: The cache the tools read from. `_base._cache()` resolves through THIS name, so
#: ``monkeypatch.setattr(tools, "_cached_cache", cache)`` still points every tool at
#: a fixture cache — the pre-split knob, kept working.
_cached_cache = None

# The individual handlers, re-exported for the same reason as the helpers: the old
# module had them at module scope and callers did use that
# (`test_series_priors.py` calls `tools.t_available_symbols(...)` directly).
_HANDLER_ALL: list[str] = []

for _group in (research, knowledge, options, broker, news, journal, experiments, econ):
    for _name in dir(_group):
        if _name.startswith("t_"):
            globals()[_name] = getattr(_group, _name)
            _HANDLER_ALL.append(_name)

__all__ = ["TOOLS", "get_tool_schemas", "invoke_tool", *_BASE_ALL, *sorted(_HANDLER_ALL)]

del _group, _name
