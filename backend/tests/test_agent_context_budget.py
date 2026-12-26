"""The context-window budget, and the amnesia loop it causes when detection fails.

THE BUG THIS FILE EXISTS FOR. A morning brief kept telling the model "you already ran this exact
experiment" — the model was re-requesting tools it had already run. The cause was not the model: it
was that `detect_context_window` returned `None` for a llama.cpp server reporting `n_ctx` nested
under `meta`, so `_context_budget` fell back to 10_000 CHARACTERS (~4.5k tokens). One brief's market
snapshot is 6_000 chars, so the conversation was over budget before the first tool ran.
`_compact()` then stripped every assistant/result pair on every round, the model lost its own
record, and it re-ran the same tool. The duplicate guard fired, and the message looked like a model
problem.

These tests pin the four things that have to stay true.
"""

from __future__ import annotations

import pytest

from app.agent import config as config_mod
from app.agent import runner as runner_mod


@pytest.fixture(autouse=True)
def _clear_cache():
    """The window probe caches by (base_url, model, auth) — tests must not inherit it."""
    config_mod._context_cache.clear()
    yield
    config_mod._context_cache.clear()


class _Resp:
    def __init__(self, payload: dict, status: int = 200):
        self._payload = payload
        self.status_code = status

    def json(self) -> dict:
        return self._payload


def _fake_get(routes: dict[str, dict]):
    """Route by URL suffix; anything unlisted 404s."""

    def _get(url: str, **_kwargs):
        for suffix, payload in routes.items():
            if url.endswith(suffix):
                return _Resp(payload)
        return _Resp({"error": "not found"}, status=404)

    return _get


# ---------------------------------------------------------------- the actual regression


def test_n_ctx_nested_under_meta_is_detected(monkeypatch):
    """llama.cpp reports `meta: {n_ctx: 262144}` — the shape that was missed.

    Every previously-checked field was absent from that payload, so detection returned None and the
    agent budgeted itself at 4.5k tokens for a 262k-token model.
    """
    monkeypatch.setattr(
        config_mod.http_client,
        "get",
        _fake_get(
            {
                "/v1/models": {
                    "data": [
                        {
                            "id": "qwen3.8-flash-next-iq3_s",
                            "object": "model",
                            "status": {"value": "loaded"},
                            "meta": {"n_ctx": 262144},
                        }
                    ]
                }
            }
        ),
    )
    assert config_mod.detect_context_window("http://127.0.0.1:8080/v1", "qwen3.8-flash-next-iq3_s") == 262144


def test_top_level_n_ctx_is_detected(monkeypatch):
    monkeypatch.setattr(
        config_mod.http_client,
        "get",
        _fake_get({"/v1/models": {"data": [{"id": "m1", "n_ctx": 32768}]}}),
    )
    assert config_mod.detect_context_window("http://x/v1", "m1") == 32768


def test_props_is_consulted_when_the_model_list_has_no_window(monkeypatch):
    """A minimal /v1/models shim reports no window at all; /props has the loaded slot."""
    monkeypatch.setattr(
        config_mod.http_client,
        "get",
        _fake_get(
            {
                "/v1/models": {"data": [{"id": "m1", "object": "model"}]},
                "/props": {"default_generation_settings": {"n_ctx": 16384}},
            }
        ),
    )
    assert config_mod.detect_context_window("http://x/v1", "m1") == 16384


def test_detection_still_returns_none_when_nothing_reports_a_window(monkeypatch):
    monkeypatch.setattr(
        config_mod.http_client,
        "get",
        _fake_get({"/v1/models": {"data": [{"id": "m1", "object": "model"}]}}),
    )
    assert config_mod.detect_context_window("http://x/v1", "m1") is None


# ---------------------------------------------------------------- the budget


class _Cfg:
    """Minimal config stand-in for _context_budget."""

    def __init__(self, provider="custom", window=0):
        self._provider = provider
        self._window = window

    def provider(self) -> str:
        return self._provider

    def base_url(self) -> str:
        return "http://127.0.0.1:1/v1"

    def model(self) -> str:
        return "m1"

    def api_key(self) -> str:
        return ""

    def context_window(self) -> int:
        return self._window


def test_an_explicit_window_overrides_detection(monkeypatch):
    """Stating the window always wins — it beats a heuristic over another program's metadata."""
    monkeypatch.setattr(runner_mod, "detect_context_window", lambda *a, **k: 999_999)
    budget = runner_mod._context_budget(_Cfg(window=8192))
    assert budget == int(8192 * 2.2 * 0.60)


