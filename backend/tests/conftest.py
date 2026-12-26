"""Test isolation: the pytest suite must never write to the real agent stores.

The research agent's PlanStore / SessionStore / KnowledgeStore all default to
the shared ``backend/data_cache/agent/`` directory. Tests that drive the real
runner (``AgentRunner.run`` / ``run_agent``) auto-publish a plan on completion,
which used to drop junk "t" plans straight onto the user's Plans page.

This autouse fixture redirects the three module-level store factories to a
per-test tmp directory, so every store write during the suite lands under tmp,
never data_cache. It patches the module globals, so late imports like
``runner.py``'s ``from .plan import plan_store`` see the patched version too.

The SQLite-backed experiment store is isolated as well, pointed at the same
per-test ``axiom.db`` the DB tests use, so a runner test can never append to the
user's real experiments table.
"""

from __future__ import annotations

import importlib

import sys

import pytest

from app.agent.experiments import ExperimentStore
from app.agent.journal import TradeJournal
from app.agent.knowledge import EpisodeStore, KnowledgeStore
from app.agent.panel import PanelStore
from app.agent.plan import PlanStore
from app.agent.plan_executor import DagStore
from app.agent.shares import ShareStore
from app.agent.store import SessionStore
from app.audit.store import AuditStore
from app.data.alerts import AlertStore
from app.econ.store import EconStore
from app.memo import MemoStore

# Modules that hold a by-value (module-level) import of a store factory.
# Patching only the defining module would leave those bindings pointing at
# the real store, so patch them here as well.
_FACTORY_TARGETS = {
    "app.agent.plan": ("plan_store", "session_store"),
    "app.agent.store": ("session_store",),
    "app.agent.knowledge": ("knowledge_store",),
    "app.explain": ("plan_store", "session_store"),
}


