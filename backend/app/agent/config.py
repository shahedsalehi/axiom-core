"""Provider configuration for the Research Agent.

Keys/base URLs are stored locally (data_cache/agent/config.json) so they can
also be set from the Settings panel; environment variables are honoured as a
fallback / override when values are blank.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from ..core.io_utils import atomic_write_text
from ..data import http_client

log = logging.getLogger("axiom.agent")

DEFAULT_CONFIG_FILE = Path(__file__).resolve().parent.parent.parent / "data_cache" / "agent" / "config.json"

# Path override seam, mirroring AXIOM_DATABASE_URL for the database. It is read at
# call time rather than import time on purpose: AgentConfig is imported by value in
# several modules, and test modules bind it before any fixture runs, so an
# import-time default would let those callers write the real config.json (and its
# API keys) during a test run.
AGENT_CONFIG_ENV = "AXIOM_AGENT_CONFIG"

#: Optional cheap target for reflection/summarisation calls (see
#: ``AgentConfig.quick_config``). Env wins over the stored value, like every other
#: agent setting.
QUICK_PROVIDER_ENV = "AXIOM_QUICK_PROVIDER"
QUICK_MODEL_ENV = "AXIOM_QUICK_MODEL"


def default_config_file() -> Path:
    """The config path to use: the AXIOM_AGENT_CONFIG override, else the default."""
    override = os.environ.get(AGENT_CONFIG_ENV, "").strip()
    return Path(override) if override else DEFAULT_CONFIG_FILE

# Providers that speak the OpenAI-compatible /v1/models protocol where we can
# auto-detect the real context window (LM Studio, Ollama, llama.cpp).
LOCAL_OPENAI_PROVIDERS = ("lmstudio", "ollama", "llamacpp", "unsloth", "custom")

# Auto-detection results are cached briefly so the Settings UI / runners don't
# spam the local server on every request. Successes are cached longer than
# failures (a failed probe just means "unknown" right now).
_context_cache: dict[str, tuple[int | None, float]] = {}  # model -> (value, expiry ts)
_CONTEXT_CACHE_TTL = 1800.0     # successful detection: keep for 30 min
_CONTEXT_FAILURE_TTL = 300.0    # failures/unreachable: short 5 min TTL


def detect_context_window(base_url: str, model: str, timeout: float = 4.0, api_key: str = "") -> int | None:
    """Query a local OpenAI-compatible server for the model's context window
    (tokens). Returns None when unknown/unreachable.

    Two protocols are tried:
    - `/v1/models` (Ollama, llama.cpp, Unsloth Studio): fields `context_length` /
      `context_window` / `max_context_length` / `native_context_length` on model
      metadata. Unsloth Studio requires a bearer token and reports the *loaded*
      KV-cache size in ``context_length`` (e.g. 147712 for Qwen 3 27B @ 140k).
    - `/api/v0/models` (LM Studio): richer metadata with `max_context_length`
      (model limit) and `loaded_context_length` (current KV cache slot, the
      binding constraint — used when present).

    ``api_key`` is sent as ``Authorization: Bearer`` when provided (Unsloth
    enforces it; other local servers ignore it). Matching is fuzzy so
    ``qwen3.8-27b`` in config correctly resolves to
    ``unsloth/Qwen3.8-27B-GGUF`` on the server.
    """
    # Cache key includes whether auth was used — an unauthenticated 401
    # must not poison a later authenticated probe for the same base/model.
    key = f"{base_url}|{model}|{bool(api_key)}"
    now = time.time()
    if key in _context_cache:
        cached, expiry = _context_cache[key]
        if expiry > now:
            return cached

    def _remember(val: int | None) -> int | None:
        ttl = _CONTEXT_CACHE_TTL if val is not None else _CONTEXT_FAILURE_TTL
        _context_cache[key] = (val, now + ttl)
        return val

    def _as_positive_int(value: Any) -> int | None:
        """Coerce a reported context length, tolerating numeric strings/floats
        (LM Studio/Ollama/Unsloth don't always emit a plain int)."""
        try:
            i = int(float(value)) if isinstance(value, str) and "." in value else int(value)
        except (TypeError, ValueError):
            return None
        return i if i > 0 else None

    def _extract_window(m: dict) -> int | None:
        # Prefer the *currently loaded* KV cache size over the model's hard max.
        # LM Studio uses loaded_context_length; Unsloth uses context_length when
        # loaded==true (e.g. 147712), with max_context_length as the hard limit.
        for field in ("loaded_context_length", "context_length", "context_window", "max_context_length", "native_context_length"):
            v = _as_positive_int(m.get(field))
            if v is not None:
                return v

        # llama.cpp (and any server that reports the *loaded* slot) uses `n_ctx`.
        # This was the reason a 262144-token Qwen server was treated as 10k chars:
        # every field above was absent, so detection returned None and the agent
        # compacted itself into amnesia on every round -- which is what produced
        # the "you already ran this experiment" loop. `n_ctx` is the loaded
        # window, so it belongs FIRST among the loaded-slot readings.
        for field in ("n_ctx", "n_ctx_loaded", "n_ctx_train"):
            v = _as_positive_int(m.get(field))
            if v is not None:
                return v

        # Many servers nest the real metadata one level down: llama.cpp puts it
        # in `meta`, others use `config` / `details` / `architecture`. A
        # top-level-only search silently reported "unknown" for all of them.
        for container in ("meta", "config", "details", "architecture", "status", "model"):
            nested = m.get(container)
            if isinstance(nested, dict):
                for field in ("n_ctx", "loaded_context_length", "context_length", "context_window", "max_context_length", "native_context_length"):
                    v = _as_positive_int(nested.get(field))
                    if v is not None:
                        return v
        return None

    def _norm(s: str) -> str:
        return str(s or "").strip().lower()

    def _fuzzy_match(cfg_id: str, server_id: str) -> bool:
        a, b = _norm(cfg_id), _norm(server_id)
        if not a or not b:
            return False
        # direct substring either way, handles "qwen3.8-27b" vs "unsloth/Qwen3.8-27B-GGUF"
        return a in b or b in a

    first_url = base_url.split(",")[0].strip() if "," in base_url else base_url.strip()
    base = first_url.rstrip("/")
    # OpenAI-compatible servers expose /v1/models; when base already ends
    # with /v1 the correct path is base + /models (not base + /v1/models).
    # Keep both forms to tolerate custom base_urls without trailing /v1.
    if base.endswith("/v1"):
        candidates = [f"{base}/models", f"{base[:-3]}/api/v0/models", f"{base}/v1/models"]
    else:
        candidates = [f"{base}/v1/models", f"{base}/models"]

    headers: dict[str, str] = {"User-Agent": "AxiomTrading/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def _from_props() -> int | None:
        """llama.cpp's canonical window endpoint.

        `/props` reports the ACTUAL loaded slot as
        `default_generation_settings.n_ctx`, which is the binding constraint and is
        present even when the model list omits it. Cheap, and it answers the exact
        question the char budget needs.
        """
        root = base[:-3] if base.endswith("/v1") else base
        for path in (f"{root}/props", f"{base}/props"):
            try:
                r = http_client.get(path, timeout=timeout, headers=headers)
                if r.status_code != 200:
                    continue
                body = r.json()
                for container in ("default_generation_settings", "generation_settings", "settings"):
                    nested = body.get(container)
                    if isinstance(nested, dict):
                        v = _as_positive_int(nested.get("n_ctx"))
                        if v is not None:
                            return v
                v = _as_positive_int(body.get("n_ctx"))
                if v is not None:
                    return v
            except Exception:  # noqa: BLE001
                continue
        return None

    for url in candidates:
        try:
            r = http_client.get(url, timeout=timeout, headers=headers)
            if r.status_code != 200:
                continue
            data = r.json().get("data", [])
            if not isinstance(data, list) or not data:
                continue

            # 1) exact match (case-sensitive)
            for m in data:
                if m.get("id") == model:
                    w = _extract_window(m)
                    if w is not None:
                        return _remember(w)

            # 2) exact case-insensitive
            ml = _norm(model)
            for m in data:
                if _norm(m.get("id")) == ml:
                    w = _extract_window(m)
                    if w is not None:
                        return _remember(w)

            # 3) fuzzy substring — prefer loaded models
            fuzzy_candidates: list[tuple[bool, dict]] = []
            for m in data:
                sid = str(m.get("id") or "")
                if _fuzzy_match(model, sid):
                    # also try display_name as fallback (some servers put friendly name there)
                    fuzzy_candidates.append((bool(m.get("loaded")), m))
                elif _fuzzy_match(model, str(m.get("display_name") or "")):
                    fuzzy_candidates.append((bool(m.get("loaded")), m))
            # loaded first, then largest window
            fuzzy_candidates.sort(key=lambda x: (x[0], _extract_window(x[1]) or 0), reverse=True)
            for _, m in fuzzy_candidates:
                w = _extract_window(m)
                if w is not None:
                    return _remember(w)

            # 4) fallback: any loaded model (single-model servers where config uses alias)
            loaded = [m for m in data if m.get("loaded")]
            if loaded:
                # pick the loaded model with the largest reported window
                best = max(loaded, key=lambda m: _extract_window(m) or 0)
                w = _extract_window(best)
                if w is not None:
                    return _remember(w)

            # 5) last resort: largest window among all listed models
            best_any = max(data, key=lambda m: _extract_window(m) or 0)
            w = _extract_window(best_any)
            if w is not None:
                return _remember(w)
        except Exception:  # noqa: BLE001
            log.debug("Context detection failed for %s", url)

    # The model list may carry no window at all (llama.cpp before v2, or a
    # minimal /v1/models shim). /props reports the loaded slot directly.
    w = _from_props()
    if w is not None:
        return _remember(w)
    return _remember(None)

# Fixed presets (model/base_url hints) per provider. base_url stays blank for
# cloud providers (their native endpoints) and filled for local OpenAI-compatible
# servers (Ollama, LM Studio, llama.cpp).
PROVIDERS: dict[str, dict[str, Any]] = {
    "anthropic": {
        "label": "Anthropic (Claude)",
        "api": "anthropic",
        "base_url": "",
        "model": "claude-sonnet-4-20250514",
        "env_key": "ANTHROPIC_API_KEY",
    },
    "openai": {
        "label": "OpenAI",
        "api": "openai",
        "base_url": "",
        "model": "gpt-4o-mini",
        "env_key": "OPENAI_API_KEY",
    },
    "gemini": {
        "label": "Google Gemini",
        "api": "gemini",
        "base_url": "",
        "model": "gemini-2.0-flash",
        "env_key": "GEMINI_API_KEY",
    },
    "openrouter": {
        "label": "OpenRouter (cloud)",
        "api": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "openai/gpt-4o-mini",
        "env_key": "OPENROUTER_API_KEY",
        "max_tokens": 16384,
    },
    "opencode": {
        "label": "OpenCode Zen (cloud)",
        "api": "openai",
        "base_url": "https://opencode.ai/zen/v1",
        "model": "claude-sonnet-4",
        "env_key": "OPENCODE_API_KEY",
        "max_tokens": 16384,
    },
    "opencode_go": {
        "label": "OpenCode Go (cloud)",
        "api": "openai",
        "base_url": "https://opencode.ai/zen/go/v1",
        "model": "deepseek-v4.1-flash",
        "env_key": "OPENCODE_API_KEY",
        "max_tokens": 16384,
    },
    "ollama": {
        "label": "Ollama (local)",
        "api": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "llama3.3",
        "env_key": "",
        "max_tokens": 16384,
    },
    "lmstudio": {
        "label": "LM Studio (local)",
        "api": "openai",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "env_key": "",
        "max_tokens": 16384,
    },
    "llamacpp": {
        "label": "llama.cpp server (local)",
        "api": "openai",
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "local-model",
        "env_key": "",
        "max_tokens": 16384,
    },
    "unsloth": {
        "label": "Unsloth Studio (local)",
        "api": "openai",
        "base_url": "http://127.0.0.1:8888/v1",
        "model": "qwen3.8-27b",
        "env_key": "",
        # Unsloth Studio enforces bearer auth on its OpenAI-compatible API;
        # a UI-stored key must be sent even though there is no env var.
        "key_optional": True,
        "max_tokens": 16384,
    },
    "custom": {
        "label": "Custom OpenAI-compatible (local)",
        "api": "openai",
        "base_url": "",
        "model": "local-model",
        "env_key": "",
        "key_optional": True,
        "max_tokens": 16384,
    },
    "mock": {
        "label": "Simulated agent (dry-run)",
        "api": "mock",
        "base_url": "",
        "model": "mock-1",
        "env_key": "",
    },
}


def _coerce_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _stored_or_cleared(patch: dict[str, Any], key: str, prev: dict[str, Any]) -> str:
    """String setting resolution: the patch wins when present (an explicit ""
    or None clears a stored value instead of silently keeping it); otherwise
    the stored value is kept (D19)."""
    if key in patch:
        v = patch[key]
        return "" if v is None else str(v).strip()
    return str(prev.get(key) or "").strip()


class AgentConfig:
    """Persistent agent configuration (safe to edit from the UI)."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else default_config_file()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data = self._load()

    def _load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                return json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                pass
        return {"provider": "mock", "api_key": "", "base_url": "", "model": "", "temperature": 0.4, "max_rounds": 16, "econ_report_max_tool_calls": 30, "max_tokens": 16384, "hitl": False, "finnhub_api_key": "", "alphavantage_api_key": "", "marketaux_api_key": "", "serper_api_key": "", "brave_api_key": "", "alpaca_api_key": "", "alpaca_secret_key": "", "alpaca_paper": True, "alpaca_auto_execute": False, "tts_voice": "en-US-GuyNeural"}

    def _save(self) -> None:
        # Back up the previous config so a corrupt rewrite can never destroy
        # the last good copy (D19).
        if self.path.exists():
            try:
                self.path.with_suffix(self.path.suffix + ".bak").write_bytes(self.path.read_bytes())
            except OSError:
                pass
        atomic_write_text(self.path, json.dumps(self.data, indent=2), encoding="utf-8")

    def provider(self) -> str:
        return self.data.get("provider", "mock")

    def preset(self) -> dict[str, Any]:
        return PROVIDERS.get(self.provider(), PROVIDERS["mock"])

    def api_key(self) -> str:
        # provider-aware: local servers (ollama/lmstudio/llamacpp/unsloth) have no
        # env_key and never use an API key, so never report a stale one (e.g. a
        # leftover Gemini key) even if one is stored in config. The "custom"
        # provider also has no env_key but marks key_optional so a UI-stored key
        # is returned when one was provided.
        env_key = self.preset().get("env_key") or ""
        if not env_key:
            if self.preset().get("key_optional"):
                return (self.data.get("api_key") or "").strip()
            return ""
        val = (self.data.get("api_key") or "").strip()
        if val:
            return val
        return os.environ.get(env_key, "") or ""

    def base_url(self) -> str:
        return (self.data.get("base_url") or "").strip() or self.preset()["base_url"]

    # --- the cheap-reflection seam -------------------------------------------
    #
    # Post-hoc reflection ("review your own idea now the outcome is known") is a
    # one-paragraph summarisation task. Running it on the main provider means a
    # premium model is paid for a job a local one does as well, so it gets its own
    # optional target. Unset = the main config, so existing behaviour is unchanged.

    def quick_provider(self) -> str:
        override = (os.environ.get(QUICK_PROVIDER_ENV) or "").strip()
        if override:
            return override
        return (self.data.get("quick_provider") or "").strip() or self.provider()

    def quick_model(self) -> str:
        override = (os.environ.get(QUICK_MODEL_ENV) or "").strip()
        if override:
            return override
        return (self.data.get("quick_model") or "").strip() or self.model()

    def quick_base_url(self) -> str:
        configured = (self.data.get("quick_base_url") or "").strip()
        if configured:
            return configured
        # Only inherit the main base_url when the quick target IS the main provider;
        # otherwise the preset's own default is what the user meant.
        if self.quick_provider() == self.provider():
            return self.base_url()
        return PROVIDERS.get(self.quick_provider(), {}).get("base_url", "")

    def quick_api_key(self) -> str:
        """The key for the quick target.

        Only reuse the stored main key when the quick target is the *same provider* —
        sending one provider's credential to another would be a leak, and every
        local server needs no key at all.
        """
        if self.quick_provider() != self.provider():
            preset = PROVIDERS.get(self.quick_provider(), {})
            if not preset.get("env_key"):
                return ""
            return os.environ.get(preset["env_key"], "") or ""
        return self.api_key()

    def quick_configured(self) -> bool:
        """True when a *separate* cheap target is set (i.e. the seam is in use)."""
        return (
            self.quick_provider() != self.provider()
            or self.quick_model() != self.model()
            or self.quick_base_url() != self.base_url()
        )

    def quick_config(self) -> Any:
        """A config object for cheap calls: the main one, or a stand-in for the target.

        Returns something ``make_client`` accepts. ``MemberConfig`` is the natural
        carrier because it is the existing "config for one call" type and does not
        touch ``config.json``.
        """
        if not self.quick_configured():
            return self
        return MemberConfig(
            provider=self.quick_provider(),
            model=self.quick_model(),
            base_url=self.quick_base_url(),
            api_key=self.quick_api_key(),
            temperature=self.temperature(),
            max_rounds=1,
            # A different provider must never inherit this provider's credential.
            # The fallback reads the global config.json directly, so leaving it on
            # would attach the main key to the quick target.
            inherit_global_key=False,
        )

    def model(self) -> str:
        return (self.data.get("model") or "").strip() or self.preset()["model"]

    def temperature(self) -> float:
        try:
            return float(self.data.get("temperature", 0.5))
        except (TypeError, ValueError):
            return 0.5

    def max_rounds(self) -> int:
        try:
            return max(1, min(int(self.data.get("max_rounds", 16)), 100))
        except (TypeError, ValueError):
            return 16

    def llm_request_timeout_s(self) -> int:
        """Read timeout for one LLM request, in seconds.

        The old 240s hard-coded cap cut off legitimate local-model calls: a 27B
        model answering a ~46k-token prompt can spend longer than four minutes
        before it emits anything, and three read timeouts in a row failed the
        whole research run. A local model's constraint is time, not dollars.
        900s (15 minutes) leaves room for a 16k-token completion; the
        `AXIOM_LLM_REQUEST_TIMEOUT` env var overrides the stored setting, and
        ``update()`` preserves it across unrelated settings saves.
        """
        raw = (
            os.environ.get("AXIOM_LLM_REQUEST_TIMEOUT")
            or self.data.get("llm_request_timeout_s")
            or 900
        )
        try:
            value = int(float(str(raw).strip()))
        except (TypeError, ValueError):
            value = 900
        return max(10, min(value, 3600))

    def context_window(self) -> int:
        """The model's context window in TOKENS, or 0 for "detect it".

        An explicit override exists because auto-detection is a heuristic over
        another program's metadata, and when it fails the consequence is silent and
        severe: `_context_budget` falls back to a tiny char budget, compaction then
        strips the agent's own tool history every round, and the model re-runs
        experiments it already ran. That failure looks like a model problem, not a
        configuration one, so there has to be a way to state the truth.

        Read from `AXIOM_CONTEXT_WINDOW` first (so a container can set it), then
        the settings file. Clamped to 512..10_000_000 tokens.
        """
        raw = os.environ.get("AXIOM_CONTEXT_WINDOW") or self.data.get("context_window") or 0
        try:
            n = int(float(str(raw).strip()))
        except (TypeError, ValueError):
            return 0
        if n <= 0:
            return 0
        return max(512, min(n, 10_000_000))

    def desk_run_max_seconds(self) -> int:
        """Wall-clock budget for one Desk Run (plan P5-2).

        The owner runs a local model, so the binding constraint is **time**, not dollars. When
        the budget expires the loop stops calling tools and asks for the report with what it has,
        so a slow model produces a shorter brief instead of a hang. 0 disables the budget.
        """
        try:
            value = int(self.data.get("desk_run_max_seconds", 3600))
        except (TypeError, ValueError):
            value = 3600
        return max(0, min(value, 7200))

    def desk_run_max_rounds(self) -> int:
        """Tool-round budget for a Desk Run, separate from the general `max_rounds`.

        A comprehensive desk run validates every position verdict and every new idea with
        backtests, walk-forwards, Monte Carlo and news. That is deliberately more work than a
        chat turn, so it gets its own budget instead of silently inheriting a small one.
        """
        try:
            value = int(self.data.get("desk_run_max_rounds", 60))
        except (TypeError, ValueError):
            value = 60
        return max(1, min(value, 100))

    def telegram_session_ttl_hours(self) -> float:
        """How long one Telegram chat session stays live (review: bot sessions).

        A live session continues on every message; after the TTL the next message starts a new one
        (and `/resume <id>` can reopen an older one). 24 h is a day of conversation; the floor
        prevents a zero that would silently start a new session on every message.
        """
        try:
            value = float(self.data.get("telegram_session_ttl_hours", 24) or 24)
        except (TypeError, ValueError):
            value = 24.0
        return max(1.0, min(value, 720.0))

    def llm_monthly_budget_usd(self) -> float:
        """Monthly threshold for starting scheduled editorial stock research (zero disables it)."""
        try:
            value = float(self.data.get("llm_monthly_budget_usd", 0) or 0)
        except (TypeError, ValueError):
            value = 0.0
        return value if 0 < value < float("inf") else 0.0

    def econ_report_max_tool_calls(self) -> int:
        """How many tool calls an economy report may make. Default 30.

        Separate from `max_rounds` because the report is a different shape of work: a bounded
        investigation over a fixed five-tool set, where the natural limit is how many calls it
        may make rather than how many conversational rounds it may take. Clamped, because a
        typo in the settings field should not let a report run for an hour.
        """
        try:
            return max(1, min(int(self.data.get("econ_report_max_tool_calls", 30)), 200))
        except (TypeError, ValueError):
            return 30

    def max_tokens(self) -> int:
        """Output token cap per LLM call. Preset default (16384 for local
        servers, so thinking models don't burn the whole budget on
        reasoning_content and cut the report mid-sentence)."""
        preset = self.preset()
        preset_default = int(preset.get("max_tokens") or 16384)
        val = self.data.get("max_tokens")
        if val is None or val == "":
            return preset_default
        try:
            return max(256, min(int(val), 131072))
        except (TypeError, ValueError):
            return preset_default

    def hitl_gates(self) -> bool:
        """Human-in-the-loop gates (#21): pause before expensive tools."""
        return bool(self.data.get("hitl", False))

    def parallel_read_tools(self) -> bool:
        """Run a round's independent read-only calls concurrently (P0). Default on.

        An optimisation, so it degrades to the sequential path when off, and a round
        with fewer than two eligible calls never engages the pool at all.
        """
        return bool(self.data.get("parallel_read_tools", True))

    def skills_enabled(self) -> bool:
        """Include the skill catalogue in the system prompt and offer the skill tools."""
        return bool(self.data.get("skills_enabled", True))

    def skills_max_chars(self) -> int:
        """Character budget for the level-0 skill catalogue (P1). Clamped, not trusted.

        0 disables the catalogue while keeping the tools; a huge value would undo the
        context-budget work, so the ceiling is deliberate.
        """
        return max(0, min(_coerce_int(self.data.get("skills_max_chars", 1200), 1200), 20_000))

    def self_config(self) -> str:
        """What the agent may change about Axiom itself (P3).

        An ordered ladder: ``off`` < ``skills`` < ``jobs`` < ``code``. Default ``jobs`` —
        the agent can write its own procedures and schedule work, but cannot touch plugin
        code. Clamped to the known vocabulary rather than trusted, because a typo here
        would either lock the agent out or hand it ``code``.
        """
        from ..capabilities.policy import SELF_CONFIG_LEVELS

        raw = str(self.data.get("self_config") or "jobs").strip().lower()
        return raw if raw in SELF_CONFIG_LEVELS else "jobs"

    def self_config_approval(self) -> str:
        """When a self-configuration change needs a human: ``code`` (default) | all | none."""
        from ..capabilities.policy import APPROVAL_MODES

        raw = str(self.data.get("self_config_approval") or "code").strip().lower()
        return raw if raw in APPROVAL_MODES else "code"

    def tts_voice(self) -> str:
        """TTS voice for the voice briefing (feature #15). Edge-tts voice name."""
        return str(self.data.get("tts_voice") or "en-US-GuyNeural").strip() or "en-US-GuyNeural"

    def dag_enabled(self) -> bool:
        """Plan-as-Contract DAG executor (P1-1). Off by default; enable with
        AXIOM_DAG_ENABLED=1. Stored config never overrides the env flag."""
        try:
            from ..core.config import load_settings

            return bool(load_settings().dag_enabled)
        except Exception:  # noqa: BLE001
            return os.environ.get("AXIOM_DAG_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")

    def finnhub_api_key(self) -> str:
        """Optional news/sentiment API key (Finnhub). Settings page or env."""
        return (self.data.get("finnhub_api_key") or "").strip() or os.environ.get("FINNHUB_API_KEY", "").strip()

    def alphavantage_api_key(self) -> str:
        return (self.data.get("alphavantage_api_key") or "").strip() or os.environ.get("ALPHAVANTAGE_API_KEY", "").strip()

    def marketaux_api_key(self) -> str:
        return (self.data.get("marketaux_api_key") or "").strip() or os.environ.get("MARKETAUX_API_KEY", "").strip()

    def serper_api_key(self) -> str:
        return (self.data.get("serper_api_key") or "").strip() or os.environ.get("SERPER_API_KEY", "").strip()

    def brave_api_key(self) -> str:
        return (self.data.get("brave_api_key") or "").strip() or os.environ.get("BRAVE_API_KEY", "").strip()

    def alpaca_api_key(self) -> str:
        """The PAPER key (kept as the historical name; ``alpaca_key_for`` is the real API)."""
        return self.alpaca_key_for(True)

    def alpaca_secret_key(self) -> str:
        """The PAPER secret (kept as the historical name; see ``alpaca_secret_for``)."""
        return self.alpaca_secret_for(True)

    def alpaca_key_for(self, paper: bool = True) -> str:
        """The key for one mode. Paper falls back to the legacy single pair.

        Alpaca issues **different** credentials for paper and live, so one key pair cannot serve
        both (plan P4-1). The legacy ``alpaca_api_key`` is read as the paper key, which is what it
        always was in practice.
        """
        if paper:
            stored = self.data.get("alpaca_paper_key") or self.data.get("alpaca_api_key")
            return (stored or "").strip() or os.environ.get("ALPACA_API_KEY", "").strip()
        return (self.data.get("alpaca_live_key") or "").strip() or os.environ.get("ALPACA_LIVE_API_KEY", "").strip()

    def alpaca_secret_for(self, paper: bool = True) -> str:
        if paper:
            stored = self.data.get("alpaca_paper_secret") or self.data.get("alpaca_secret_key")
            return (stored or "").strip() or os.environ.get("ALPACA_SECRET_KEY", "").strip()
        return (self.data.get("alpaca_live_secret") or "").strip() or os.environ.get("ALPACA_LIVE_SECRET_KEY", "").strip()

    def alpaca_configured(self, paper: bool = True) -> bool:
        return bool(self.alpaca_key_for(paper) and self.alpaca_secret_for(paper))

    def alpaca_paper(self) -> bool:
        return bool(self.data.get("alpaca_paper", True))

    def alpaca_auto_execute(self) -> bool:
        """When True, the research agent MAY place PAPER orders for its own
        validated trade ideas via the alpaca_place_order tool."""
        return bool(self.data.get("alpaca_auto_execute", False)) and bool(self.alpaca_api_key() and self.alpaca_secret_key())

    def alpaca_live_enabled(self) -> bool:
        """Whether LIVE orders are allowed at all.

        Off by default and deliberately separate from ``alpaca_paper``: flipping the paper
        flag in a settings form is one mistake away from a live order, whereas live trading
        needs the arming ritual from the plan (P4-2). Until then every live order path
        answers 403 instead of sending.
        """
        return bool(self.data.get("alpaca_live_enabled", False))

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        provider = str(patch.get("provider") or self.provider())
        if provider not in PROVIDERS:
            raise ValueError(f"Unknown provider '{provider}'")
        preset = PROVIDERS[provider]
        prev = self.data
        self.data = {
            "provider": provider,
            "api_key": _stored_or_cleared(patch, "api_key", prev),
            # Absent means "leave it alone"; an explicit "" means "use the preset default".
            # The difference matters: a partial save (the agent's `config_set`, a script,
            # a form that only changes one field) used to wipe a custom base_url back to
            # the preset's 127.0.0.1 — which then cannot work at all from a container.
            "base_url": (
                str(patch["base_url"] or "").strip()
                if "base_url" in patch
                else str(prev.get("base_url") or "").strip()
            ),
            "model": (
                str(patch["model"] or "").strip()
                if "model" in patch
                else str(prev.get("model") or "").strip()
            ),
            "temperature": _coerce_float(patch.get("temperature", prev.get("temperature", 0.5)), 0.5),
            "max_rounds": _coerce_int(patch.get("max_rounds", prev.get("max_rounds", 16)), 16),
            # Per-request LLM read timeout. Listed here or an unrelated settings save
            # silently drops it and the old 240s behaviour returns. The getter clamps.
            "llm_request_timeout_s": _coerce_int(
                patch.get(
                    "llm_request_timeout_s", prev.get("llm_request_timeout_s", 900)
                ),
                900,
            ),
            # Preserved through every save. `update()` rebuilds `self.data` wholesale, so a key
            # that is not listed here is silently DROPPED on the next settings write -- and then
            # the char budget silently falls back to the tiny default again.
            "context_window": _coerce_int(
                patch.get("context_window", prev.get("context_window", 0)), 0
            ),
            # The economy report's own budget (see econ_report_max_tool_calls).
            "econ_report_max_tool_calls": _coerce_int(
                patch.get(
                    "econ_report_max_tool_calls",
                    prev.get("econ_report_max_tool_calls", 30),
                ),
                30,
            ),
            # P5-2: the run budget is wall-clock, not dollars (the owner runs a local model).
            "desk_run_max_seconds": _coerce_int(
                patch.get("desk_run_max_seconds", prev.get("desk_run_max_seconds", 3600)), 3600
            ),
            # A desk run is the research deliverable: it must outlive a chat turn's round budget.
            "desk_run_max_rounds": _coerce_int(
                patch.get("desk_run_max_rounds", prev.get("desk_run_max_rounds", 60)), 60
            ),
            # Telegram chat continuity: a live session expires after this many hours.
            "telegram_session_ttl_hours": _coerce_int(
                patch.get(
                    "telegram_session_ttl_hours",
                    prev.get("telegram_session_ttl_hours", 24),
                ),
                24,
            ),
            "llm_monthly_budget_usd": patch.get(
                "llm_monthly_budget_usd", prev.get("llm_monthly_budget_usd", 0)
            ),
            "max_tokens": patch.get("max_tokens", prev.get("max_tokens", "")),
            "hitl": bool(patch.get("hitl", prev.get("hitl", False))),
            # P0: batch a round's independent read-only tool calls. Preserved through
            # every save for the same reason as `context_window` — `update()` rebuilds
            # `self.data` wholesale and an unlisted key is silently dropped.
            "parallel_read_tools": bool(
                patch.get("parallel_read_tools", prev.get("parallel_read_tools", True))
            ),
            # P1: the skill catalogue. Same rule as every other key here — unlisted means
            # silently dropped on the next settings save.
            "skills_enabled": bool(patch.get("skills_enabled", prev.get("skills_enabled", True))),
            "skills_max_chars": _coerce_int(
                patch.get("skills_max_chars", prev.get("skills_max_chars", 1200)), 1200
            ),
            # P3: the self-configuration ladder and its approval mode. Preserved through
            # every save like every other key — an unlisted key is silently dropped.
            "self_config": str(
                patch.get("self_config", prev.get("self_config", "jobs")) or "jobs"
            ).strip().lower(),
            "self_config_approval": str(
                patch.get("self_config_approval", prev.get("self_config_approval", "code"))
                or "code"
            ).strip().lower(),
            # Optional cheap target for reflection (see quick_config). Blank = use
            # the main provider, which is the historical behaviour.
            "quick_provider": (patch.get("quick_provider", prev.get("quick_provider", "")) or "").strip(),
            "quick_model": (patch.get("quick_model", prev.get("quick_model", "")) or "").strip(),
            "quick_base_url": (patch.get("quick_base_url", prev.get("quick_base_url", "")) or "").strip(),
            "finnhub_api_key": _stored_or_cleared(patch, "finnhub_api_key", prev),
            "alphavantage_api_key": _stored_or_cleared(patch, "alphavantage_api_key", prev),
            "marketaux_api_key": _stored_or_cleared(patch, "marketaux_api_key", prev),
            "serper_api_key": _stored_or_cleared(patch, "serper_api_key", prev),
            "brave_api_key": _stored_or_cleared(patch, "brave_api_key", prev),
            "alpaca_api_key": _stored_or_cleared(patch, "alpaca_api_key", prev),
            "alpaca_secret_key": _stored_or_cleared(patch, "alpaca_secret_key", prev),
            # P4-1: separate credentials per mode. Alpaca issues different keys for paper and
            # live, so a single pair cannot serve both. Listed here or a settings save drops them.
            "alpaca_paper_key": _stored_or_cleared(patch, "alpaca_paper_key", prev),
            "alpaca_paper_secret": _stored_or_cleared(patch, "alpaca_paper_secret", prev),
            "alpaca_live_key": _stored_or_cleared(patch, "alpaca_live_key", prev),
            "alpaca_live_secret": _stored_or_cleared(patch, "alpaca_live_secret", prev),
            "alpaca_paper": bool(patch.get("alpaca_paper", prev.get("alpaca_paper", True))),
            "alpaca_auto_execute": bool(patch.get("alpaca_auto_execute", prev.get("alpaca_auto_execute", False))),
            # Live trading stays off until the arming ritual exists (P4). Listed here so a
            # settings save cannot silently drop it (same trap as context_window).
            "alpaca_live_enabled": bool(patch.get("alpaca_live_enabled", prev.get("alpaca_live_enabled", False))),
            # Notifications (plan P3-3). Listed here or a settings save silently drops them.
            "notify_channel": str(patch.get("notify_channel", prev.get("notify_channel", "none")) or "none").strip().lower(),
            "telegram_bot_token": _stored_or_cleared(patch, "telegram_bot_token", prev),
            "telegram_chat_id": str(patch.get("telegram_chat_id", prev.get("telegram_chat_id", "")) or "").strip(),
            "notify_webhook_url": _stored_or_cleared(patch, "notify_webhook_url", prev),
            "notify_ntfy_topic": str(patch.get("notify_ntfy_topic", prev.get("notify_ntfy_topic", "")) or "").strip(),
            # Telegram webhook secret (plan P3-4): without it the callback endpoint refuses.
            "telegram_webhook_secret": _stored_or_cleared(patch, "telegram_webhook_secret", prev),
            "tts_voice": (patch.get("tts_voice") or prev.get("tts_voice") or "en-US-GuyNeural").strip() or "en-US-GuyNeural",
        }
        # keep blank fields at the preset defaults when switching providers
        if not self.data["base_url"]:
            self.data["base_url"] = preset["base_url"]
        if not self.data["model"]:
            self.data["model"] = preset["model"]
        self._save()
        return self.public(include_key=True)

    def public(self, include_key: bool = False) -> dict[str, Any]:
        p = self.preset()
        return {
            "provider": self.data.get("provider", "mock"),
            "provider_label": p["label"],
            "providers": {k: v["label"] for k, v in PROVIDERS.items()},
            "api": p["api"],
            "base_url": self.base_url(),
            "model": self.model(),
            "temperature": self.temperature(),
            "max_rounds": self.max_rounds(),
            "llm_request_timeout_s": self.llm_request_timeout_s(),
            "context_window": self.context_window(),
            "econ_report_max_tool_calls": self.econ_report_max_tool_calls(),
            "desk_run_max_seconds": self.desk_run_max_seconds(),
            "desk_run_max_rounds": self.desk_run_max_rounds(),
            "telegram_session_ttl_hours": self.telegram_session_ttl_hours(),
            "llm_monthly_budget_usd": self.llm_monthly_budget_usd(),
            "max_tokens": self.max_tokens(),
            "hitl": self.hitl_gates(),
            "parallel_read_tools": self.parallel_read_tools(),
            "skills_enabled": self.skills_enabled(),
            "skills_max_chars": self.skills_max_chars(),
            "self_config": self.self_config(),
            "self_config_approval": self.self_config_approval(),
            "quick_provider": self.quick_provider(),
            "quick_model": self.quick_model(),
            "quick_base_url": self.quick_base_url(),
            "quick_configured": self.quick_configured(),
            "api_key": self.api_key() if include_key else "",
            "finnhub_api_key": self.finnhub_api_key() if include_key else "",
            "alphavantage_api_key": self.alphavantage_api_key() if include_key else "",
            "marketaux_api_key": self.marketaux_api_key() if include_key else "",
            "api_key_set": bool(self.api_key()),
            "env_key_name": p.get("env_key", ""),
            "default_models": {k: v["model"] for k, v in PROVIDERS.items()},
            "finnhub_api_key_set": bool(self.finnhub_api_key()),
            "alphavantage_api_key_set": bool(self.alphavantage_api_key()),
            "marketaux_api_key_set": bool(self.marketaux_api_key()),
            "serper_api_key_set": bool(self.serper_api_key()),
            "brave_api_key_set": bool(self.brave_api_key()),
            "alpaca_api_key_set": bool(self.alpaca_api_key()),
            "alpaca_secret_key_set": bool(self.alpaca_secret_key()),
            "alpaca_paper": self.alpaca_paper(),
            "alpaca_auto_execute": self.alpaca_auto_execute(),
            "alpaca_live_enabled": self.alpaca_live_enabled(),
            "tts_voice": self.tts_voice(),
        }


class MemberConfig:
    """Stand-alone provider config for one panel member (feature #4).

    Implements the exact interface ``make_client``/``AgentRunner`` expect
    (preset/base_url/model/temperature/api_key/max_rounds/hitl_gates) WITHOUT
    mutating the global config.json. API-key resolution order for a member:
    explicit key on the member > the provider's env var > the active provider's
    stored key in config.json. Local servers (ollama/lmstudio/llamacpp) need no
    key and never report one.

    ``inherit_global_key=False`` stops that last fallback. It exists for a caller
    that has *deliberately* built a config for a different provider and must not
    have someone else's credential attached to it — see
    :meth:`AgentConfig.quick_config`. Without it, a quick target on another cloud
    provider silently inherits the main provider's key, because the fallback reads
    the global ``config.json`` directly rather than the config being cloned.
    """

    def __init__(
        self,
        provider: str = "mock",
        model: str = "",
        base_url: str = "",
        api_key: str = "",
        temperature: float = 0.4,
        max_rounds: int = 8,
        max_tokens: int = 0,
        hitl: bool = False,
        inherit_global_key: bool = True,
    ) -> None:
        self._provider = provider if provider in PROVIDERS else "mock"
        self._model = (model or "").strip() or self.preset()["model"]
        self._base_url = (base_url or "").strip() or self.preset()["base_url"]
        self._inherit_global_key = bool(inherit_global_key)
        self._api_key = (api_key or "").strip()
        self._temperature = float(temperature)
        self._max_rounds = int(max_rounds)
        self._max_tokens = int(max_tokens)
        self._hitl = bool(hitl)

    def provider(self) -> str:
        return self._provider

    def preset(self) -> dict[str, Any]:
        return PROVIDERS.get(self._provider, PROVIDERS["mock"])

    def api_key(self) -> str:
        if self._api_key:
            return self._api_key
        env_key = self.preset().get("env_key") or ""
        if env_key:
            val = os.environ.get(env_key, "") or ""
            if val:
                return val
        # Local servers that never use a key (ollama/lmstudio/llamacpp) must
        # not inherit the global (unsloth) key — they are keyless by design.
        # Only providers that explicitly opt into key sharing (unsloth/custom
        # with key_optional) fall back to the global AgentConfig.
        if not self._inherit_global_key:
            return ""
        preset = self.preset()
        if not preset.get("key_optional") and not preset.get("env_key"):
            return ""
        try:
            return AgentConfig().api_key()
        except Exception:  # noqa: BLE001
            return ""

    def base_url(self) -> str:
        return self._base_url

    def model(self) -> str:
        return self._model

    def temperature(self) -> float:
        return self._temperature

    def max_rounds(self) -> int:
        return max(1, min(self._max_rounds, 100))

    def max_tokens(self) -> int:
        if self._max_tokens and self._max_tokens > 0:
            return max(256, min(self._max_tokens, 131072))
        preset_default = int(self.preset().get("max_tokens") or 16384)
        try:
            return AgentConfig().max_tokens()
        except Exception:  # noqa: BLE001
            return preset_default

    def hitl_gates(self) -> bool:
        return self._hitl