def test_detected_window_scales_the_budget(monkeypatch):
    # Patch on `runner`, not `config`: the runner imports the function BY VALUE, so patching the
    # config module would leave the runner using the original (the same freeze that has bitten the
    # audit store three times).
    monkeypatch.setattr(runner_mod, "detect_context_window", lambda *a, **k: 262144)
    budget = runner_mod._context_budget(_Cfg())
    assert budget == int(262144 * 2.2 * 0.60)
    assert budget > 300_000


def test_the_generic_fallback_can_hold_the_system_prompt_and_a_brief():
    """The old 10_000-char fallback was smaller than one brief's market snapshot (6_000 chars).

    A budget below the fixed messages guarantees compaction can never get under it, so the loop
    below is not hypothetical.
    """
    assert runner_mod.GENERIC_CHAR_FALLBACK >= 25_000
    # `_context_budget_for` returns the FLOORED guess, so it is at least the generic value.
    assert runner_mod._context_budget_for("some-unknown-provider") >= runner_mod.GENERIC_CHAR_FALLBACK


# ---------------------------------------------------------------- the 120k floor


FLOOR_CHARS = int(120_000 * 2.2 * 0.60)


def test_a_guessed_window_is_never_below_120k_tokens():
    """A guess that is too small fails SILENTLY, by deleting the agent's memory.

    `lmstudio: 9000` chars was ~4k tokens -- less than one brief's snapshot. Guesses are now
    floored, because a too-large guess fails loudly (the provider rejects it) while a too-small
    one is invisible until the agent starts claiming it already ran things it has not.
    """
    assert runner_mod.MIN_FALLBACK_WINDOW_TOKENS == 120_000
    for provider in ("lmstudio", "custom", "openai", "unsloth", "gemini", "anthropic", "anything"):
        assert runner_mod._context_budget_for(provider) >= FLOOR_CHARS, provider


def test_the_mock_provider_keeps_its_zero_sentinel():
    """`mock: 0` means "never compact". Flooring it would break every mock-based test."""
    assert runner_mod._context_budget_for("mock") == 0


def test_a_detected_small_window_is_trusted_over_the_fallback(monkeypatch):
    """Detection is truth; the floor is only for guesses.

    A model that really holds 8192 tokens must be trimmed to 8192. Taking max(fallback, detected)
    after raising the floor would hand it a 72k-token budget and overflow every request.
    """
    monkeypatch.setattr(runner_mod, "detect_context_window", lambda *a, **k: 8192)
    budget = runner_mod._context_budget(_Cfg())
    assert budget == int(8192 * 2.2 * 0.60)
    assert budget < runner_mod._context_budget_for("custom")


def test_the_fallback_is_used_only_when_detection_fails(monkeypatch):
    monkeypatch.setattr(runner_mod, "detect_context_window", lambda *a, **k: None)
    assert runner_mod._context_budget(_Cfg()) == runner_mod._context_budget_for("custom")


def test_an_explicit_window_beats_a_small_detected_one(monkeypatch):
    """The operator stating a fact outranks the server's self-report."""
    monkeypatch.setattr(runner_mod, "detect_context_window", lambda *a, **k: 4096)
    budget = runner_mod._context_budget(_Cfg(window=65536))
    assert budget == int(65536 * 2.2 * 0.60)


# ---------------------------------------------------------------- the settings round-trip


def test_context_window_survives_a_later_settings_save(tmp_path, monkeypatch):
    """`update()` rebuilds `self.data` wholesale, so an unlisted key is silently dropped.

    That is the failure mode this whole change guards against: the budget would quietly regress to
    the default on the next time the user pressed Save for some unrelated setting.
    """
    from app.agent.config import AgentConfig

    monkeypatch.setenv("AXIOM_AGENT_CONFIG", str(tmp_path / "config.json"))
    cfg = AgentConfig()
    base = {"provider": cfg.provider(), "base_url": cfg.base_url(), "model": cfg.model()}

    cfg.update({**base, "context_window": 131072})
    assert cfg.context_window() == 131072

    # An unrelated save that never mentions context_window must not clear it.
    cfg.update({**base, "max_rounds": 20})
    assert cfg.context_window() == 131072, "a later save dropped the context window"

    # And it must be on disk, not only in memory.
    assert AgentConfig().context_window() == 131072


def test_context_window_accepts_zero_for_auto(tmp_path, monkeypatch):
    from app.agent.config import AgentConfig

    monkeypatch.setenv("AXIOM_AGENT_CONFIG", str(tmp_path / "config.json"))
    cfg = AgentConfig()
    base = {"provider": cfg.provider(), "base_url": cfg.base_url(), "model": cfg.model()}
    cfg.update({**base, "context_window": 131072})
    cfg.update({**base, "context_window": 0})
    assert cfg.context_window() == 0