@pytest.fixture(autouse=True)
def _isolate_agent_stores(tmp_path, monkeypatch):
    """Redirect every agent store factory to a fresh tmp directory.

    plan_store()/session_store()/knowledge_store() return stores rooted at
    ``tmp_path``, so pytest runs cannot create plans, sessions or learnings
    in the real ``backend/data_cache/agent/`` directory.
    """
    plans = PlanStore(root=tmp_path / "plans")
    sessions = SessionStore(root=tmp_path / "sessions")
    learnings = KnowledgeStore(path=tmp_path / "learnings.json")
    episodes = EpisodeStore(path=tmp_path / "episodes.json")
    # Every SQLite-backed store shares the per-test ``tmp_path/axiom.db``: an
    # explicit root/path resolves to ``<that>.parent/"axiom.db"``, so the suite
    # never touches the real data_cache -- and it adds no new file name to
    # tmp_path, which test_core_db asserts the exact set of.
    experiments = ExperimentStore(db_path=tmp_path / "axiom.db")
    journal = TradeJournal(path=tmp_path / "trades.json")
    panels = PanelStore(path=tmp_path / "panels.json")
    shares = ShareStore(root=tmp_path / "shares")
    memos = MemoStore(root=tmp_path / "memos")
    # DagStore is SQLite too now (v11): an explicit root resolves to its parent's
    # axiom.db, so like every other store here it adds no new name to tmp_path.
    dags = DagStore(root=tmp_path / "dag")

    # The app ships with auth ON (this instance is multi-user). Most tests are not
    # about auth, so the suite runs with it off; the auth suites turn it back on,
    # and test_auth_flow::test_enabled_by_default deletes this var to observe the
    # real default rather than the suite's environment.
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "0")
    # Tests must never start a real Telegram poller (a fake token in a config test would otherwise
    # reach api.telegram.org). Individual bot tests opt back in by deleting this variable.
    monkeypatch.setenv("AXIOM_TELEGRAM_POLLING", "0")
    # Earnings dates come from a network call in the events layer; the suite must not do live
    # lookups, and the gate treats "unknown" as unverified (Q2-5) which is what tests want.
    monkeypatch.setenv("AXIOM_SKIP_EARNINGS_LOOKUP", "1")

    # Every default-database caller is redirected too. Store instances below are
    # created with explicit paths, but anything reaching for `db.connect(None)` —
    # the auth user/session singletons especially — would otherwise open the real
    # data_cache/axiom.db mid-test (and `SESSIONS.clear()` would wipe real logins).
    # It gets its own directory so the "application database" stays distinguishable
    # from the per-store `tmp_path/axiom.db`.
    (tmp_path / "app").mkdir(exist_ok=True)
    monkeypatch.setenv(
        "AXIOM_DATABASE_URL", f"sqlite:///{(tmp_path / 'app' / 'axiom.db').as_posix()}"
    )

    # The econ simulator is a new SQLite-backed store (schema v13). Redirect the factory
    # so a test that exercises a scenario tool cannot write snapshots and forks into the
    # real data_cache/axiom.db -- the isolation rule every SQLite store has to follow.
    econ = EconStore(db_path=tmp_path / "econ.db")
    monkeypatch.setattr("app.econ.store._STORE", econ)
    monkeypatch.setattr("app.econ.store.econ_store", lambda *a, **k: econ)

    # The agent config is a single JSON file holding API keys. It is resolved from
    # this env var at call time (not import time), so redirecting it here covers
    # every caller — including modules that imported AgentConfig by value.
    _agent_cfg = tmp_path / "agent_config.json"
    monkeypatch.setenv("AXIOM_AGENT_CONFIG", str(_agent_cfg))
    # The env var alone is NOT sufficient. AgentConfig resolves its path in __init__, and
    # pp/main.py holds a module-level gent_cfg = AgentConfig() constructed at IMPORT
    # time -- before this autouse fixture runs -- so that instance carries the PRODUCTION
    # path. Any save on it overwrites the user's real config, silently, because the write
    # succeeds. Redirecting the default and any already-constructed module-level instance is
    # what actually closes the door. This was found the hard way: a test run blanked the
    # user's base_url, which surfaced only as the economy report failing with
    # "Invalid URL '/chat/completions'".
    monkeypatch.setattr("app.agent.config.DEFAULT_CONFIG_FILE", _agent_cfg, raising=False)
    for _mod_name in ("app.main",):
        _mod = sys.modules.get(_mod_name)
        _inst = getattr(_mod, "agent_cfg", None) if _mod is not None else None
        if _inst is not None and hasattr(_inst, "path"):
            monkeypatch.setattr(_inst, "path", _agent_cfg, raising=False)
            # Redirecting the PATH is not enough: the instance was constructed at import time and
            # already loaded the real file into memory. After the operator adds Alpaca or Telegram
            # credentials, a test that uses this instance can read their real key — which is how
            # test_alpaca_module started seeing a live PK... key instead of its own fixture.
            # Blank the in-memory document too; a test that needs values writes them explicitly.
            monkeypatch.setattr(_inst, "data", {}, raising=False)

    # Where a `file_benchmark` teach snapshots its candidate. That path is derived
    # from the router's own location, so without this seam a test that exercised the
    # teach endpoint left files in the real data_cache/agent/benchmark_candidates.
    # Deliberately NOT created here: the endpoint mkdirs on demand, and the
    # isolation tests assert the exact contents of tmp_path.
    monkeypatch.setenv(
        "AXIOM_BENCHMARK_DIR", str(tmp_path / "benchmark_candidates")
    )

    # The audit ledger (schema v12) writes a row for every LLM and outbound HTTP
    # call. Its raw JSONL mirror defaults to data_cache/audit/, so a runner test
    # would otherwise drop files into the real repo tree. The SQLite side shares
    # the same per-test axiom.db every other migrated store uses (so it adds no
    # new file name to tmp_path), and the mirror is redirected separately.
    monkeypatch.setenv("AXIOM_AUDIT_RAW_DIR", str(tmp_path / "audit_raw"))

    # The event bus appends every publish to a JSONL journal. Without this a test that
    # publishes an event appends to the real data_cache/events/bus_log.jsonl -- which had
    # grown to 7 MB and thousands of test rows.
    monkeypatch.setenv("AXIOM_EVENT_LOG", str(tmp_path / "events" / "bus_log.jsonl"))

    # Watchlist alerts are a JSON file by default; the checker writes on every poll.
    alerts = AlertStore(path=tmp_path / "alerts.json")
    monkeypatch.setattr("app.data.alerts.alert_store", lambda: alerts)

    # Watchlists moved from one JSON file to a partitioned SQLite table (v22).
    # Point both seams at tmp: the DB would otherwise be the real data_cache one,
    # and the legacy import would read the user's real watchlists into it.
    monkeypatch.setenv("AXIOM_WATCHLISTS_DB", str(tmp_path / "watchlists.db"))
    monkeypatch.setenv("AXIOM_WATCHLISTS_FILE", str(tmp_path / "watchlists.json"))

    # Every store below is created with an explicit path, but a module that calls
    # its factory lazily (the runner's `from .plan import plan_store`) or that
    # reaches for the audit singleton must land in tmp too. The audit store takes
    # an explicit db_path so it joins the per-test database rather than opening
    # the application one.
    audits = AuditStore(db_path=tmp_path / "axiom.db")
    monkeypatch.setattr("app.audit.store.audit_store", lambda: audits)
    monkeypatch.setattr("app.audit.audit_store", lambda: audits, raising=False)

    monkeypatch.setattr("app.agent.experiments.experiment_store", lambda: experiments)
    monkeypatch.setattr("app.agent.journal.trade_journal", lambda: journal)
    monkeypatch.setattr("app.agent.panel.panel_store", lambda: panels)
    # Skills (P1): the user root is WRITABLE, so it must be redirected like any store or
    # a test that writes a skill would land in the user's real data_cache/skills. The
    # builtin root is package-internal and deliberately not redirected (read-only).
    monkeypatch.setenv("AXIOM_SKILLS_ROOT", str(tmp_path / "skills"))
    from app.skills.store import SkillStore as _SkillStore

    _skill_store = _SkillStore(user_dir=tmp_path / "skills", db_path=tmp_path / "axiom.db")
    monkeypatch.setattr("app.skills.store._STORE", _skill_store)

    # Jobs (P2): the scheduler writes rows on every tick, so the store must be isolated
    # like every other SQLite store or the suite would schedule work in the real database.
    from app.jobs.store import JobStore as _JobStore

    _job_store = _JobStore(db_path=tmp_path / "axiom.db")
    monkeypatch.setattr("app.jobs.store._STORE", _job_store)
    monkeypatch.setattr("app.agent.shares.share_store", lambda: shares)
    monkeypatch.setattr("app.memo.memo_store", lambda: memos)
    # P1: the position ledger is SQLite (v23). Both seams are patched: the factory and the
    # module-level singleton, so a handler that resolved it early still lands in tmp.
    from app.portfolio.ledger import LedgerStore as _LedgerStore

    _ledger = _LedgerStore(db_path=str(tmp_path / "axiom.db"))
    monkeypatch.setattr("app.portfolio.ledger._LEDGER", _ledger)
    monkeypatch.setattr("app.portfolio.ledger.ledger_store", lambda: _ledger)
    monkeypatch.setattr("app.agent.plan.plan_store", lambda: plans)
    monkeypatch.setattr("app.agent.plan.session_store", lambda: sessions)
    monkeypatch.setattr("app.agent.store.session_store", lambda: sessions)
    monkeypatch.setattr("app.agent.knowledge.knowledge_store", lambda: learnings)
    # P1-1 DAG: keep plan/run documents + task artifacts under tmp too.
    monkeypatch.setattr("app.agent.plan_executor.dag_store", lambda: dags)
    monkeypatch.setattr("app.agent.plan_executor.DEFAULT_ARTIFACTS_ROOT", tmp_path / "artifacts")
    # Wave 2: runner/plans/morning code does lazy `from .knowledge import
    # EpisodeStore` and instantiates it directly, so patch the class itself
    # (plus the factory) to keep episode writes under tmp too.
    monkeypatch.setattr("app.agent.knowledge.EpisodeStore", lambda path=None: episodes)
    monkeypatch.setattr("app.agent.knowledge.episode_store", lambda: episodes)
    # ...which leaves no way to build a *default* EpisodeStore (runner/morning
    # code imports the class lazily, so swapping the class is what isolates
    # them). Publish the pristine class under a second name for the few tests
    # that must exercise default-path behaviour — the application database plus
    # the one-time legacy import.
    monkeypatch.setattr("app.agent.knowledge.REAL_EPISODE_STORE", EpisodeStore, raising=False)

    for mod_name, names in _FACTORY_TARGETS.items():
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        for name in names:
            if name == "plan_store":
                monkeypatch.setattr(mod, name, lambda: plans)
            elif name == "session_store":
                monkeypatch.setattr(mod, name, lambda: sessions)
            elif name == "knowledge_store":
                monkeypatch.setattr(mod, name, lambda: learnings)

    return {
        "plans": plans,
        "sessions": sessions,
        "learnings": learnings,
        "episodes": episodes,
        "experiments": experiments,
        "journal": journal,
        "panels": panels,
        "shares": shares,
        "memos": memos,
        "dags": dags,
        "ledger": _ledger,
    }
