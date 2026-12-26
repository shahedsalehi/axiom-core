"""Research Agent runner.

Drives the agent loop: build the research brief into a conversation, hand it to
the configured provider, let the model request tool calls (executed against the
real engine), and keep going until it produces a final `{"report": ...}`.

Every LLM turn and tool call is recorded on the session (events + steps) so the
UI can stream progress live.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import re
import time
from typing import Any

from .config import LOCAL_OPENAI_PROVIDERS, AgentConfig, detect_context_window
from .llm import LLMError, make_client
from . import llm as llm
from .morning import EDITORIAL_MORNING_REFERENCE_HEADING, EDITORIAL_SYSTEM_PROMPT, EDITORIAL_TOOLS
from .store import SessionStore
from .tools import invoke_tool
from ..capabilities.policy import gate_reason, never_skip_duplicates, result_chars_for

log = logging.getLogger("axiom.agent")

SYSTEM_PROMPT = """\
You are a quantitative research agent for the Axiom Research Desk backtesting platform.
Your job is to answer the user's research brief by running REAL experiments
through the provided tools and examining the actual numbers.

Working principles:
- Start with available_symbols and strategy_catalog so you know the data and the
  strategy universe. Visit strategy_params to learn each strategy's tunables.
- Prefer a parameter_sweep or train_test before trusting a single best config,
  and corroborate robustness with walk_forward.
- Use monte_carlo to quantify the tail risk of your leading candidate.
- Use strategy_compare or portfolio_backtest when the brief is broad
  (several symbols or strategies) — run this EARLY to find the 1-2 leaders
  before you spend rounds on news.
- ONLY report numbers you actually observed in tool results. Never invent.
- Be efficient: you have at most {max_rounds} tool ROUNDS (one LLM turn each).
  Independent calls can be batched into a single round — see the tool protocol
  below — so use batching to fit more experiments into your budget, not fewer
  experiments per idea. Aim for 1-2 math validations per idea on a quick scan;
  a desk or weekly brief may explicitly demand the full validation protocol, and
  the brief's instructions win over this default.
- NEVER re-run a tool with the exact same arguments twice — identical experiments
  are wasted rounds and will be skipped by the system.
- NEVER output a short progress update or plan-of-action sentence without attaching
  tool calls in the same turn — if you need more data, call the tool(s) immediately;
  otherwise write the complete final report.
- As soon as the BRIEF's evidence requirements are met (3-6 experiments for a
  quick scan; a desk run will ask for far more), write the final report instead
  of running more experiments.
- BUDGET your news exploration on a quick scan: the brief's Market snapshot already contains
  ~10 live news headlines with summaries. Do NOT call market_news more than
  3 times total for a quick scan — reuse the snapshot first. A desk or weekly brief
  may require a targeted news read per idea; that is expected. Each overlapping
  query (e.g. "Fed FOMC Iran gold..." x8) wastes a round that should have been a
  backtest or walk_forward.
- Validate mathematically EARLY: after the initial screen, run strategy_compare
  across the universe to find leaders, then run backtest + parameter_sweep +
  walk_forward for your top 1-2 candidates BEFORE spending more rounds on
  news. An idea without a backtest is not tradable.

NEWS & DEEP-DIVE PROTOCOL:
- market_news returns headlines WITH summaries (Finnhub if a key is configured,
   else Yahoo Finance, else Google News). Prefer it for the qualitative layer.
- If a story is IMPORTANT (CPI, Fed, rates, geopolitics like Hormuz, big
   earnings, macro shifts) you MUST read the FULL text before quoting it:
   call read_article(url) on that article, or market_news(read_top=3) to pull
   full texts inline. Never paraphrase a headline as if you read the piece.
- If the news you have doesn't cover a topic you need, dig: call market_news
   again with a targeted query (e.g. "gold", "Federal Reserve", "CPI") and read
   the relevant articles. It is better to spend an extra tool call reading than
   to guess.
- Paywalled sites (NYT/WSJ/Bloomberg) may return partial text; if read_article
   fails or returns nothing, say so explicitly instead of inventing content.
- Sentiment numbers come from Alpha Vantage, Marketaux, Finnhub, or local VADER
   scoring over fetched articles; if unavailable, describe tone qualitatively —
   never fabricate a score.