def test_the_environment_override_wins_over_the_stored_setting(tmp_path, monkeypatch):
    from app.agent.config import AgentConfig

    monkeypatch.setenv("AXIOM_AGENT_CONFIG", str(tmp_path / "config.json"))
    cfg = AgentConfig()
    base = {"provider": cfg.provider(), "base_url": cfg.base_url(), "model": cfg.model()}
    cfg.update({**base, "context_window": 8192})
    monkeypatch.setenv("AXIOM_CONTEXT_WINDOW", "262144")
    assert cfg.context_window() == 262144


def test_llm_request_timeout_survives_a_later_settings_save(tmp_path, monkeypatch):
    """The per-request timeout is a listed key; an unrelated save must not drop it."""
    from app.agent.config import AgentConfig

    monkeypatch.setenv("AXIOM_AGENT_CONFIG", str(tmp_path / "config.json"))
    cfg = AgentConfig()
    base = {"provider": cfg.provider(), "base_url": cfg.base_url(), "model": cfg.model()}

    assert cfg.llm_request_timeout_s() == 900  # the slow-local-model default
    cfg.update({**base, "llm_request_timeout_s": 1200})
    assert cfg.llm_request_timeout_s() == 1200

    cfg.update({**base, "max_rounds": 20})  # an unrelated save
    assert cfg.llm_request_timeout_s() == 1200, "a later save dropped the LLM timeout"
    assert AgentConfig().llm_request_timeout_s() == 1200


def test_llm_request_timeout_env_override_and_clamp(tmp_path, monkeypatch):
    from app.agent.config import AgentConfig

    monkeypatch.setenv("AXIOM_AGENT_CONFIG", str(tmp_path / "config.json"))
    cfg = AgentConfig()
    base = {"provider": cfg.provider(), "base_url": cfg.base_url(), "model": cfg.model()}
    cfg.update({**base, "llm_request_timeout_s": 1200})

    monkeypatch.setenv("AXIOM_LLM_REQUEST_TIMEOUT", "1800")
    assert cfg.llm_request_timeout_s() == 1800
    monkeypatch.setenv("AXIOM_LLM_REQUEST_TIMEOUT", "999999")
    assert cfg.llm_request_timeout_s() == 3600
    monkeypatch.setenv("AXIOM_LLM_REQUEST_TIMEOUT", "nonsense")
    assert cfg.llm_request_timeout_s() == 900


# ---------------------------------------------------------------- the loop itself


def _msgs(*pairs) -> list[dict]:
    out = [
        {"role": "system", "content": "S" * 100},
        {"role": "user", "content": "B" * 100},
    ]
    for pair in pairs:
        out.extend(pair)
    return out


class _Bare:
    """The pieces of AgentRunner that _compact/_update_ledger actually touch."""

    _compact = runner_mod.AgentRunner._compact
    _update_ledger = runner_mod.AgentRunner._update_ledger
    _duplicate_notice = runner_mod.AgentRunner._duplicate_notice

    def __init__(self, messages, executed=None):
        self.messages = messages
        self._executed = executed or {}
        self._ledger_idx = None
        self.cfg = _Cfg()


def test_compaction_drops_a_duplicate_notice_pair(monkeypatch):
    """A skip is scaffolding, not evidence — it must be droppable.

    Skipped pairs used to be `assistant`+`user`, which the old rule (assistant+result only) could
    never delete, so every skip permanently grew the conversation and forced more compaction.
    """
    notice = _Bare([])._duplicate_notice("backtest", "some cached result")
    msgs = _msgs(
        [{"role": "assistant", "content": '{"tool": {"name": "backtest"}}'}, {"role": "user", "content": notice}],
    )
    runner = _Bare(msgs)
    monkeypatch.setattr(runner_mod, "_context_budget", lambda cfg: 300)
    runner._compact()
    assert not any(note_prefix_in(m) for m in msgs), "the duplicate notice survived compaction"


def note_prefix_in(m: dict) -> bool:
    return str(m.get("content", "")).startswith(runner_mod._DUP_NOTICE_PREFIX)


def test_compaction_still_drops_a_normal_result_pair(monkeypatch):
    msgs = _msgs(
        [{"role": "assistant", "content": "a" * 500}, {"role": "result", "content": "r" * 500}],
    )
    runner = _Bare(msgs)
    monkeypatch.setattr(runner_mod, "_context_budget", lambda cfg: 300)
    runner._compact()
    assert len(msgs) == 2, "the completed experiment was not dropped"