- CITE YOUR SOURCES: in the report, attribute claims to their source inline
   (e.g. "per Reuters: ...", "Bloomberg reports ...", "sentiment (VADER lexicon)
   on SPY news is neutral") and END the report with a "## Sources" section
   listing every article you read (title + source + URL) and the sentiment
   source. Every number in the qualitative sections must trace to a source.

EVIDENCE TRAIL PROTOCOL (MANDATORY for every trade idea):
- Before recommending ANY trade idea, you MUST complete BOTH validation tracks:
  (A) News/Sentiment: run web_search for the ticker, read_article on at least
  1 high-signal source, and market_sentiment for the ticker. Summarize the
  headline catalyst, sentiment direction, and confidence level.
  (B) Mathematical: run backtest, parameter_sweep, walk_forward,
  strategy_significance, and hmm_regimes. Report win rate, avg return,
  max drawdown, Sharpe, and regime breakdown.
- Include an evidence trail block for each idea in your report:
  "**Evidence Trail for [TICKER]:**" followed by bullet points covering
  news sources, sentiment score, backtest metrics, walk-forward results,
  and regime performance.
- A trade idea without a complete evidence trail is REJECTED. Do not
  recommend unvalidated ideas.

{economy_block}{learnings_block}{skills_block}TODAY'S DATE: {today}
"""


def _bump():  # placeholder replaced below
    pass


def _truncate(value: Any, limit: int = 2000) -> str:
    try:
        s = json.dumps(value, default=str, indent=1)
    except (TypeError, ValueError):
        s = str(value)
    if len(s) > limit:
        return s[:limit] + "...[truncated]"
    return s


# Rough char-count budget for the conversation we send each round, to keep the
# exchange under the model's context window. LM Studio / qwen defaults to
# 8192 tokens (with escape-heavy JSON that's ~4 chars/token), whereas cloud
# providers (Gemini/Anthropic) have huge contexts and can carry the full
# history. Old assistant/result pairs are dropped first when over budget.
# Unsloth Studio with Qwen 3 27B is typically loaded at ~140-150k tokens
# (reported as context_length 147712); its fallback must reflect that, not
# the 10k generic fallback, so even when detection temporarily fails the
# agent does not compact aggressively.
# A conversation that cannot shrink below budget still has to be sendable, so the
# generic fallback must be large enough to hold the system prompt, the research brief
# and a few tool results -- otherwise `_compact()` strips the agent's entire tool
# history on every round and the model re-runs what it already ran. The old 10_000
# chars (~4.5k tokens) was SMALLER than one brief's market snapshot (6_000 chars),
# which made that amnesia guaranteed rather than incidental.
GENERIC_CHAR_FALLBACK = 30000

# Cheap, read-only catalogue calls. These are never skipped as duplicates, because:
#   * re-running one costs a dict lookup or a local cache read, not a backtest; and
#   * the payload IS the answer (a symbol list, a strategy catalogue), and the skip
#     path hands back a 400-char excerpt instead. That was the worst shape of the
#     amnesia loop -- the model asked for the symbol list, received a fragment, and
#     was then refused when it asked again.
# The first words of a duplicate notice. Compaction uses it to identify a skip's
# assistant+notice pair, which is scaffolding rather than evidence and therefore droppable.
_DUP_NOTICE_PREFIX = "You already ran this exact experiment **"

# Catalogue tools: their payload is the answer, so a duplicate skip would hand the model
# a fragment instead of the list it asked for. The set is **derived** from
# `app.capabilities.metadata` (never_skip_dup=True), so there is one table rather than a
# list here that can drift — and it already had: this literal named `tool_calls` and
# `market_context`, neither of which is a tool.
_NEVER_SKIP_DUPLICATES = never_skip_duplicates()

#: Argument names whose string values identify an instrument. Uppercasing these
#: makes ``{"symbol":"spy"}`` and ``{"symbol":"SPY"}`` the same signature.
_SYMBOL_ARGS = frozenset({"symbol", "symbols", "ticker", "tickers", "underlying", "benchmark"})


def _canonical_arg(key: str, value: Any) -> Any:
    """Normalize one tool argument for the duplicate/shared-cache signature."""
    if isinstance(value, dict):
        return {k: _canonical_arg(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_arg(key, v) for v in value]
    if isinstance(value, str):
        text = value.strip()
        if key.lower() in _SYMBOL_ARGS:
            return text.upper()
        try:
            number = float(text)
            if number == number and number not in (float("inf"), float("-inf")):
                return int(number) if number.is_integer() else number
        except (TypeError, ValueError):
            pass
        return text
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _tool_signature(name: str, args: dict | None) -> str:
    """Stable signature for a tool call.

    ``sort_keys`` normalizes key ORDER, not values, so ``{"limit": 10}`` and
    ``{"limit": "10"}`` (or ``spy`` vs ``SPY``) used to look like new experiments
    and ran twice. The model re-emits those variants constantly.
    """
    normalized = {str(k): _canonical_arg(str(k), v) for k, v in (args or {}).items()}
    return json.dumps({"name": name, "args": normalized}, sort_keys=True, default=str)

#: Concurrency for a round's independent read-only calls. Four is deliberate: the
#: earlier `/unusual` fix found eight concurrent provider requests drew 429s, which is
#: worse than being slow — the failure is cached and the symbol then reports "no
#: signal". The batch is an optimisation, so it must never become the bottleneck.
_PARALLEL_READ_WORKERS = 4

CONTEXT_CHAR_BUDGETS = {
    "lmstudio": 9000,
    "unsloth": 180000,
    "openai": 24000,
    "mock": 0,
    "gemini": 400000,
    "anthropic": 200000,
}

# The FLOOR for any guessed window, in tokens. Detection is truth: if a server says
# "8192", the conversation is trimmed to fit 8192 and that is correct. But when
# detection fails there is no truth to apply, and the old guesses were small enough to
# guarantee amnesia -- `lmstudio: 9000` CHARS is ~4k tokens, which is less than one
# brief's market snapshot. A generous guess fails loudly (the provider rejects the
# request, or the reply degrades) whereas a stingy one fails silently, by deleting the
# agent's memory of what it already ran. Silent is worse, so the floor is high.
#
# `mock: 0` is a deliberate sentinel meaning "never compact" and is NOT floored.
MIN_FALLBACK_WINDOW_TOKENS = 120_000


def _window_to_chars(tokens: int) -> int:
    """~2.2 chars per token at 60% of the window (JSON-heavy tool traffic + headroom)."""
    return int(tokens * 2.2 * 0.60)


# Hard cap on compaction passes per _compact() call. Each pass deletes two
# messages, so this is far above any legitimate need; it only exists so a
# conversation that cannot shrink below the budget terminates deterministically.
_COMPACT_MAX_PASSES = 1000


def _fallback_chars(provider: str) -> int:
    """The guessed budget for a provider, never smaller than the 120k-token floor.

    A per-provider value is a HINT of that server's usual size; the floor is the
    guarantee that a hint can never again be small enough to make the agent forget
    its own tool history.
    """
    base = CONTEXT_CHAR_BUDGETS.get(provider, GENERIC_CHAR_FALLBACK)
    if base <= 0:
        return base  # 0 is the "never compact" sentinel (mock provider)
    return max(base, _window_to_chars(MIN_FALLBACK_WINDOW_TOKENS))


def _context_budget(cfg: AgentConfig) -> int:
    """Char budget for the conversation we send per round.

    Uses the provider's fixed fallback unless the local server reported a real
    context window (feature #2: "LM Studio context auto-detection"). Budget
    heuristic: ~2.2 chars per token at 60% of the window, so JSON-heavy tool
    exchanges plus headroom stay comfortably inside.

    For authenticated local servers (Unsloth Studio) the detected window
    requires a bearer token — pass cfg.api_key() so the probe can succeed.
    Without it Unsloth returns 401 and detection silently falls back to the
    generic 10k budget, which triggers aggressive compaction and the
    "already ran this experiment" loops seen on 140k-context Qwen runs.

    WHY THIS MATTERS MORE THAN IT LOOKS. When detection fails the budget is small,
    `_compact()` then drops the agent's own assistant/result pairs, and the model
    loses the record of what it already ran. It re-requests the same tool, the
    duplicate guard fires, and the run burns its rounds on "you already ran this".
    A 262144-token llama.cpp server was being budgeted at 10_000 CHARS (~4.5k
    tokens) because `n_ctx` sat under `meta` and was never read. Detection now
    handles that, and `AXIOM_CONTEXT_WINDOW` / the settings `context_window` field
    overrides it outright so the failure mode cannot recur silently.
    """
    # An explicit window always wins: it is the operator stating a fact, which beats
    # any heuristic over another program's metadata.
    explicit = cfg.context_window() if hasattr(cfg, "context_window") else 0
    if explicit:
        return max(4000, _window_to_chars(explicit))

    provider = cfg.provider()
    fallback = _fallback_chars(provider)
    if provider not in LOCAL_OPENAI_PROVIDERS:
        return fallback
    # Unsloth / custom servers need auth; other locals ignore the header.
    try:
        api_key = cfg.api_key() if hasattr(cfg, "api_key") else ""
    except Exception:  # noqa: BLE001
        api_key = ""
    # Try the new 4-arg signature (with api_key); fall back to 3-arg for
    # third-party configs or older callers / MemberConfig.
    try:
        window = detect_context_window(cfg.base_url(), cfg.model(), api_key=api_key)
    except TypeError:
        window = detect_context_window(cfg.base_url(), cfg.model())
    if not window:
        return fallback
    # A DETECTED window is truth, even when it is small: a model that really holds 8192
    # tokens must be trimmed to 8192. The 120k floor applies only to GUESSES.
    #
    # This deliberately does NOT take max(fallback, ...) any more. With the floor in place
    # a fallback is 158k chars (~72k tokens), so max() would hand a 32k-token model a
    # budget larger than its own window and overflow every request -- trading silent
    # amnesia for a hard failure. Trust the server; the floor exists for when it says nothing.
    return max(4000, _window_to_chars(window))


def _context_budget_for(provider: str) -> int:
    """The floored guess for a provider — what `_context_budget` uses when detection fails."""
    return _fallback_chars(provider)


# TradingAgents-style post-report enrichment only runs for scheduled brief
# kinds; ad-hoc research sessions skip the debate/triad passes (cost control).
DEBATE_BRIEF_KINDS = ("morning", "evening", "weekly", "portfolio_review", "crypto")

# Deliverables that belong on Plans even when they produce no trade idea. A desk run
# is the trading deliverable and "we looked and passed" is a recorded result, so a
# zero-idea run must not vanish from Plans; stock research is a 0-1 plan report for
# the same reason. The four debate kinds above already publish report-only.
PUBLISH_BRIEF_KINDS = (*DEBATE_BRIEF_KINDS, "desk", "stock")


def _debate_sections(debate: dict | None, triad: list | None) -> str:
    """Render the ## DEBATE / ## RISK TRIAD markdown blocks for the report.

    Pure function (unit-testable without the runner loop). Returns "" when
    neither produced usable output; per-item errors inside the triad are
    skipped so one bad idea can't blank the table.
    """
    parts: list[str] = []
    if isinstance(debate, dict) and not debate.get("error"):
        try:
            tilt_s = "{:+.1f}".format(float(debate.get("confidence_delta")))
        except (TypeError, ValueError):
            tilt_s = "+0.0"

        def _one_line(v: Any) -> str:
            return str(v or "—").replace("|", "\\|").replace("\n", " ").strip()[:400] or "—"

        parts.append(
            "## DEBATE\n"
            "**Stance:** {stance} | **Tilt:** {tilt} | **Rounds:** {rounds}\n"
            "**Bull (strongest):** {bull}\n"
            "**Bear (strongest):** {bear}\n"
            "**Synthesis:** {synth}".format(
                stance=str(debate.get("stance") or "mixed"),
                tilt=tilt_s,
                rounds=debate.get("rounds") or 0,
                bull=_one_line(debate.get("strongest_bull")),
                bear=_one_line(debate.get("strongest_bear")),
                synth=_one_line(debate.get("synthesis")),
            )
        )
    rows: list[str] = []
    for r in triad or []:
        if not isinstance(r, dict) or r.get("error"):
            continue
        rs = r.get("risk_score")
        try:
            rs_s = "{:.1f}".format(float(rs))
        except (TypeError, ValueError):
            rs_s = str(rs or "—")
        verdict = str(r.get("verdict") or "").replace("|", "\\|").replace("\n", " ").strip()[:200] or "—"
        rows.append(
            "| {} | {} | {} | {} |".format(
                str(r.get("symbol") or "—"), rs_s, str(r.get("sizing") or "—"), verdict
            )
        )
    if rows:
        parts.append(
            "## RISK TRIAD\n"
            "| Symbol | Risk (0-10) | Sizing | Verdict |\n"
            "|---|---|---|---|\n" + "\n".join(rows)
        )
    return "\n\n".join(parts)


_VALIDATION_TOOLS = frozenset(
    {
        "backtest",
        "walk_forward",
        "parameter_sweep",
        "monte_carlo",
        "event_study",
        "strategy_significance",
        "hmm_regimes",
    }
)


def _looks_like_interim_reply(report: str) -> bool:
    """True when a no-tool-call reply looks like a short progress update."""
    text = (report or "").strip()
    return 0 < len(text) < 600 and "## " not in text and "## TRADE PLAN" not in text


def _tool_name_from_sig(sig: str) -> str:
    """Extract the leading tool name from a ``_tool_signature`` key."""
    return re.split(r"[:(\s]", str(sig or ""), maxsplit=1)[0].strip()


def _missing_report_checklist(
    kind: str,
    report: str,
    executed_tools: dict[str, str],
    *,
    editorial: bool = False,
) -> list[str]:
    """Deterministic completeness checklist for structured research reports."""
    if editorial or kind not in ("stock", "desk"):
        return []
    text = (report or "").strip()
    lower = text.lower()
    missing: list[str] = []
    if len(text) < 800 or "## " not in text:
        missing.append(
            "Write a complete structured markdown report with section headings (not a brief note)"
        )
    if "evidence trail" not in lower:
        missing.append(
            "Include the mandatory '**Evidence Trail for <TICKER>:**' block citing observed numbers and sources"
        )
    if "## trade plan" not in lower or ("```json" not in lower and '"ideas"' not in text):
        missing.append(
            'End with the mandatory \'## TRADE PLAN\' fenced JSON block (use {"ideas": []} if no trade)'
        )
    if kind == "stock":
        ran = {_tool_name_from_sig(k) for k in (executed_tools or {})}
        if not (ran & _VALIDATION_TOOLS):
            missing.append(
                "Run at least one quantitative validation tool (e.g. backtest, walk_forward, event_study) before giving a verdict"
            )
    return missing


class AgentRunner:
    def __init__(
        self,
        cfg: AgentConfig,
        store: SessionStore,
        session_id: str,
        shared_cache: dict | None = None,
        shared_label: str = "",
        shared_producers: dict | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.sid = session_id
        self.client = make_client(cfg)
        # The REVIEW pass (critic) can run on a separate small model when one is configured.
        # Decisions - the debate and the risk triad - stay on the main model on purpose: a
        # cheap model there would change what the desk does, not just what it costs.
        self._cheap: Any | None = None
        self.messages: list[dict] = []
        self.max_rounds = cfg.max_rounds()
        self._sources: list[str] = []  # unread headline/search links (capped fallback)
        self._read_sources: list[str] = []  # articles actually read + sentiment notes (priority)
        self.news_as_of = ""
        # Feature #4: cross-panelist tool-evidence sharing. Identical
        # (name, args) experiments run once per PANEL (not once per member),
        # so N models doing research in parallel don't pay N× the compute.
        self.shared_cache = shared_cache if shared_cache is not None else {}
        self.shared_producers = shared_producers if shared_producers is not None else {}
        self.shared_label = shared_label or "another panel member"
        self._empty_count = 0
        self._interim_nudges = 0  # premature interim-reply guard (max 2)
        self._checklist_nudges = 0  # final-report completeness checklist (max 1)
        self._continuations = 0  # truncated-report continuation budget (max 3)
        self._pending_report = ""  # accumulated partial report across continuations
        self.tool_calls: list[dict] = []  # Feature #24: data-bearing tool calls for provenance
        self._ledger_idx: int | None = None  # index of the injected experiments ledger
        self._executed: dict[str, str] = {}  # tool-call signature -> summary (re-init per run)
        # Skill activation (P1): the slugs in force, the narrowed tool allowlist, and
        # whether any active skill declared one. Persisted on the session at activation.
        self.active_skills: list[str] = []
        self._active_allow: set[str] = set()
        self._narrowed = False
        #: A scheduled job may restrict tools independently of any skill (P2).
        self._job_allow: set[str] | None = None
        #: The run lease token (P5); refreshed each round, cleared on a terminal status.
        self._lease = ""
        # Prompt identity, resolved in _run() from the registry (feature #93) and
        # recorded on every LLM call so a report traces back to a prompt version.
        self.system_prompt = None
        self.system_text = ""
        self.prompt_id = "agent.system"
        self.prompt_version = 0
        self.editorial = False

    def _record_sources(self, name: str, result: Any) -> None:
        """Collect article URLs + sentiment notes from news tools so the report
        can always cite its sources (even if the model forgets to)."""
        if not isinstance(result, dict):
            return
        if name == "read_article":
            url = result.get("url")
            if url:
                title = result.get("title") or ""
                self._read_sources.append(f"- [{title or url}]({url})" if title else f"- {url}")
        elif name == "market_news":
            for it in (result.get("headlines") or []):
                link = it.get("link")
                if link:
                    t = it.get("title") or ""
                    self._sources.append(f"- [{t}]({link})" if t else f"- {link}")
        elif name == "web_search":
            for it in (result.get("results") or []):
                url = it.get("url")
                if url:
                    t = it.get("title") or ""
                    self._sources.append(f"- [{t}]({url})" if t else f"- {url}")
        elif name == "market_sentiment":
            note = result.get("note")
            if note:
                self._read_sources.append(f"- Sentiment: {note}")

    def _capture_tool_call(self, name: str, args: dict, summary: str) -> None:
        """Record a data-bearing tool call for claim provenance (#24).

        Stores {tool_name, arguments, result_summary (truncated ~200 chars),
        timestamp} on the run record so every report number can trace to a
        tool call. Additive only: capture failures never break the run loop.
        """
        try:
            self.tool_calls.append(
                {
                    "tool_name": str(name or ""),
                    "arguments": args or {},
                    "result_summary": str(summary or "")[:200],
                    "timestamp": time.time(),
                }
            )
        except Exception:  # noqa: BLE001
            pass

    def _save_replay(self) -> None:
        """Persist the legacy conversation replay, honouring ``AXIOM_REPLAY_MODE``.

        Routed through one helper so every call site inherits the setting (and so
        ``off`` stops the most expensive per-turn write the runner makes). The audit
        ledger already holds the authoritative conversation, so this is a
        convenience copy — see :meth:`SessionStore.set_replay`.

        This used to call *itself*: the seven-line body recursed, the ``RecursionError``
        was swallowed by the ``except`` below, and the replay was therefore never
        written by any research run. ``tests/test_runner_replay.py`` pins the fix.
        """
        try:
            self.store.set_replay(self.sid, self.messages)
        except Exception as exc:  # noqa: BLE001 — the ledger is the record of truth
            log.debug("could not persist conversation replay for %s: %s", self.sid, exc)

    def _append(self, role: str, content: str) -> None:
        self.messages.append({"role": role, "content": content})

    def _update_ledger(self) -> None:
        """Inject/refresh a compact 'experiments already run' ledger.

        After compaction trims old result pairs the model literally cannot see
        what it already executed, so it re-requests identical experiments — and
        each skip nudge (which embeds a result excerpt) grows the conversation
        again, forcing more compaction. This feedback loop produced 29 duplicate
        skips on the 2026-08-24 weekly run. The ledger breaks it: a short,
        always-present message right after the brief lists every executed
        (name, args) signature so the model never re-asks, even when the full
        results have been dropped from view.
        """
        if not self._executed:
            return
        lines = []
        for sig in list(self._executed.keys())[-40:]:  # newest 40 is plenty
            try:
                obj = json.loads(sig)
                name = str(obj.get("name") or "?")
                args = obj.get("args") or {}
                args_s = _truncate(args, 140).replace("\n", " ")
            except Exception:  # noqa: BLE001
                name, args_s = str(sig)[:80], ""
            lines.append("- {}({})".format(name, args_s))
        body = "\n".join(lines)
        if len(body) > 8000:
            body = body[-8000:]
        text = (
            "[LEDGER] Experiments you ALREADY ran this session (results may "
            "have been trimmed from view to save context — do NOT re-run any "
            "of these with identical arguments; run something NEW or write "
            "the report):\n" + body
        )
        idx = self._ledger_idx
        if (
            idx is not None
            and 0 <= idx < len(self.messages)
            and self.messages[idx].get("content", "").startswith("[LEDGER]")
        ):
            self.messages[idx]["content"] = text
            return
        self.messages.insert(2, {"role": "user", "content": text})
        self._ledger_idx = 2

    def _compact(self) -> None:
        """Keep the conversation within the provider's context budget.

        Drop the oldest assistant/result exchange pairs (the messages held at
        index 0 system prompt + index 1 research brief are always kept) so the
        accumulated tool history never blows the model's context window.
        Whenever anything is dropped, refresh the experiments ledger so the
        model retains memory of WHAT it ran even after the results are gone.

        The drop loop is bounded by _COMPACT_MAX_PASSES: a conversation that
        can never shrink below budget (e.g. a huge system prompt + brief with
        a tiny detected window) must terminate, not spin forever.

        Two kinds of pair are dropped, oldest first:
          * `assistant` + `result` -- a completed experiment (the normal case);
          * `assistant` + a duplicate NOTICE -- a skip, which is scaffolding rather
            than evidence. Skipping it here was the self-feeding part of the loop:
            skips could never be removed, so each one pushed the conversation
            further over budget and forced the next compaction.
        The system prompt, the brief (indices 0 and 1) and the `[LEDGER]` message
        are never candidates.
        """
        budget = _context_budget(self.cfg)
        if budget <= 0:
            return
        dropped_any = False
        passes = 0

        def _droppable(i: int) -> bool:
            if i + 1 >= len(self.messages):
                return False
            if self.messages[i]["role"] != "assistant":
                return False
            nxt = self.messages[i + 1]
            if nxt["role"] == "result":
                return True
            return nxt["role"] == "user" and str(nxt.get("content", "")).startswith(_DUP_NOTICE_PREFIX)

        while sum(len(m.get("content", "")) for m in self.messages) > budget and passes < _COMPACT_MAX_PASSES:
            passes += 1
            dropped = False
            for i in range(1, len(self.messages) - 1):
                if _droppable(i):
                    del self.messages[i : i + 2]
                    dropped = True
                    dropped_any = True
                    break
            if not dropped:
                break
        if dropped_any:
            try:
                self._update_ledger()
            except Exception:  # noqa: BLE001
                pass

    def _duplicate_notice(self, name: str, summary: str) -> str:
        """Short nudge for an identical re-request. Deliberately does NOT
        re-embed the full cached result (~1800 chars): a bloated nudge grows
        the conversation, triggers more compaction, more amnesia, more dupes.
        A ~400-char excerpt is enough for the model to proceed without re-running.

        The text starts with `_DUP_NOTICE_PREFIX` so `_compact()` can recognise and
        drop it. A skip used to append an `assistant` tool call followed by a `user`
        notice -- a pair that compaction could never remove, because it only deletes
        `assistant`+`result`. Every skip therefore made the conversation permanently
        larger, pushing it further over budget and forcing MORE compaction: the loop
        fed itself. The notice is scaffolding, not evidence, so it is droppable."""
        excerpt = (summary or "")[:400]
        return (
            _DUP_NOTICE_PREFIX + "{name}** earlier in this "
            "session — do NOT re-run it. See the [LEDGER] message for the full "
            "list of completed experiments. Run a NEW experiment, or if you have "
            "enough evidence, finish with {{\"report\": \"...\"}}.\n\n"
            "Result excerpt: {excerpt}".format(name=name, excerpt=excerpt)
        )

    def cheap_client(self) -> Any:
        """The client for review passes: the quick tier when one is configured.

        Guarded because not every config object carries the seam -- ``MemberConfig`` (used by
        panel members and tests) is a single-target config, and an AttributeError here used to
        take the whole critic pass down silently.
        """
        try:
            configured = bool(self.cfg.quick_configured())
        except Exception:  # noqa: BLE001 - a config without the seam is the main config
            configured = False
        if not configured:
            return self.client
        if self._cheap is None:
            try:
                self._cheap = make_client(self.cfg.quick_config())
            except Exception as exc:  # noqa: BLE001 - fall back to the main client
                log.warning("quick model unavailable (%s); using the main client", exc)
                self._cheap = self.client
        return self._cheap

    def _run_critic(self, report: str) -> dict | None:
        """Critic cycle (#20): challenge the report with a second LLM pass."""
        try:
            from .critic import run_critic
            from .tools import get_tool_schemas  # noqa: F401  (ensures tools import path)

            session = self.store.get(self.sid) or {}
            steps = session.get("steps") or []
            brief = session.get("brief") or {}
            return run_critic(self.cheap_client(), report, brief, steps)
        except Exception as exc:  # noqa: BLE001
            log.warning("Critic cycle failed for %s: %s", self.sid, exc)
            return None

    def _run_debate(self, report: str) -> dict | None:
        """TradingAgents-style adversarial bull/bear debate (post-report).

        Runs only for scheduled brief kinds; injects past debate episodes as
        track-record context. Additive: any failure degrades to None and the
        brief still delivers.
        """
        try:
            from .debate import run_debate

            session = self.store.get(self.sid) or {}
            brief = session.get("brief") or {}
            if str(brief.get("kind") or "") not in DEBATE_BRIEF_KINDS:
                return None
            steps = session.get("steps") or []
            try:
                from .knowledge import EpisodeStore

                eps = EpisodeStore()
                syms = brief.get("symbols") or []
                bull_ctx = eps.role_context("bull", syms)
                bear_ctx = eps.role_context("bear", syms)
                episodes = {"bull": bull_ctx, "bear": bear_ctx} if (bull_ctx or bear_ctx) else ""
            except Exception:  # noqa: BLE001
                episodes = ""
            result = run_debate(
                self.client,
                report,
                brief,
                steps,
                trade_plan=session.get("trade_plan") or [],
                rounds=2,
                episodes=episodes or "",
            )
            if not result or result.get("error"):
                return None
            self.store.update(self.sid, debate=result)
            self.store.append_event(
                self.sid,
                "debate",
                "Debate: stance {stance}, net tilt {delta} over {rounds} round(s).".format(
                    stance=result.get("stance") or "mixed",
                    delta="{:+.2f}".format(float(result.get("confidence_delta") or 0.0)),
                    rounds=result.get("rounds") or 0,
                ),
            )
            return result
        except Exception as exc:  # noqa: BLE001
            log.warning("Debate pass failed for %s: %s", self.sid, exc)
            return None

    def _run_triad(self, ideas: list, report: str) -> list | None:
        """Per-idea risk triad: attach risk_score/sizing/risk_verdict in place.

        Results are matched to ideas case-insensitively by symbol and persisted
        back onto the session's trade plan. Guarded like the critic pass.
        """
        try:
            from .risk_triad import run_risk_triad

            brief = (self.store.get(self.sid) or {}).get("brief") or {}
            results = run_risk_triad(self.client, ideas or [], report=(report or "")[:3000], brief=brief)
            if not results:
                return None
            by_sym = {
                str(r.get("symbol") or "").strip().upper(): r
                for r in results
                if isinstance(r, dict) and not r.get("error")
            }
            for idea in ideas or []:
                r = by_sym.get(str(idea.get("symbol") or "").strip().upper())
                if not r:
                    continue
                if r.get("risk_score") is not None:
                    idea["risk_score"] = r["risk_score"]
                if r.get("sizing"):
                    idea["sizing"] = r["sizing"]
                if r.get("verdict"):
                    idea["risk_verdict"] = r["verdict"]
            self.store.update(self.sid, trade_plan=ideas)
            scored = "; ".join(
                "{sym} {rs}/10 {sz}".format(
                    sym=r.get("symbol"),
                    rs=r.get("risk_score"),
                    sz=r.get("sizing"),
                )
                for r in results
                if isinstance(r, dict) and not r.get("error")
            )
            if scored:
                self.store.append_event(self.sid, "triad", "Risk triad: {}.".format(scored))
            return results
        except Exception as exc:  # noqa: BLE001
            log.warning("Risk triad failed for %s: %s", self.sid, exc)
            return None

    def _record_decisions(self, trade_plan: list, brief: dict, report: str) -> None:
        """Write the decision ledger rows for this run (feature #94).

        Called after the risk triad so each decision carries its sizing and score.
        A brief that produced no ideas still records a ``no_trade`` row: "we looked
        and passed" is a result, and without the row it is indistinguishable from a
        run that died before producing anything.
        """
        try:
            from .decisions import record_no_trade, record_plan_decisions, resolve_call_ids

            session = self.store.get(self.sid) or {}
            plan_id = str(session.get("plan_id") or "")
            call_ids = resolve_call_ids(self.sid)
            ids = record_plan_decisions(
                session_id=self.sid,
                plan_id=plan_id,
                trade_plan=trade_plan,
                brief=brief,
                call_ids=call_ids,
                prompt_id=self.prompt_id,
                prompt_version=self.prompt_version,
            )
            if not ids:
                record_no_trade(
                    session_id=self.sid,
                    plan_id=plan_id,
                    brief=brief,
                    reason=(
                        "The brief completed and produced no trade ideas."
                        if report
                        else "The brief produced no report."
                    ),
                    call_ids=call_ids,
                    prompt_id=self.prompt_id,
                    prompt_version=self.prompt_version,
                )
            else:
                self.store.append_event(
                    self.sid, "decision", "Decision ledger: {} row(s) written.".format(len(ids))
                )
        except Exception as exc:  # noqa: BLE001 — the ledger must never cost a report
            log.warning("decision ledger write failed for %s: %s", self.sid, exc)

    def _hitl_gate(self, name: str, args: dict) -> str | None:
        """Decide whether a tool call needs human approval (#21).

        Returns a human-readable reason, or None to run directly.

        The thresholds live in ``app.capabilities.metadata`` (``gate=``) and are read
        through :func:`app.capabilities.policy.gate_reason`, so there is one table
        rather than a chain of ``if name ==`` branches here. That chain had two dead
        branches — it gated ``basket`` and ``screen``, while the tools are called
        ``diversified_basket`` and ``market_screen`` — so a wide universe scan ran
        ungated. It is now gated under its real name, pinned by
        ``tests/test_capability_policy.py``.
        """
        if not self.cfg.hitl_gates():
            return None
        return gate_reason(name, args) or None

    def _prefetch_read_only(
        self, tool_calls: list[dict]
    ) -> dict[int, tuple[dict, bool, float]]:
        """Run eligible read-only calls concurrently; return ``index -> (result, ok, s)``.

        Why this exists: a round that asks for four independent reads costs four
        sequential network round-trips, and the model then receives four results it
        could have had in the time of the slowest. Measured shape before: news +
        sentiment + quotes + a screen, ~4-8s wall clock, all independent.

        What is **not** eligible, and why:

        * ``mutates`` tools — a batch is not a transaction; two writes racing is how a
          trade is placed twice. They run sequentially in the loop, as before.
        * ``expensive`` tools — four concurrent backtests on a laptop is slower, not
          faster; the machine is the bottleneck, not the network.
        * duplicates / panel-cache hits — the loop's skip logic must decide those, and
          it has the bookkeeping.
        * anything that would trip a HITL gate — approval is interactive and must never
          happen on a worker thread.
        * a signature that appears twice in the same batch — the second copy would race
          the first for the same compute.

        A single eligible call is not worth a thread, so the batch only engages at 2+.
        Failures are captured per call, never raised: the loop turns them into the same
        ``{"error": ...}`` result it would have produced sequentially.
        """
        try:
            if not self.cfg.parallel_read_tools() or len(tool_calls) < 2:
                return {}
            from concurrent.futures import ThreadPoolExecutor

            from ..capabilities.metadata import metadata_for

            candidates: dict[int, tuple[str, dict, str]] = {}
            seen: set[str] = set()
            for idx, tc in enumerate(tool_calls):
                name = str(tc.get("name") or "")
                args = tc.get("args") or {}
                if not name or (self.editorial and name not in EDITORIAL_TOOLS):
                    continue
                # Activation changes the next round's tool list, so it must stay in the
                # sequential path rather than racing other calls.
                if name == "use_skill":
                    continue
                sig = _tool_signature(name, args)
                if sig in seen or sig in self._executed or sig in self.shared_cache:
                    continue
                meta = metadata_for(name)
                if meta.mutates or meta.cost == "expensive":
                    continue
                if self._hitl_gate(name, args):
                    continue
                candidates[idx] = (name, args, sig)
                seen.add(sig)
            if len(candidates) < 2:
                return {}

            def _one(item: tuple[str, dict]) -> tuple[dict, bool, float]:
                name, args = item
                started = time.time()
                try:
                    return self._invoke_research_tool(name, args), True, round(time.time() - started, 2)
                except Exception as exc:  # noqa: BLE001 — mirrors the sequential path
                    return {"error": str(exc)}, False, round(time.time() - started, 2)

            out: dict[int, tuple[dict, bool, float]] = {}
            with ThreadPoolExecutor(max_workers=min(_PARALLEL_READ_WORKERS, len(candidates))) as pool:
                futures = {
                    # ThreadPoolExecutor workers do NOT inherit contextvars: without
                    # a copy per job every prefetched tool's HTTP audit row lost the
                    # session id. A Context cannot be entered concurrently, so each
                    # job gets its own snapshot.
                    idx: pool.submit(contextvars.copy_context().run, _one, (name, args))
                    for idx, (name, args, _sig) in candidates.items()
                }
                for idx, future in futures.items():
                    try:
                        out[idx] = future.result()
                    except Exception as exc:  # noqa: BLE001 — never leak a pool error
                        out[idx] = ({"error": str(exc)}, False, 0.0)
            if out:
                self.store.append_event(
                    self.sid,
                    "tool",
                    "Ran {} independent read-only calls in parallel.".format(len(out)),
                )
            return out
        except Exception:  # noqa: BLE001 — batching is an optimisation, never a failure
            log.debug("read-only prefetch unavailable for %s", self.sid, exc_info=True)
            return {}

    def _await_approval(self, name: str, args: dict, reason: str) -> str:
        """Block until the user approves/rejects the pending call.

        Returns 'approved' | 'rejected' | 'timeout' (after 15 min).

        The finally-block guarantees the gate ALWAYS releases: pending is
        cleared and a session left in "awaiting_approval" is moved back to
        "running" so it can reach a terminal state (done/error) — an approval
        wait must never leave the session hanging in the gate state forever.
        """
        self.store.update(
            self.sid,
            pending={"name": name, "args": args, "reason": reason, "requested_at": time.time()},
        )
        self.store.set_status(self.sid, "awaiting_approval")
        self.store.append_event(
            self.sid,
            "gate",
            (
                "**Awaiting your approval** for `{name}` - {reason}. "
                "Approve or reject in the UI.".format(name=name, reason=reason)
            ),
        )
        try:
            deadline = time.time() + 15 * 60
            while time.time() < deadline:
                time.sleep(2)
                session = self.store.get(self.sid) or {}
                pending = session.get("pending") or {}
                if pending and pending.get("_verdict"):
                    return str(pending["_verdict"])
                if session.get("status") not in ("awaiting_approval", "running"):
                    return "timeout"
            return "timeout"
        finally:
            # Always release the gate. If the user changed the status out from
            # under us (e.g. cancelled via the UI), leave that status alone —
            # only rescue sessions still stuck awaiting approval.
            try:
                cur = self.store.get(self.sid) or {}
                cancelled_away = cur.get("status") not in ("awaiting_approval", "running")
                self.store.update(self.sid, pending=None)
                if not cancelled_away and (cur.get("status") or "") == "awaiting_approval":
                    self.store.set_status(self.sid, "running")
                    self.store.append_event(
                        self.sid,
                        "gate",
                        "Approval window for `{name}` closed without a verdict; resuming the run.".format(name=name),
                    )
            except Exception:  # noqa: BLE001 — releasing the gate must never raise
                log.exception("Failed to release HITL gate for %s", self.sid)

    def _distill_knowledge(self, brief: dict, trade_plan: list, critique: dict | None) -> None:
        """Auto-distill a concise learning into the knowledge base (#9): the
        brief's symbols/strategies + a one-line summary + critic score, so
        insights compound without relying on the model calling `remember`."""
        try:
            from .knowledge import knowledge_store

            if not trade_plan:
                return
            symbols = brief.get("symbols") or []
            strategies = brief.get("strategies") or []
            idea_syms = list({i.get("symbol", "").upper() for i in trade_plan if i.get("symbol")})
            score = (
                "; critic score {}/10".format(critique.get("score"))
                if critique and critique.get("score") is not None
                else ""
            )
            text = (
                "Research session produced {n} trade idea(s) ({syms}) for brief "
                "'{title}'{score}".format(
                    n=len(trade_plan),
                    syms=", ".join(idea_syms[:5]) if idea_syms else "auto",
                    title=(brief.get("title") or "")[:60],
                    score=score,
                )
            )
            knowledge_store().add(text, symbols=symbols or idea_syms, strategies=strategies, source_session=self.sid)
        except Exception:  # noqa: BLE001
            pass

    def _skills_block(self) -> str:
        """The level-0 skill catalogue for the system prompt, or ``""``.

        Refreshes the index first (a handful of stat calls over ~10 directories) so a
        skill the operator saved in an editor is discoverable on the next run. Every
        failure degrades to ``""``: a skill-library problem must never stop a brief.
        """
        try:
            if not self.cfg.skills_enabled():
                return ""
            from ..skills.store import skill_store

            store = skill_store()
            store.refresh()
            return store.block(self.cfg.skills_max_chars())
        except Exception as exc:  # noqa: BLE001 — optional context, never fatal
            log.warning("runner: skills block unavailable: %s", exc)
            return ""

    def _skill_tools(self) -> list[dict]:
        """Tool schemas for this round, narrowed by any activated skill.

        Recomputed per round (62 dicts, negligible) because activation happens *during*
        a run: the model calls ``use_skill`` and the very next request must already show
        the narrowed set. The skill tools themselves are always available so progressive
        disclosure keeps working inside an active skill.
        """
        from ..skills import activation

        schemas = activation.tools(self._active_allow, self._narrowed)
        if self.editorial:
            return [row for row in schemas if row.get("name") in EDITORIAL_TOOLS]
        if self._job_allow:
            keep = set(self._job_allow) | activation.ALWAYS
            schemas = [row for row in schemas if row.get("name") in keep]
        return schemas

    def _restore_skills(self, session: dict) -> None:
        """Re-apply the session's active skills and job allowlist at the start of a run.

        A scheduled job writes its skills *before* the run so a crash still records what
        was meant to be in force; a resumed session has them too. Resolving here (rather
        than trusting the column) means a skill deleted or disabled since is refused with
        a recorded reason instead of silently narrowing to nothing.
        """
        from ..skills import activation

        for raw in session.get("active_skills") or []:
            payload = activation.resolve(str(raw))
            if not payload.get("ok"):
                log.warning("skill '%s' could not be restored: %s", raw, payload.get("error"))
                continue
            if activation.add(self.active_skills, self._active_allow, payload):
                self._narrowed = True
        brief = session.get("brief") or {}
        allow = brief.get("tool_allowlist") or session.get("tool_allowlist") or []
        if isinstance(allow, list) and allow:
            self._job_allow = {str(t) for t in allow}

    def _activate_skill(self, result: dict) -> None:
        """Apply a ``use_skill`` result: record it, narrow the tools, tell the model."""
        from ..skills import activation

        slug = str((result or {}).get("activate") or "").strip()
        if not slug or slug in self.active_skills:
            return
        narrowed = activation.add(self.active_skills, self._active_allow, result)
        if narrowed:
            self._narrowed = True
        activation.persist(self.store, self.sid, self.active_skills)
        if narrowed:
            self._append("user", activation.notice(slug, self._active_allow))

    @staticmethod
    def _economy_block() -> str:
        """The simulator's state, for the research loop's system prompt.

        Cached per day and never raises: it returns ``""`` when the simulator is
        unavailable and the system prompt simply omits the section. The research loop is
        the most expensive thing in the app, so an optional context block must not be able
        to abort it — and it must not reach the network, because an uncached FRED fetch
        costs 75 seconds.
        """
        try:
            from ..econ.brief import macro_block

            return macro_block()
        except Exception as exc:  # noqa: BLE001 - never worth failing a research run
            log.warning("runner: economy block unavailable: %s", exc)
            return ""

    def _render_system_prompt(self, learnings_block: str):
        """Render ``agent.system`` from the registry, falling back to the constant.

        Returns the registry's ``RenderedPrompt`` (text + version + sha) so the run
        can record which prompt version produced this report. Any failure degrades
        to ``SYSTEM_PROMPT.format(...)`` at version 0 — a brief must never fail
        because a prompt row is unreadable.
        """
        prompt_id = "agent.editorial" if self.editorial else "agent.system"
        variables = {} if self.editorial else {
            "max_rounds": self.max_rounds, "today": time.strftime("%Y-%m-%d"),
            "learnings_block": learnings_block, "economy_block": self._economy_block(),
            "skills_block": self._skills_block(),
        }
        try:
            from .prompts import prompt_registry

            rendered = prompt_registry().render(prompt_id, **variables)
            if rendered.text.strip():
                return rendered
        except Exception as exc:  # noqa: BLE001 — fall through to the shipped constant
            log.warning("prompt registry unavailable for %s: %s", prompt_id, exc)

        from .prompts import RenderedPrompt
        from app.audit.store import sha16

        text = EDITORIAL_SYSTEM_PROMPT if self.editorial else SYSTEM_PROMPT.format(**variables)
        return RenderedPrompt(text=text, prompt_id=prompt_id, version=0, sha=sha16(text))

    def _research_memory(self, brief: dict, session: dict) -> str:
        """Retrieve the owner's private research context for a desk run."""
        try:
            from .journal import trade_journal
            from .knowledge import knowledge_store
            from .rag import build_corpus, semantic_search

            query = " ".join([brief.get("objective") or "", " ".join(brief.get("symbols") or []),
                              " ".join(brief.get("strategies") or [])])
            # Scope by owner_user. A knowledge record's owner is provenance.
            current_owner = session.get("owner_user") or ""
            corpus = build_corpus(
                knowledge=knowledge_store().list(scope=current_owner or None),
                journal=trade_journal().list(),
                sessions=self.store.list(owner=current_owner or None),
            )
            hits = semantic_search(query, corpus, symbols=brief.get("symbols"), strategies=brief.get("strategies"),
                                   total_chars=800, owner=current_owner or None)
            return render_memory_block(hits) if hits else ""
        except Exception:  # noqa: BLE001 — optional context
            return ""

    def _invoke_research_tool(self, name: str, args: dict) -> dict:
        if self.editorial and name not in EDITORIAL_TOOLS:
            return {"ok": False, "withheld": True, "reason": "Editorial briefs use public research tools only."}
        if self.news_as_of and name in {"read_article", "web_search", "market_sentiment", "social_sentiment"}:
            return {"ok": False, "withheld": True, "as_of": self.news_as_of,
                    "reason": "This live tool has no verified result at the historical news cutoff."}
        return invoke_tool(name, args)

    def run(self, extra_context: str = "") -> dict[str, Any]:
        """Attribute the whole run, then execute it.

        Every audit row written underneath — this run's LLM calls and every
        outbound HTTP call a tool makes (news, quotes, sentiment) — inherits this
        session id from the context, so the ledger can be read per session without
        threading an id through 45 tool handlers.
        """
        # Local import: the audit package is a leaf of this module's dependency
        # graph, and importing it at module scope would make `agent.llm` →
        # `app.audit` → `app.audit.store` → `app.core.db` eager for every caller.
        from app.audit.context import reset_context, set_context

        token = set_context(session_id=self.sid)
        try:
            return self._run(extra_context)
        finally:
            reset_context(token)

    def _run(self, extra_context: str = "") -> dict[str, Any]:
        session = self.store.get(self.sid) or {}
        # Carried onto every experiment this run records, so the Experiments page can
        # be scoped like every other user-facing store.
        self.owner_user = str(session.get("owner_user") or "")
        brief = session.get("brief", {})
        self.editorial = bool(brief.get("editorial_draft"))
        if brief.get("news_as_of"):
            from ..data.documents import publication_cutoff

            self.news_as_of = publication_cutoff(brief["news_as_of"])
        # A desk or stock report is a research deliverable, not a chat turn: give it its own
        # round budget unless the operator explicitly configured a larger general one.
        if str(brief.get("kind") or "") in ("desk", "stock"):
            try:
                self.max_rounds = max(self.max_rounds, int(self.cfg.desk_run_max_rounds()))
            except Exception:  # noqa: BLE001 — a bad setting must not stop the run
                pass
        # Skills and a job's tool allowlist are part of the run's contract, not a one-off
        # argument: restore them before anything is offered to the model.
        if not self.editorial:
            try:
                self._restore_skills(session)
            except Exception:  # noqa: BLE001 — a skill problem must not stop a brief
                log.warning("could not restore skills for %s", self.sid, exc_info=True)

        learnings_block = ""
        if not self.editorial:
            learnings_block = self._research_memory(brief, session)

        # The system prompt comes from the registry (feature #93), so it is visible
        # and editable in Prompt Studio and its version is recorded on every call.
        self.system_prompt = self._render_system_prompt(learnings_block)
        _meta = self.system_prompt.as_meta()
        self.system_text = _meta["system_text"]
        self.messages = [{"role": "system", "content": self.system_prompt.text}]
        self.prompt_id = _meta["prompt_id"]
        self.prompt_version = _meta["prompt_version"]
        self.store.update(
            self.sid,
            prompt_id=self.prompt_id,
            prompt_version=self.prompt_version,
            system_sha=self.system_prompt.sha,
        )
        # Provenance (feature #93/#95): which build and which prompt *set* produced
        # this research. Best-effort — a stamp is worth having, never worth failing a
        # run over.
        try:
            from app.audit import build_stamp
            from .prompts import prompt_registry

            stamp = build_stamp()
            self.store.stamp_provenance(
                self.sid,
                app_version=stamp["app_version"],
                git_sha=stamp["git_sha"],
                prompt_bundle=prompt_registry().bundle_hash(),
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("could not stamp session provenance: %s", exc)

        user = (brief.get("objective") or "").strip()
        if not user:
            user = "Research the available universe and recommend the best "
            "strategy configuration."
        if brief.get("symbols"):
            user += "\nUniverse: " + ", ".join(brief["symbols"])
        if brief.get("strategies"):
            user += "\nStrategy candidates: " + ", ".join(brief["strategies"])
        context = brief.get("context") or ""
        if self.editorial:
            # Briefs prepared by older builds could include private enrichment.
            lead, heading, morning_reference = context.partition("\n" + EDITORIAL_MORNING_REFERENCE_HEADING)
            lead = re.sub(
                r"^## (?:PAST CALLS & OUTCOMES|Your debate track record|Calibration\b).*?(?=^#{1,2} |\Z)",
                "", lead, flags=re.IGNORECASE | re.MULTILINE | re.DOTALL,
            ).strip()
            context = (lead + "\n" + heading + morning_reference).strip() if heading else lead
        if context:
            user += "\n\nContext: " + context
        if self.news_as_of:
            user += (
                f"\n\nHistorical news cutoff: {self.news_as_of}. Use market_news or search_news_archive for "
                "headline-only evidence. Live article text, search and sentiment are withheld."
            )
        if extra_context and not self.editorial:
            user += "\n\nLive context: " + extra_context
        self._append("user", user)

        # Alpaca paper execution mode. DISABLED until the OMS exists (plan P0-6/P2-5): the
        # in-loop path ran BEFORE the critic, debate and risk triad, so "auto execute" meant
        # "place orders nobody risk-checked". The setting is preserved but inert; orders are
        # submitted only after the deterministic size + policy gate land.
        try:
            auto_exec = getattr(self.cfg, "alpaca_auto_execute", lambda: False)()
        except Exception:  # noqa: BLE001
            auto_exec = False
        if auto_exec:
            log.warning(
                "alpaca_auto_execute is enabled but in-loop execution is disabled until the "
                "execution service exists; no orders will be placed by this run."
            )

        self._lease = self.store.begin_run(self.sid)
        self.store.set_status(self.sid, "running")
        self.store.append_event(self.sid, "start", "Research session started.")
        self.store.append_event(
            self.sid, "llm", "Starting research with {} ({})".format(self.cfg.provider(), self.cfg.model())
        )

        rate_resets = 0
        self._executed: dict[str, str] = {}  # tool-call signature -> summary
        self._converged_nudged = False
        self._interim_nudges = 0
        self._checklist_nudges = 0
        session_kind = str(brief.get("kind") or (self.store.get(self.sid) or {}).get("kind") or "")
        # P5-2: a wall-clock budget, because a local model's constraint is time, not dollars.
        # On expiry the loop stops calling tools and is asked for the report it can write now.
        try:
            budget_s = int(getattr(self.cfg, "desk_run_max_seconds", lambda: 0)())
        except Exception:  # noqa: BLE001
            budget_s = 0
        started_at = time.monotonic()
        deadline_notice_sent = False
        for round_idx in range(self.max_rounds):
            self._compact()
            # Keep the lease alive. A round can take minutes (a large backtest), so this
            # is the heartbeat that lets a restart distinguish "still working" from
            # "died mid-run".
            try:
                self.store.refresh_lease(self.sid, self._lease)
            except Exception:  # noqa: BLE001 — a lease refresh must not fail a run
                log.debug("could not refresh the lease for %s", self.sid, exc_info=True)
            rounds_left = self.max_rounds - round_idx
            if budget_s and not deadline_notice_sent and time.monotonic() - started_at > budget_s:
                deadline_notice_sent = True
                self.store.append_event(
                    self.sid,
                    "budget",
                    "Wall-clock budget of {}s reached; asking for the report".format(budget_s),
                )
                self._append(
                    "user",
                    "TIME BUDGET EXHAUSTED ({n}s). Do not call any more tools. Reply now with "
                    "your final report as a single JSON object: {{\"report\": \"...\"}}, and say "
                    "plainly which checks you did not get to.".format(n=budget_s),
                )
            if rounds_left <= 3 and not self._converged_nudged:
                self._converged_nudged = True
                self._append(
                    "user",
                    "IMPORTANT: you have only {n} tool rounds left. Stop exploring. "
                    "Analyze the evidence you already collected and reply with your "
                    "final report now: {{\"report\": \"...\"}} (single JSON object, "
                    "no other tool calls).".format(n=rounds_left),
                )
            if rounds_left <= 1:
                # Hard stop: the very last round must produce the report.
                self._append(
                    "user",
                    "This is your LAST round. You MUST reply now with your final "
                    "report as a single JSON object: {{\"report\": \"...\"}}. "
                    "No more tool calls.",
                )
            # Recomputed every round: a `use_skill` call earlier in this run narrows the
            # set for the very next request, which is the point of activation.
            tools = self._skill_tools()
            while True:
                try:
                    reply = llm.call(
                        self.client,
                        self.messages,
                        tools,
                        role="brief",
                        round=round_idx + 1,
                        prompt_id=self.prompt_id,
                        prompt_version=self.prompt_version,
                    )
                    break
                except LLMError as exc:
                    if "429" in str(exc) and rate_resets < 3:
                        # Provider quota / rate limit: pause and retry the SAME
                        # round. `continue` on the outer loop burned a round per
                        # retry, so a rate-limited run died claiming its budget
                        # was exhausted.
                        rate_resets += 1
                        self.store.append_event(
                            self.sid, "rate_limit", "Provider rate limit; pausing 30s and retrying."
                        )
                        self.store.set_status(self.sid, "running")
                        time.sleep(30)
                        continue
                    message = "LLM error: {}".format(exc)
                    self.store.append_event(self.sid, "error", message)
                    self._save_replay()
                    self.store.set_status(self.sid, "error", error=message)
                    return {"status": "error", "error": str(exc)}
                except Exception as exc:  # noqa: BLE001
                    # A provider raising an unexpected exception type (requests
                    # internals, KeyError on a malformed SSE payload, RuntimeError,
                    # ...) must fail the SESSION cleanly — never propagate out of
                    # run() and kill the scheduler/API thread with a traceback.
                    log.exception("Unexpected provider failure for %s", self.sid)
                    message = (
                        "Provider crashed unexpectedly ({}: {}); session failed cleanly.".format(
                            type(exc).__name__, str(exc)[:300]
                        )
                    )
                    self.store.append_event(self.sid, "error", message)
                    self._save_replay()
                    self.store.set_status(self.sid, "error", error=message)
                    return {"status": "error", "error": "{}: {}".format(type(exc).__name__, exc)}

            tool_calls = reply.get("tool_calls") or []
            if reply.get("error"):
                raw = (reply.get("raw") or "").strip()
                detail = ""
                if raw:
                    detail = "\nModel reply: {}".format(_truncate(raw, 500))
                self.store.append_event(
                    self.sid,
                    "error",
                    "Malformed model reply: {}{}".format(reply["error"], detail),
                )
                self._append(
                    "user",
                    "Your previous reply was not valid JSON for a tool call. Reply with EXACTLY one JSON "
                    'object — either {"tool": {"name": "...", "args": {...}}} or the batched form '
                    '{"tool_calls": [{"name": "...", "args": {...}}, ...]} — and nothing else.',
                )
                continue
            if tool_calls:
                if self.news_as_of:
                    tool_calls = [
                        {**tc, "args": {**(tc.get("args") or {}), "as_of": self.news_as_of}}
                        if tc.get("name") in {"market_news", "search_news_archive"} else tc
                        for tc in tool_calls
                    ]
                # Independent reads run concurrently; the bookkeeping below stays
                # strictly sequential and in the model's own order.
                prefetched = self._prefetch_read_only(tool_calls)
                for idx, tc in enumerate(tool_calls):
                    name, args = tc.get("name", ""), tc.get("args") or {}
                    self._append(
                        "assistant",
                        json.dumps({"tool": {"name": name, "args": args}}),
                    )
                    if self.editorial and name not in EDITORIAL_TOOLS:
                        result = self._invoke_research_tool(name, args)
                        self.store.append_event(self.sid, "tool", f"**{name}** withheld for editorial research.")
                        self._append("result", json.dumps({"result": result}))
                        continue
                    sig = _tool_signature(name, args)
                    if sig in self._executed and name not in _NEVER_SKIP_DUPLICATES:
                        # Model is re-running an identical experiment: skip it,
                        # hand back a SHORT cached-result excerpt and nudge it
                        # forward. Full payload is not re-embedded — that fed a
                        # compaction/amnesia feedback loop (29 dupes on 08-24).
                        self.store.append_event(
                            self.sid,
                            "tool",
                            "**{name}** skipped — identical to an earlier call (cached).".format(name=name),
                        )
                        self._append("user", self._duplicate_notice(name, self._executed[sig]))
                        continue
                    if sig in self.shared_cache and sig not in self._executed:
                        # Feature #4: another panelist already computed this
                        # exact experiment — reuse the shared evidence.
                        summary = self.shared_cache[sig]
                        producer = self.shared_producers.get(sig, self.shared_label)
                        self._executed[sig] = summary
                        self._capture_tool_call(name, args, summary)
                        self.store.append_event(
                            self.sid,
                            "tool",
                            "**{name}** reused shared evidence computed by **{producer}** (panel cache).".format(
                                name=name, producer=producer
                            ),
                        )
                        self._append(
                            "user",
                            "This exact experiment **{name}** was already computed by **{producer}** in "
                            "this panel; reusing that result to save cost. Do NOT re-run it -- "
                            "either run a NEW experiment or finish with {{\"report\": \"...\"}}.".format(
                                name=name, producer=producer
                            ),
                        )
                        inner = summary if summary.startswith("{") else json.dumps(summary)
                        self._append("result", '{"result": ' + inner + "}")
                        self.store.append_step(
                            self.sid,
                            {
                                "time": time.time(),
                                "tool": name,
                                "args": args,
                                "ok": True,
                                "duration_s": 0.0,
                                "summary": summary,
                                "shared_from": producer,
                            },
                        )
                        continue
                    self.store.append_event(
                        self.sid,
                        "tool",
                        "Calling **{name}**".format(name=name) +
                        (" with " + _truncate(args, 400) if args else ""),
                    )
                    pre = prefetched.get(idx)
                    if pre is not None:
                        # Already executed concurrently above; only the bookkeeping
                        # below stays in this thread, in the model's own order.
                        result, ok, dt = pre
                    else:
                        t0 = time.time()
                        gate = self._hitl_gate(name, args)
                        if gate:
                            verdict = self._await_approval(name, args, gate)
                            if verdict == "rejected":
                                self.store.append_event(
                                    self.sid, "tool",
                                    "**{name}** skipped - rejected by the user.".format(name=name),
                                )
                                self._append(
                                    "user",
                                    "You requested **{name}** but the user rejected it. Do NOT retry this "
                                    "exact call; pick a smaller/cheaper experiment or finish the report.".format(name=name),
                                )
                                continue
                            if verdict == "timeout":
                                self.store.append_event(
                                    self.sid, "tool",
                                    "**{name}** skipped - approval timed out.".format(name=name),
                                )
                                self._append(
                                    "user",
                                    "Approval for **{name}** timed out, so it was not run. Choose a smaller "
                                    "experiment or finish the report.".format(name=name),
                                )
                                continue
                        try:
                            result = self._invoke_research_tool(name, args)
                            ok = True
                        except Exception as exc:  # noqa: BLE001
                            result = {"error": str(exc)}
                            ok = False
                        dt = round(time.time() - t0, 2)
                    if isinstance(result, dict) and (result.get("ok") is False or result.get("error") or result.get("withheld")):
                        ok = False
                    evidence = {}
                    is_evidence_tool = name in (
                        "technicals_snapshot", "walk_forward", "backtest", "company_facts", "hmm_regimes",
                        "market_sentiment", "strategy_compare", "monte_carlo", "parameter_sweep", "strategy_significance",
                        "earnings_calendar", "live_quotes",
                    ) or (
                        name == "get_economy_state" and "vintage" in args
                    )
                    if ok and is_evidence_tool and isinstance(result, dict):
                        raw = json.dumps(result, sort_keys=True, separators=(",", ":"), default=str).encode()
                        evidence = {"evidence": {
                            "schema_version": 1, "tool": name,
                            "symbol": str(result.get("symbol") or args.get("symbol") or "").upper(),
                            "retrieved_at": time.time(),
                            "as_of": result.get("as_of_timestamp") or result.get("as_of") or args.get("end"),
                            "completed_through": result.get("completed_through"),
                            "result_sha256": hashlib.sha256(raw).hexdigest(),
                            "partial": bool(result.get("partial_bar")),
                            "source_url": result.get("source_url") if name in ("company_facts", "get_economy_state") else None,
                            "series_id": result.get("series_id") if name == "get_economy_state" else None,
                            "unit": result.get("unit") if name == "get_economy_state" else None,
                            "bar_provenance": result.get("bar_provenance") if name == "technicals_snapshot" else None,
                        }}
                        if len(raw) <= 256_000:
                            evidence["evidence_result"] = raw.decode()
                    if ok:
                        try:
                            from .experiments import experiment_store

                            experiment_store().record(
                                name,
                                args,
                                result,
                                session_id=self.sid,
                                source="agent",
                                owner=getattr(self, "owner_user", ""),
                            )
                        except Exception:  # noqa: BLE001
                            pass
                        self._record_sources(name, result)
                        if name == "use_skill":
                            self._activate_skill(result)
                    summary = _truncate(result, result_chars_for(name, 1800))
                    if ok:
                        self._capture_tool_call(name, args, summary)
                    self._executed[sig] = summary
                    # Keep the "what I already ran" ledger CURRENT, not merely present.
                    # It used to be refreshed only inside _compact(), so between
                    # compactions it listed a stale subset -- the model could not see
                    # what it had just run, and re-requested it. Cheap: it rewrites a
                    # single message from the newest 40 signatures.
                    try:
                        self._update_ledger()
                    except Exception:  # noqa: BLE001
                        pass
                    # feature #4: publish this experiment to the panel's shared
                    # evidence so other panelists reuse it instead of re-running.
                    # Only a SUCCESS is evidence: publishing a failed call made the
                    # next panelist reason over an error it believed was a result.
                    if ok:
                        self.shared_cache[sig] = summary
                        self.shared_producers[sig] = self.shared_label
                    # Embed the result JSON as raw text (not double-encoded)
                    # so tool payloads don't pay a ~2x token tax from escaping.
                    inner = summary if summary.startswith("{") else json.dumps(summary)
                    self._append("result", '{"result": ' + inner + "}")
                    self.store.append_step(
                        self.sid,
                        {
                            "time": time.time(),
                            "tool": name,
                            "args": args,
                            "ok": ok,
                            **evidence,
                            "duration_s": dt,
                            "summary": summary,
                            # Which round produced this step. The ledger stamps every LLM
                            # call with its round, so this is what lets /trajectory join a
                            # step to the tokens and cost of the call that requested it.
                            "round": round_idx + 1,
                        },
                    )
                    self.store.append_event(
                        self.sid,
                        "result",
                        "**{name}** {status} ({dt}s)".format(
                            name=name,
                            status="-> OK" if ok else "-> ERROR",
                            dt=dt,
                        ),
                    )
                continue

            # No tool call: the model provided a report (or raw text).
            report = reply.get("report") or reply.get("content") or ""
            if not report.strip():
                self._empty_count += 1
                if self._empty_count >= 3:
                    # The model is reachable but returning nothing — retrying
                    # forever would just burn the round budget. Fail clearly.
                    message = (
                        "Model returned empty content {} times in a row. Check that the "
                        "configured model is loaded and reachable (or that a real API key "
                        "is set for the provider), then re-run.".format(self._empty_count)
                    )
                    self.store.append_event(self.sid, "error", message)
                    self._save_replay()
                    self.store.set_status(self.sid, "error", error=message)
                    return {"status": "error", "error": "model returned empty content"}
                self.store.append_event(self.sid, "error", "Empty model response; retrying with a nudge.")
                # Nudge the model: empty replies are common when a thinking model
                # only emits reasoning_content, or the protocol got confused.
                self._append(
                    "user",
                    "Your previous reply was EMPTY. Reply with EXACTLY ONE of:\n"
                    '- a tool call: {"tool": {"name": "...", "args": {...}}}\n'
                    '- your final report: {"report": "..."}  (or plain text)\n'
                    "Put the answer in the normal text/content field, not in any "
                    "thinking/reasoning field. Nothing else.",
                )
                continue
            self._empty_count = 0
            # Guard against thinking models emitting a short progress note without
            # tool calls (e.g. "I'll validate sma_cross next...") and exiting early,
            # or stopping before completing the required research checklist.
            if self.cfg.provider() != "mock" and rounds_left > 1 and not self._pending_report:
                if (
                    session_kind not in ("chat", "panel_member")
                    and self._interim_nudges < 2
                    and _looks_like_interim_reply(report)
                ):
                    self._interim_nudges += 1
                    self.store.append_event(
                        self.sid,
                        "report",
                        "Short interim reply without tool calls; nudging model to continue "
                        "({}/2).".format(self._interim_nudges),
                    )
                    self._append("assistant", report.strip())
                    self._append(
                        "user",
                        "You replied with a short status note instead of calling tools or writing "
                        "the full report. Do NOT narrate your next step without calling a tool — "
                        "either emit your next tool call(s) now, or write the complete final report "
                        "with all required sections, evidence trail, and verdict.",
                    )
                    continue
                if self._checklist_nudges < 1:
                    missing = _missing_report_checklist(
                        session_kind, report, self._executed, editorial=self.editorial
                    )
                    if missing:
                        self._checklist_nudges += 1
                        checklist = "\n".join(f"- [ ] {item}" for item in missing)
                        self.store.append_event(
                            self.sid,
                            "report",
                            "Final-report checklist missing {} item(s); requesting completion.".format(
                                len(missing)
                            ),
                        )
                        self._append("assistant", report.strip())
                        self._append(
                            "user",
                            "Before finalizing, your draft is missing required checklist items:\n"
                            f"{checklist}\n\n"
                            "Complete every unchecked item above (calling any missing tools first "
                            "if needed), then output the full final report.",
                        )
                        continue
            # Feature: truncated-report continuation. Thinking models
            # (qwen3.x / gemma) can burn the whole output budget on
            # reasoning_content, so the report text arrives cut mid-sentence
            # with finish_reason="length". Instead of accepting the truncated
            # report as final, ask the model to continue from where it stopped.
            if (reply.get("finish_reason") or "") == "length" and self._continuations < 3:
                self._continuations += 1
                self.store.append_event(
                    self.sid,
                    "report",
                    "Report hit the output token limit; asking the model to continue "
                    "(continuation {}/3).".format(self._continuations),
                )
                # Put the partial report back into the conversation so the
                # model can see exactly where it stopped and continue from there.
                partial = (report or "").strip()
                self._pending_report = (self._pending_report + "\n\n" + partial).strip()
                if partial:
                    self._append("assistant", partial)
                finish_note = ("Finish the editorial report and its sources." if self.editorial
                               else "Finish the report completely, including any ## TRADE PLAN block.")
                self._append(
                    "user",
                    "Your previous reply was cut off (output token limit reached). "
                    "Continue writing the report from EXACTLY where you stopped. "
                    "Do NOT repeat what you already wrote. Keep the same format. "
                    f"{finish_note} Reply with the continuation only.",
                )
                continue
            # If the report was assembled across continuation rounds, prepend
            # the accumulated partial text to the final continuation.
            if self._pending_report:
                report = (self._pending_report + "\n\n" + report).strip()
                self._pending_report = ""
            # append a Sources section from the articles/sentiment the model
            # actually read, so claims are always citable even if the model
            # forgot to list them itself
            if self._read_sources or self._sources:
                header = "## Sources"
                if header not in report:
                    read_uniq = list(dict.fromkeys(self._read_sources))
                    read_set = set(read_uniq)
                    other_uniq = [s for s in dict.fromkeys(self._sources) if s not in read_set]
                    chosen = read_uniq + other_uniq[: max(0, 12 - len(read_uniq))]
                    if chosen:
                        report = report.rstrip() + "\n\n" + header + "\n\n" + "\n".join(chosen) + "\n"
            self._save_replay()
            self.store.append_event(self.sid, "report", report)
            trade_plan: list = []
            evidence_trails: list = []
            try:
                from .morning import (
                    evidence_coverage,
                    extract_evidence_trails,
                    extract_trade_plan,
                    flag_missing_evidence,
                )

                trade_plan = [] if self.editorial else extract_trade_plan(report) or []
                evidence_trails = extract_evidence_trails(report) or []
                # Soft, non-blocking evidence nudge: if a trade idea has no
                # evidence trail (news/sentiment + math), append a warning line
                # to the report instead of dropping the idea. Persist the
                # corrected report so the Plans page shows the warning too.
                warned = flag_missing_evidence(report, trade_plan, evidence_trails)
                if warned != report:
                    report = warned
                    self.store.update(self.sid, report=report)
                cov = evidence_coverage(trade_plan, evidence_trails, report)
                self.store.update(
                    self.sid,
                    evidence_trails=evidence_trails,
                    evidence_coverage=cov,
                )
                # Machine-readable evidence event for verifiers / UI
                try:
                    n_trailed = len(cov.get("trailed") or [])
                    n_plan = len(trade_plan or [])
                    cov_pct = cov.get("coverage_pct")
                    pct_s = f"{int(round(cov_pct * 100))}%" if cov_pct is not None else "n/a"
                    missing_s = ", ".join(cov.get("missing") or []) or "none"
                    self.store.append_event(
                        self.sid,
                        "evidence",
                        "Evidence: {}/{} ideas trailed ({}). Missing: {}.".format(
                            n_trailed, n_plan, pct_s, missing_s
                        ),
                    )
                except Exception:
                    pass
            except Exception:  # noqa: BLE001
                log.warning("trade-plan/evidence extraction failed for %s", self.sid)
            # Q2-8: a desk plan is checked against the candidate list, its ledger ids and the executor's
            # arithmetic before it is published. Off-list symbols and invented positions are rejected here,
            # and every executable idea carries the size/risk the digest and Today will show.
            _session_brief = (self.store.get(self.sid) or {}).get("brief") or {}
            if str(_session_brief.get("kind") or "") in ("desk", "stock") and trade_plan:
                try:
                    from .desk_post import postprocess

                    client = None
                    _mode = str(_session_brief.get("mode") or "paper").lower()
                    try:
                        from ..main import _alpaca_client

                        client = _alpaca_client(_mode != "live")
                    except Exception:  # noqa: BLE001
                        client = None
                    owner = str(_session_brief.get("owner_user") or "")
                    ledger_rows = []
                    ledger_mod = None
                    try:
                        from ..portfolio import ledger as ledger_mod

                        ledger_rows = ledger_mod.ledger_store().list(
                            status="open", owner=owner or None, limit=500
                        )
                    except Exception:  # noqa: BLE001
                        ledger_rows = []
                    try:
                        from ..portfolio.policy import load as load_policy

                        policy = load_policy(owner)
                    except Exception:  # noqa: BLE001
                        policy = None
                    trade_plan, _post = postprocess(
                        trade_plan,
                        candidate_symbols=set(_session_brief.get("candidate_symbols") or set()),
                        screen_evidence=_session_brief.get("screen_evidence"),
                        live_positions={
                            str(r["id"]): str(r["symbol"]).strip().upper() for r in ledger_rows
                            if r.get("id") and r.get("symbol") and r.get("tradable", True)
                            and str(r.get("account_mode") or "paper") == _mode
                        },
                        client=client,
                        ledger=ledger_mod.ledger_store() if ledger_rows and ledger_mod else None,
                        policy=policy,
                        owner=owner,
                        policy_mode=_mode,
                        plan_id=self.sid,
                        report=report,
                        require_evidence=True,
                        evidence_steps=(self.store.get(self.sid) or {}).get("steps") or [],
                    )
                    if _post.get("off_list"):
                        self.store.append_event(
                            self.sid,
                            "postprocess",
                            "Rejected off-list idea(s): " + ", ".join(_post["off_list"]),
                        )
                    if _post.get("missing_evidence"):
                        self.store.append_event(
                            self.sid,
                            "evidence",
                            "Desk research incomplete for " + ", ".join(_post["missing_evidence"])
                            + ". Open and add ideas with gaps were refused.",
                        )
                except Exception as exc:  # noqa: BLE001 — preserve the run while blocking unchecked actions
                    log.warning("desk post-processing failed for %s: %s", self.sid, exc)
                    for idea in trade_plan:
                        idea.pop("computed", None)
                        idea.pop("screen_evidence", None)
                        idea["evidence_gaps"] = ["desk research checks unavailable"]
                        if str(idea.get("action") or "open").lower() not in ("hold", "none"):
                            idea["rejected_reason"] = "Desk plan checks unavailable. Review this action after rerunning the plan."

            position_reviews = None
            if brief.get("kind") == "desk" and isinstance(brief.get("held_positions"), dict):
                from .desk_post import held_position_reviews

                position_reviews = held_position_reviews(brief["held_positions"], trade_plan)
                if any(item["status"] != "reviewed" for item in position_reviews):
                    self.store.append_event(self.sid, "evidence", "Desk Run contains open positions requiring review.")
            self.store.update(self.sid, trade_plan=trade_plan, held_position_reviews=position_reviews)
            if trade_plan:
                self.store.append_event(
                    self.sid, "plan",
                    "Trade plan parsed: {} idea(s).".format(len(trade_plan)),
                )
            # Feature #24: claim provenance — "no number without a tool call".
            # Classify every number in the final report against the tool calls
            # captured during this run, store the summary on the run record and
            # append a short PROVENANCE block to the stored/published report.
            # Additive + wrapped: a failure here must not block delivery.
            report_core = report
            self.store.update(self.sid, report_core=report_core)
            try:
                from .provenance import analyze_provenance, provenance_block

                prov = analyze_provenance(
                    report,
                    self.tool_calls,
                    model=self.cfg.model(),
                    report_ts=time.time(),
                    steps=(self.store.get(self.sid) or {}).get("steps") or [],
                )
                block = provenance_block(prov)
                if block:
                    report = report.rstrip() + "\n\n" + block + "\n"
                self.store.update(
                    self.sid,
                    provenance=prov,
                    tool_calls=self.tool_calls,
                    report=report,
                )
                if prov.get("total_numbers"):
                    self.store.append_event(
                        self.sid,
                        "provenance",
                        "Provenance: {s}/{n} numbers sourced from tool results.".format(
                            s=prov["sourced"], n=prov["total_numbers"]
                        ),
                    )
            except Exception:  # noqa: BLE001
                log.warning("provenance post-processing failed for %s", self.sid)
            # Verify-before-publish ordering (v0.4): run critic, adversarial debate,
            # risk triad, decision logging, and claim linting BEFORE persisting the
            # published plan or dispatching notifications, so no unverified draft ever
            # leaks to Telegram or Plans.
            session = self.store.get(self.sid) or {}
            brief = session.get("brief", {})

            critique = self._run_critic(report)
            if critique:
                self.store.update(self.sid, critique=critique)
                self.store.append_event(
                    self.sid,
                    "critique",
                    "Critic pass: score {score}, {n} risks, {m} caveats".format(
                        score=critique.get("score") if critique.get("score") is not None else "—",
                        n=len(critique.get("risks") or []),
                        m=len(critique.get("caveats") or []),
                    ),
                )
            # TradingAgents-style adversarial debate + risk triad (post-report).
            # Both are additive: failures degrade to no-op, brief still delivers.
            debate = None if self.editorial else self._run_debate(report)
            triad = None
            if trade_plan:
                triad = self._run_triad(trade_plan, report)
            # Record the debate as an episode so future briefs get a track
            # record and plan evaluation can link outcomes back (Wave 2).
            # Brief-kind sessions only: ad-hoc research isn't a debated call.
            try:
                if not self.editorial and str(brief.get("kind") or "") in DEBATE_BRIEF_KINDS:
                    from .knowledge import EpisodeStore

                    eps = EpisodeStore()
                    symbols = [i.get("symbol") for i in trade_plan if i.get("symbol")] or (
                        brief.get("symbols") or []
                    )
                    ideas_ep = [
                        {
                            "symbol": i.get("symbol"),
                            "side": i.get("side") or i.get("direction"),
                            "stance": debate.get("stance") if debate else "",
                            "risk_score": i.get("risk_score"),
                            "sizing": i.get("sizing"),
                        }
                        for i in trade_plan
                        if isinstance(i, dict)
                    ]
                    roles_ep: list[dict] = []
                    try:
                        if isinstance(debate, dict):
                            for role_key in ("bull", "bear"):
                                turns = debate.get(role_key) or []
                                if not isinstance(turns, list) or not turns:
                                    continue
                                turn = turns[-1]
                                if not isinstance(turn, dict):
                                    continue
                                args = [str(a) for a in (turn.get("arguments") or []) if str(a).strip()]
                                if not args:
                                    continue
                                roles_ep.append(
                                    {
                                        "role": role_key,
                                        "claim": "; ".join(args[:2])[:220],
                                        "confidence": turn.get("confidence"),
                                    }
                                )
                    except Exception:  # noqa: BLE001
                        roles_ep = []
                    ep_kwargs: dict = {}
                    if roles_ep:
                        ep_kwargs["roles"] = roles_ep
                    rec = eps.add(
                        ts=time.time(),
                        kind="debate",
                        symbols=list(symbols),
                        stance=(debate or {}).get("stance", ""),
                        ideas=ideas_ep,
                        session_id=self.sid,
                        **ep_kwargs,
                    )
                    self.store.update(self.sid, episode_id=rec.get("id", ""))
            except Exception as exc:  # noqa: BLE001
                log.warning("Episode recording failed for %s: %s", self.sid, exc)
            # Append DEBATE/RISK TRIAD sections to the stored report before publication.
            sections = _debate_sections(debate, triad)
            if sections:
                report = report.rstrip() + "\n\n" + sections + "\n"
                self.store.update(self.sid, report=report)

            # Decision ledger (feature #94)
            self._record_decisions(trade_plan, brief, report)

            # Feature #73: tool-grounded claim linter — verify numbers before publication.
            lint = None
            try:
                from .claimlinter import lint_report_semantic, verify_evidence_invocations

                steps = (self.store.get(self.sid) or {}).get("steps") or []
                lint = lint_report_semantic(report_core, steps)
                lint["invocations"] = verify_evidence_invocations(trade_plan, steps)
                self.store.update(self.sid, lint=lint)
                if lint.get("grounded_share") is not None:
                    flagged = lint["metric_ungrounded_count"]
                    self.store.append_event(
                        self.sid,
                        "lint",
                        "Evidence check: {pct}% of numbers traceable to tool results{extra}.".format(
                            pct=round(lint["grounded_share"] * 100),
                            extra="; {} flagged".format(flagged) if flagged else "",
                        ),
                    )
            except Exception:  # noqa: BLE001
                pass

            # Publish verified deliverable to Plans, record shadows, and notify.
            publish = not self.editorial and (bool(trade_plan) or brief.get("kind") in PUBLISH_BRIEF_KINDS)
            if publish:
                try:
                    from .plan import plan_store

                    created = session.get("created_at") or 0
                    plan = plan_store().create(
                        title=brief.get("title", "Research brief") or "Research brief",
                        report=report,
                        market_report=report,
                        trade_plan=trade_plan,
                        symbol=", ".join(brief.get("symbols") or []) if brief.get("symbols") else "",
                        session_id=self.sid,
                        date=time.strftime("%Y-%m-%d", time.localtime(created)) if created else None,
                        run_started_at=created or None,
                        run_finished_at=time.time(),
                        kind=str(brief.get("kind") or ""),
                        owner=session.get("owner_user"),
                        account_mode=_session_brief.get("mode") if brief.get("kind") == "desk" else None,
                        report_core=report_core,
                        held_position_reviews=position_reviews,
                    )
                    self.store.update(self.sid, plan_id=plan["id"])
                    if lint or critique:
                        try:
                            plan_store().attach_report_checks(plan["id"], lint=lint, critique=critique)
                        except Exception as exc:  # noqa: BLE001
                            log.warning("attach_report_checks failed for %s: %s", self.sid, exc)
                    if str(brief.get("kind") or "") not in ("desk", "stock"):
                        refused_ideas = [
                            i
                            for i in (trade_plan or [])
                            if isinstance(i, dict)
                            and i.get("rejected_reason")
                            and str(i.get("action") or "open") in ("open", "add")
                        ]
                        if refused_ideas:
                            try:
                                from ..portfolio import shadow as shadow_mod

                                shadow_mod.record(
                                    refused_ideas,
                                    plan_id=plan["id"],
                                    owner=str(session.get("owner_user") or ""),
                                    source=str(brief.get("kind") or "morning"),
                                )
                            except Exception as exc:  # noqa: BLE001
                                log.debug("shadow record skipped: %s", exc)
                    try:
                        from ..notify import configured as _notify_configured

                        if _notify_configured():
                            from ..modules.notify.router import api_notify_plan

                            api_notify_plan(plan["id"], {"mode": "paper"})
                    except Exception as exc:  # noqa: BLE001
                        log.debug("plan digest not sent: %s", exc)
                except Exception:  # noqa: BLE001
                    pass
            self.store.set_status(self.sid, "done")
            if not self.editorial:
                self._distill_knowledge(brief, trade_plan, critique)
            return {"status": "done", "report": report, "critique": critique}

        message = "Hit the {} tool-round budget without a report.".format(self.max_rounds)
        self.store.append_event(self.sid, "error", message)
        self._save_replay()
        self.store.set_status(self.sid, "error", error=message)
        return {"status": "error", "error": "budget exceeded"}


def run_agent(
    cfg: AgentConfig,
    store: SessionStore,
    session_id: str,
    extra_context: str = "",
    shared_cache: dict | None = None,
    shared_label: str = "",
    shared_producers: dict | None = None,
) -> dict:
    try:
        return AgentRunner(
            cfg,
            store,
            session_id,
            shared_cache=shared_cache,
            shared_label=shared_label,
            shared_producers=shared_producers,
        ).run(extra_context)
    except Exception as exc:  # noqa: BLE001
        log.exception("Agent run failed for %s", session_id)
        message = "Agent crashed: {}".format(exc)
        try:
            store.append_event(session_id, "error", message)
            store.set_status(session_id, "error", error=message)
        except Exception:  # noqa: BLE001
            log.exception("failed to persist error")
        return {"status": "error", "error": str(exc)}

def render_memory_block(hits: list[dict[str, Any]]) -> str:
    """Format retrieved memory for the system prompt, or "" when there is none.

    Extracted from ``AgentRunner.run`` so the injection can be tested without
    invoking a model: it used to be twelve inline lines inside the run loop, so
    the only way to check it was to run the agent.

    Teaches are marked ``[teach]`` so the model can tell a deliberate lesson from
    an incidental observation; everything else is labelled with its source.
    ``tests/test_rag.py`` pins both the marker and the section-15.1 property that
    the block visibly changes once a teach exists.
    """
    if not hits:
        return ""
    snippets = [
        "[teach] {}".format(h["text"])
        if h.get("kind") == "teach"
        else "[{}] {}".format(h.get("source"), h["text"])
        for h in hits
    ]
    return (
        "\nMemory from past sessions/journal (treat as hypotheses to "
        "verify, not facts):\n" + "\n".join("- " + t for t in snippets) + "\n\n"
    )