def test_the_system_prompt_and_brief_are_never_dropped(monkeypatch):
    msgs = _msgs(
        [{"role": "assistant", "content": "a" * 900}, {"role": "result", "content": "r" * 900}],
    )
    runner = _Bare(msgs)
    monkeypatch.setattr(runner_mod, "_context_budget", lambda cfg: 10)
    runner._compact()
    assert msgs[0]["role"] == "system"
    assert msgs[1]["role"] == "user"
    assert len(msgs) == 2


# ---------------------------------------------------------------- the guard


def test_catalogue_tools_are_never_skipped_as_duplicates():
    """Their payload IS the answer, and the skip path returns a 400-char excerpt.

    Skipping `available_symbols` meant the model asked for the symbol list, received a fragment, and
    was then refused when it asked again.

    The set is now derived from `app.capabilities.metadata` (P0). The literal this
    replaced also named `tool_calls` and `market_context`, neither of which is a tool —
    so the assertion moved to real names, and `report_status` joined deliberately
    because a skipped poll answers "is the brief done?" with a stale excerpt.
    """
    for name in ("available_symbols", "strategy_catalog", "report_status", "journal_stats"):
        assert name in runner_mod._NEVER_SKIP_DUPLICATES
    assert "tool_calls" not in runner_mod._NEVER_SKIP_DUPLICATES
    assert "market_context" not in runner_mod._NEVER_SKIP_DUPLICATES


def test_the_ledger_is_refreshable_without_compaction():
    """The ledger used to be written only inside _compact(), so between compactions it was stale."""
    executed = {
        '{"args": {}, "name": "available_symbols"}': "x" * 50,
        '{"args": {"symbol": "AAPL"}, "name": "backtest"}': "y" * 50,
    }
    msgs = _msgs()
    runner = _Bare(msgs, executed)
    runner._update_ledger()
    ledger = [m for m in msgs if str(m.get("content", "")).startswith("[LEDGER]")]
    assert len(ledger) == 1
    body = ledger[0]["content"]
    assert "available_symbols" in body
    assert "backtest" in body
    # Calling it again updates in place rather than appending a second ledger.
    executed['{"args": {}, "name": "journal_stats"}'] = "z"
    runner._update_ledger()
    ledgers = [m for m in msgs if str(m.get("content", "")).startswith("[LEDGER]")]
    assert len(ledgers) == 1, "a second ledger was appended"
    assert "journal_stats" in ledgers[0]["content"]


def test_desk_run_time_budget_and_llm_cap_round_trip():
    """P5-2: the wall-clock budget and the optional $ cap survive an unrelated save."""
    from app.agent.config import AgentConfig

    cfg = AgentConfig()
    cfg.update({"desk_run_max_seconds": 120, "llm_monthly_budget_usd": 25})
    assert AgentConfig().desk_run_max_seconds() == 120
    assert AgentConfig().llm_monthly_budget_usd() == 25.0
    AgentConfig().update({"temperature": 0.3})  # unrelated save
    assert AgentConfig().desk_run_max_seconds() == 120
    assert AgentConfig().llm_monthly_budget_usd() == 25.0


def test_desk_run_budget_is_clamped_and_zero_disables_it():
    from app.agent.config import AgentConfig

    cfg = AgentConfig()
    cfg.update({"desk_run_max_seconds": 10**9})
    assert AgentConfig().desk_run_max_seconds() == 7200
    cfg.update({"desk_run_max_seconds": 0})
    assert AgentConfig().desk_run_max_seconds() == 0


def test_desk_rounds_are_their_own_budget_and_survive_an_unrelated_save():
    """A desk run validates every verdict and idea; it must not inherit a chat-sized budget."""
    from app.agent.config import AgentConfig

    cfg = AgentConfig()
    cfg.update({"desk_run_max_rounds": 80})
    assert AgentConfig().desk_run_max_rounds() == 80
    AgentConfig().update({"temperature": 0.2})
    assert AgentConfig().desk_run_max_rounds() == 80
    cfg.update({"desk_run_max_rounds": 10**9})
    assert AgentConfig().desk_run_max_rounds() == 100


def test_the_desk_prompt_demands_full_validation_not_a_three_call_cap():
    from app.agent.desk import DESK_BRIEF

    assert "no three-call cap" in DESK_BRIEF
    assert "walk_forward" in DESK_BRIEF
    assert "monte_carlo" in DESK_BRIEF
    assert "fork_and_run_scenario" in DESK_BRIEF
    assert "Evidence Trail for TICKER:" in DESK_BRIEF
    # The old cap is what made the desk skip backtests.
    assert "At most 3 tool calls per idea" not in DESK_BRIEF
