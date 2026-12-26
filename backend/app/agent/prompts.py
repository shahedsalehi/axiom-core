"""The prompt registry (feature #93): one addressable, versioned, editable home
for every prompt Axiom sends to a model.

**Why this exists.** All sixteen prompts used to be hardcoded Python constants
scattered across eight modules, so the answer to "what exactly did the morning
brief tell the model?" was "read the source", and the answer to "can I change it?"
was "edit Python and restart". Neither is acceptable once research is published: a
published result has to state which prompt produced it, and the person running the
desk has to be able to tune that prompt without a deploy.

**How it works.** Every prompt keeps its constant in its own module — nothing moved,
so every existing import still resolves. The registry adds:

``BUILTIN``
    the catalogue: id → (label, kind, description, variables, the constant's text).
    This is version **0**, and it is immutable: it is the reset target and the thing
    a published artifact can always be compared against.
``prompt_templates`` / ``prompt_versions``
    SQLite rows (schema v12) holding every version a human *published*, plus which
    one is active. There is no row until someone edits something, so a fresh install
    has an empty registry that behaves exactly like the old hardcoded prompts.

**Resolution order for the active body:** the DB's ``active_version`` → version 0
(the shipped constant). A missing, unreadable or corrupt row therefore degrades to
the shipped prompt and logs; the agent can never be left without a system prompt.

**Rendering.** Bodies are ``str.format`` templates and several contain literal
``{{``/``}}`` (the briefs embed JSON examples). :meth:`render` uses ``format_map``
over a missing-key recorder, so:
  - a variable the caller forgot becomes an empty string and is *reported* in
    ``missing`` rather than raising ``KeyError`` mid-run;
  - one literal brace typo in an edited prompt cannot 500 the endpoint or crash a
    research run.

Usage:
    from app.agent.prompts import prompt_registry
    r = prompt_registry().render("brief.morning", today=..., snapshot=...)
    r.text, r.prompt_id, r.version, r.sha
"""

from __future__ import annotations

import difflib
import logging
import threading
from dataclasses import dataclass
from typing import Any

from app.audit.store import AuditStore, audit_store, sha16

log = logging.getLogger("axiom.agent.prompts")

#: Version 0 is always the shipped constant and can never be overwritten.
BUILTIN_VERSION = 0


@dataclass(frozen=True)
class PromptTemplate:
    """One addressable prompt: its identity, its variables, and its shipped body.

    ``format_mode`` records **how the prompt was substituted before this registry
    existed**, and getting it wrong is not cosmetic:

    ``"format"``
        the body is a ``str.format`` template, so doubled ``{{``/``}}`` are literal
        braces — which is how the briefs embed their JSON examples.
    ``"replace"``
        the body was substituted with a plain ``str.replace`` and contains a single
        ``{var}`` placeholder sitting inside literal JSON. Running ``format`` over it
        raises, and a naive fix that "escaped the braces" would silently rewrite the
        JSON examples a model is meant to copy.
    """

    id: str
    label: str
    kind: str
    description: str
    variables: tuple[str, ...]
    body: str
    format_mode: str = "format"


def _builtin() -> dict[str, PromptTemplate]:
    """The catalogue, built lazily so importing this module cannot import the world.

    ``runner``, ``panel`` and ``morning`` are heavy (they pull the tool registry and
    the data layer), and this module is imported from the API surface and the audit
    page. Resolving the bodies on first use keeps ``import app.agent.prompts`` cheap
    and avoids a cycle with ``runner`` (which imports this module to render).
    """
    from .brief import PARSE_SYSTEM
    from .critic import CRITIC_SYSTEM
    from .debate import BEAR_SYSTEM, BULL_SYSTEM, MANAGER_SYSTEM
    from ..earnings import _SENTIMENT_SYSTEM, _SUMMARY_SYSTEM
    from ..econ.brief import NARRATOR_SYSTEM, REPORT_SYSTEM
    from .llm import TOOL_PROTOCOL
    from .desk import DESK_BRIEF
    from .morning import CRYPTO_BRIEF, EDITORIAL_SYSTEM_PROMPT, EVENING_BRIEF, MORNING_BRIEF, WEEKLY_BRIEF
    from .stock import STOCK_BRIEF
    from .panel import MODERATOR_SYSTEM, PANEL_ROLE_SYSTEM
    from .planner import _PLAN_SYSTEM
    from .risk_triad import RISK_TRIAD_SYSTEM
    from .runner import SYSTEM_PROMPT

    entries: list[PromptTemplate] = [
        PromptTemplate(
            id="agent.editorial",
            label="Editorial market research",
            kind="system",
            description="Governs the public-source research and draft format for editorial market briefs.",
            variables=(),
            body=EDITORIAL_SYSTEM_PROMPT,
            format_mode="replace",
        ),
        PromptTemplate(
            id="econ.research_report",
            label="Economic simulator research report (tool-using)",
            kind="system",
            description=(
                "Drives the investigative economy report: a bounded agent loop that calls "
                "the five econ tools (state, scenarios, transmission, portfolio stress, "
                "comparison) and writes a report with its workings attached. Edit this to "
                "change what the report must cover, how it investigates, or the reply "
                "protocol. The deterministic daily briefing is a separate prompt "
                "(econ.daily_briefing), which narrates findings without calling any tool."
            ),
            variables=("today", "max_rounds", "portfolio_note", "focus"),
            body=REPORT_SYSTEM,
            format_mode="format",
        ),
        PromptTemplate(
            id="econ.daily_briefing",
            label="Economic simulator daily briefing narrator",
            kind="system",
            description=(
                "Narrates the econ simulator's state and its deterministic anomaly "
                "findings into a daily macro briefing. Edit this to change the voice, the "
                "emphasis or the required JSON shape of every generated briefing. The "
                "findings are computed WITHOUT a model and passed in as evidence, so the "
                "prose is anchored to specific numbers rather than to impressions."
            ),
            variables=(
                "regime",
                "regime_confidence",
                "state_json",
                "findings_json",
                "suggested_experiments",
            ),
            body=NARRATOR_SYSTEM,
            format_mode="replace",
        ),
        PromptTemplate(
            id="agent.system",
            label="Research agent system prompt",
            kind="system",
            description=(
                "The main research loop's system message. Sets the working principles, "
                "the evidence-trail requirements and the tool-round budget."
            ),
            variables=("max_rounds", "today", "learnings_block", "economy_block", "skills_block"),
            body=SYSTEM_PROMPT,
        ),
        PromptTemplate(
            id="agent.tool_protocol",
            label="Tool-call protocol",
            kind="system",
            description=(
                "Appended to the system message whenever tools are offered. Defines the "
                "text-JSON call format and the batching rule."
            ),
            variables=("tools",),
            body=TOOL_PROTOCOL,
            # Substituted with str.replace historically: the body embeds single-braced
            # JSON examples that format() would try to interpret.
            format_mode="replace",
        ),
        PromptTemplate(
            id="brief.morning",
            label="Morning brief",
            kind="brief",
            description=(
                "The daily pre-market brief: recap, what is in play, validated trade "
                "ideas, plus the economic simulator's state and flagged anomalies."
            ),
            variables=("today", "snapshot", "economy_block"),
            body=MORNING_BRIEF,
        ),
        PromptTemplate(
            id="brief.weekly",
            label="Weekly brief",
            kind="brief",
            description=(
                "The weekly review: last week's move, the week ahead, validated ideas, "
                "plus the economic simulator's regime and macro signals."
            ),
            variables=("today", "snapshot", "economy_block"),
            body=WEEKLY_BRIEF,
        ),
        PromptTemplate(
            id="brief.crypto",
            label="Daily crypto brief",
            kind="brief",
            description="Crypto market structure over the top-N coins, with spot-style tickets.",
            variables=("today", "symbols", "snapshot"),
            body=CRYPTO_BRIEF,
        ),
        PromptTemplate(
            id="brief.evening",
            label="Evening brief",
            kind="brief",
            description="Market-close recap: session tape, sector rotation, catalysts, and tomorrow's setups.",
            variables=("today", "snapshot", "economy_block"),
            body=EVENING_BRIEF,
        ),
        PromptTemplate(
            id="brief.desk",
            label="Swing desk run",
            kind="brief",
            description="Daily swing desk deliverable: policy, book verdicts, and 0-3 funnel ideas.",
            variables=(
                "today",
                "policy_block",
                "stance_block",
                "planner_block",
                "book_block",
                "flags_block",
                "candidates_block",
                "setup_block",
                "regime_block",
                "data_date",
            ),
            body=DESK_BRIEF,
        ),
        PromptTemplate(
            id="brief.stock",
            label="Stock research report",
            kind="brief",
            description="Deep-dive single-stock or event research report with evidence trail.",
            variables=(
                "today",
                "symbol",
                "question",
                "snapshot",
                "policy_block",
                "book_block",
                "universe_note",
            ),
            body=STOCK_BRIEF,
        ),
        PromptTemplate(
            id="brief.parse",
            label="One-line brief parser",
            kind="extract",
            description="Turns a free-text request into the structured brief the form fills in.",
            variables=(),
            body=PARSE_SYSTEM,
        ),
        PromptTemplate(
            id="critic.system",
            label="Critic pass",
            kind="critic",
            description=(
                "The second-opinion pass that challenges a finished report's risks, caveats "
                "and strengths and scores it."
            ),
            variables=(),
            body=CRITIC_SYSTEM,
        ),
        PromptTemplate(
            id="debate.bull",
            label="Debate — bull researcher",
            kind="debate",
            description="The adversarial debate's long-side persona.",
            variables=(),
            body=BULL_SYSTEM,
        ),
        PromptTemplate(
            id="debate.bear",
            label="Debate — bear researcher",
            kind="debate",
            description="The adversarial debate's short-side persona.",
            variables=(),
            body=BEAR_SYSTEM,
        ),
        PromptTemplate(
            id="debate.manager",
            label="Debate — research manager",
            kind="debate",
            description="Synthesizes each debate round and decides whether another is needed.",
            variables=(),
            body=MANAGER_SYSTEM,
        ),
        PromptTemplate(
            id="risk.triad",
            label="Risk triad",
            kind="risk",
            description=(
                "Per-idea aggressive / conservative / neutral risk debate producing a risk "
                "score and a sizing decision."
            ),
            variables=(),
            body=RISK_TRIAD_SYSTEM,
        ),
        PromptTemplate(
            id="panel.moderator",
            label="Panel moderator",
            kind="panel",
            description="Synthesizes the panelists' independent reports into a consensus trade plan.",
            variables=(),
            body=MODERATOR_SYSTEM,
        ),
        PromptTemplate(
            id="panel.role.bull",
            label="Panel persona — bull",
            kind="panel",
            description="Role framing prefixed to a bull panelist's system message.",
            variables=(),
            body=PANEL_ROLE_SYSTEM["bull"],
        ),
        PromptTemplate(
            id="panel.role.bear",
            label="Panel persona — bear",
            kind="panel",
            description="Role framing prefixed to a bear panelist's system message.",
            variables=(),
            body=PANEL_ROLE_SYSTEM["bear"],
        ),
        PromptTemplate(
            id="panel.role.neutral",
            label="Panel persona — neutral arbiter",
            kind="panel",
            description="Role framing prefixed to a neutral panelist's system message.",
            variables=(),
            body=PANEL_ROLE_SYSTEM["neutral"],
        ),
        PromptTemplate(
            id="panel.role.researcher",
            label="Panel persona — independent researcher",
            kind="panel",
            description="Role framing prefixed to a plain researcher panelist's system message.",
            variables=(),
            body=PANEL_ROLE_SYSTEM["researcher"],
        ),
        PromptTemplate(
            id="planner.system",
            label="Plan-as-Contract compiler",
            kind="planner",
            description="Compiles a brief into the DAG of tasks the executor will run.",
            variables=(),
            body=_PLAN_SYSTEM,
        ),
        PromptTemplate(
            id="earnings.summary",
            label="Earnings summary extraction",
            kind="extract",
            description="Extracts a structured earnings summary from headlines.",
            variables=(),
            body=_SUMMARY_SYSTEM,
        ),
        PromptTemplate(
            id="earnings.sentiment",
            label="Headline sentiment extraction",
            kind="extract",
            description="Classifies headline sentiment for the earnings panel.",
            variables=(),
            body=_SENTIMENT_SYSTEM,
        ),
    ]
    return {entry.id: entry for entry in entries}


_builtin_cache: dict[str, PromptTemplate] | None = None
_builtin_lock = threading.Lock()


def builtin_catalogue() -> dict[str, PromptTemplate]:
    """The shipped prompt catalogue (cached after the first resolution)."""
    global _builtin_cache
    if _builtin_cache is None:
        with _builtin_lock:
            if _builtin_cache is None:
                _builtin_cache = _builtin()
    return _builtin_cache


def reset_builtin_cache() -> None:
    """Forget the cached catalogue (tests that monkeypatch a source constant)."""
    global _builtin_cache
    with _builtin_lock:
        _builtin_cache = None


@dataclass(frozen=True)
class RenderedPrompt:
    """A rendered body plus the identity a caller must persist alongside it."""

    text: str
    prompt_id: str
    version: int
    sha: str
    missing: tuple[str, ...] = ()

    def as_meta(self) -> dict[str, Any]:
        """``{prompt_id, prompt_version, system_text}`` for the audit capture layer."""
        return {"prompt_id": self.prompt_id, "prompt_version": self.version, "system_text": self.text}


class _MissingRecorder(dict):
    """A ``format_map`` mapping that records the keys it had to invent.

    ``str.format_map`` only calls ``__missing__`` for genuinely absent keys, which
    is exactly the set worth reporting — inventing a value keeps the run alive,
    reporting it keeps the edit honest.
    """

    def __init__(self, values: dict[str, Any]) -> None:
        super().__init__(values)
        self.missing: list[str] = []

    def __missing__(self, key: str) -> str:  # noqa: D105 — dunder documented above
        self.missing.append(key)
        return ""


class PromptRegistry:
    """Reads the shipped catalogue, layers published versions on top of it."""

    def __init__(self, store: AuditStore | None = None) -> None:
        self._store = store

    @property
    def store(self) -> AuditStore:
        return self._store if self._store is not None else audit_store()

    # ------------------------------------------------------------- catalogue --

    def list(self) -> list[dict[str, Any]]:
        """Every template, with its active version and whether it has been edited.

        Merges the shipped catalogue with whatever rows exist, so a template that
        was never touched still appears (with ``customized: False``).
        """
        catalogue = builtin_catalogue()
        rows: dict[str, dict] = {}
        try:
            for row in self.store.list_templates():
                rows[row["id"]] = row
        except Exception as exc:  # noqa: BLE001 — an unreadable registry degrades to builtin
            log.warning("could not read prompt templates; serving built-ins only: %s", exc)

        out: list[dict[str, Any]] = []
        for tid, entry in catalogue.items():
            row = rows.get(tid) or {}
            version = int(row.get("active_version") or BUILTIN_VERSION)
            out.append(
                {
                    "id": tid,
                    "label": entry.label,
                    "kind": entry.kind,
                    "description": entry.description,
                    "variables": list(entry.variables),
                    "active_version": version,
                    "customized": version > BUILTIN_VERSION,
                    "source": row.get("source") or "builtin",
                    "updated_at": float(row.get("updated_at") or 0.0),
                    "builtin_sha": sha16(entry.body),
                }
            )
        # A row for a template that no longer ships (a renamed id): surface it rather
        # than hiding it, so an orphan is visible instead of silently accumulating.
        for tid, row in rows.items():
            if tid in catalogue:
                continue
            out.append(
                {
                    "id": tid,
                    "label": row.get("label") or tid,
                    "kind": row.get("kind") or "other",
                    "description": row.get("description") or "(no longer shipped)",
                    "variables": row.get("variables") or [],
                    "active_version": int(row.get("active_version") or 0),
                    "customized": True,
                    "source": row.get("source") or "user",
                    "updated_at": float(row.get("updated_at") or 0.0),
                    "builtin_sha": "",
                    "orphan": True,
                }
            )
        out.sort(key=lambda t: (t["kind"], t["id"]))
        return out

    def get(self, template_id: str) -> dict[str, Any] | None:
        """One template with its bodies: builtin, active, and both SHAs."""
        entry = builtin_catalogue().get(template_id)
        meta = None
        if entry is None:
            # an orphaned row still deserves a readable page
            try:
                meta = self.store.get_template(template_id)
            except Exception:  # noqa: BLE001
                meta = None
            if meta is None:
                return None
            return {
                "id": template_id,
                "label": meta.get("label") or template_id,
                "kind": meta.get("kind") or "other",
                "description": meta.get("description") or "(no longer shipped)",
                "variables": meta.get("variables") or [],
                "builtin": {"version": BUILTIN_VERSION, "body": "", "sha": ""},
                "active": self._active_version(template_id),
                "customized": True,
                "orphan": True,
                "no_longer_shipped": True,
                "versions": self.versions(template_id),
            }

        active = self._active_version(template_id)
        active_body = self._body_of(template_id, active)
        return {
            "id": template_id,
            "label": entry.label,
            "kind": entry.kind,
            "description": entry.description,
            "variables": list(entry.variables),
            "builtin": {
                "version": BUILTIN_VERSION,
                "body": entry.body,
                "sha": sha16(entry.body),
            },
            "active": {
                "version": active,
                "body": active_body,
                "sha": sha16(active_body),
            },
            "customized": active > BUILTIN_VERSION,
            "versions": self.versions(template_id),
        }

    def versions(self, template_id: str) -> list[dict[str, Any]]:
        """Every version, newest first, with the immutable shipped one last.

        Version 0 is synthesised rather than stored: the shipped constant is the
        only true copy of it, and a database that could edit it would defeat the
        point of it being the reset target.
        """
        entry = builtin_catalogue().get(template_id)
        out: list[dict[str, Any]] = []
        try:
            out = list(self.store.list_versions(template_id))
        except Exception as exc:  # noqa: BLE001
            log.warning("could not list prompt versions for %s: %s", template_id, exc)
        if entry is not None:
            out.append(
                {
                    "version": BUILTIN_VERSION,
                    "sha": sha16(entry.body),
                    "change_note": "Built-in default (shipped)",
                    "author": "",
                    "created_at": 0.0,
                    "builtin": True,
                }
            )
        out.sort(key=lambda v: v.get("version") or 0, reverse=True)
        return out

    def version_body(self, template_id: str, version: int) -> str | None:
        """The body of one version (0 = the shipped constant); None when unknown."""
        if int(version) == BUILTIN_VERSION:
            entry = builtin_catalogue().get(template_id)
            return entry.body if entry else None
        row = None
        try:
            row = self.store.get_version(template_id, int(version))
        except Exception as exc:  # noqa: BLE001
            log.warning("could not read prompt %s v%s: %s", template_id, version, exc)
        return row["body"] if row else None

    def body(self, template_id: str, version: int | None = None) -> str:
        """The body in force (or a specific version). Never raises.

        A template nobody has edited and no built-in exists for returns "", which
        is why every call site uses :meth:`render` and not this directly.
        """
        if version is not None:
            return self.version_body(template_id, version) or ""
        return self._body_of(template_id, self._active_version(template_id))

    def _active_version(self, template_id: str) -> int:
        try:
            row = self.store.get_template(template_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not read active prompt version for %s: %s", template_id, exc)
            return BUILTIN_VERSION
        if not row:
            return BUILTIN_VERSION
        try:
            version = int(row.get("active_version") or BUILTIN_VERSION)
        except (TypeError, ValueError):
            return BUILTIN_VERSION
        # An active_version pointing at a deleted row would otherwise silently
        # empty the prompt; fall back to the shipped body instead.
        if version > BUILTIN_VERSION and self.version_body(template_id, version) is None:
            log.warning(
                "prompt %s claims active v%s but that version is gone; using the built-in",
                template_id, version,
            )
            return BUILTIN_VERSION
        return version

    def _body_of(self, template_id: str, version: int) -> str:
        if version == BUILTIN_VERSION:
            entry = builtin_catalogue().get(template_id)
            return entry.body if entry else ""
        return self.version_body(template_id, version) or ""

    # ------------------------------------------------------------- rendering --

    def render(self, template_id: str, **variables: Any) -> RenderedPrompt:
        """Render a template, reporting any placeholder the caller did not supply.

        Never raises: an unknown template, a corrupt row or a malformed format
        string all degrade to the best available text, because these run inside a
        research loop where an exception would abort the brief.
        """
        entry = builtin_catalogue().get(template_id)
        version = self._active_version(template_id)
        body = self._body_of(template_id, version)
        if not body and entry is not None:
            # Defensive: a row that exists but is empty should not blank the prompt.
            body, version = entry.body, BUILTIN_VERSION
        if not body:
            log.warning("prompt %r resolved to an empty body", template_id)
            return RenderedPrompt(text="", prompt_id=template_id, version=version, sha=sha16(""))

        # The mode travels with the *shipped* template. An edited body inherits it,
        # because the surrounding JSON examples are still there to be preserved.
        mode = entry.format_mode if entry is not None else "format"

        if mode == "replace":
            text = body
            for key in (entry.variables if entry is not None else tuple(variables)):
                token = "{" + key + "}"
                if token in text:
                    text = text.replace(token, str(variables.get(key, "")))
            return RenderedPrompt(text=text, prompt_id=template_id, version=version, sha=sha16(text))

        mapping = _MissingRecorder(variables)
        text = body
        if variables:
            try:
                text = body.format_map(mapping)
            except (KeyError, IndexError, ValueError, AttributeError) as exc:
                # A malformed template (stray brace, positional field) falls back to
                # the *raw* body rather than failing: a research run is worth more
                # than a tidy prompt.
                log.warning(
                    "prompt %s v%s could not be formatted (%s); sending the raw body",
                    template_id, version, exc,
                )
                text = body
        return RenderedPrompt(
            text=text,
            prompt_id=template_id,
            version=version,
            sha=sha16(text),
            missing=tuple(mapping.missing),
        )

    # ------------------------------------------------------------- authoring --

    def publish(
        self,
        template_id: str,
        body: str,
        *,
        change_note: str = "",
        author: str = "",
        activate: bool = True,
    ) -> dict[str, Any]:
        """Append a new immutable version and (optionally) make it active.

        The body is stored **verbatim** — it is the artifact being published, so
        normalising or trimming it would make the record a lie. Publishing the
        unchanged built-in is allowed and simply records the intent.
        """
        if not isinstance(body, str) or not body.strip():
            raise ValueError("a prompt version needs a non-empty body")
        entry = builtin_catalogue().get(template_id)
        # Ensure the template row exists so `active_version` has somewhere to live.
        self.store.upsert_template(
            id=template_id,
            kind=(entry.kind if entry else "other"),
            label=(entry.label if entry else template_id),
            description=(entry.description if entry else "(no longer shipped)"),
            variables=list(entry.variables) if entry else [],
            source="user",
            updated_at=__import__("time").time(),
        )
        row = self.store.add_version(
            template_id=template_id,
            body=body,
            change_note=change_note,
            author=author,
        )
        version = int(row.get("version") or 0)
        if activate:
            self.store.set_active_version(template_id, version)
        return {
            "template_id": template_id,
            "version": version,
            "sha": row.get("sha") or sha16(body),
            "change_note": change_note,
            "author": author,
            "active": bool(activate),
        }

    def activate(self, template_id: str, version: int) -> dict[str, Any]:
        """Switch the active version (0 = the shipped built-in)."""
        version = int(version)
        if version > BUILTIN_VERSION and self.version_body(template_id, version) is None:
            raise ValueError(f"prompt {template_id} has no version {version}")
        self.store.set_active_version(template_id, version)
        return {"template_id": template_id, "active_version": version}

    def reset(self, template_id: str) -> dict[str, Any]:
        """Point the template back at the shipped built-in, keeping its history.

        The published versions stay in the table on purpose: an audit trail that
        loses the version it superseded is not an audit trail.
        """
        self.store.set_active_version(template_id, BUILTIN_VERSION)
        return {"template_id": template_id, "active_version": BUILTIN_VERSION}

    def delete_versions(self, template_id: str) -> int:
        """Drop every published version of a template (the reset-to-builtin hammer)."""
        return self.store.delete_versions(template_id)

    # ----------------------------------------------------------------- diff --

    def diff(self, template_id: str, a: int, b: int) -> dict[str, Any]:
        """A line-level unified diff between two versions of one prompt."""
        left = self.version_body(template_id, int(a))
        right = self.version_body(template_id, int(b))
        if left is None:
            raise ValueError(f"prompt {template_id} has no version {a}")
        if right is None:
            raise ValueError(f"prompt {template_id} has no version {b}")
        left_lines = left.splitlines()
        right_lines = right.splitlines()
        unified = list(
            difflib.unified_diff(
                left_lines,
                right_lines,
                fromfile=f"{template_id}@v{a}",
                tofile=f"{template_id}@v{b}",
                lineterm="",
                n=3,
            )
        )
        added = sum(1 for line in unified if line.startswith("+") and not line.startswith("+++"))
        removed = sum(1 for line in unified if line.startswith("-") and not line.startswith("---"))
        return {
            "template_id": template_id,
            "a": int(a),
            "b": int(b),
            "unified": unified,
            "added": added,
            "removed": removed,
            "identical": left == right,
        }

    # --------------------------------------------------------------- bundle --

    def resolve_bundle(self) -> dict[str, Any]:
        """``{tid: {version, sha}}`` for the whole active set, plus a combined hash.

        Stamped on every session and plan so a published report can state exactly
        which prompt set produced it — and so two runs can be compared even after
        someone edits a prompt in between.
        """
        entries: dict[str, dict[str, Any]] = {}
        for tid, entry in builtin_catalogue().items():
            version = self._active_version(tid)
            body = self._body_of(tid, version)
            entries[tid] = {"version": version, "sha": sha16(body)}
        combined = sha16("|".join(f"{tid}:{v['version']}:{v['sha']}" for tid, v in sorted(entries.items())))
        return {"bundle_hash": combined, "entries": entries}

    def bundle_hash(self) -> str:
        """Just the combined hash (cheap enough to stamp on every session)."""
        return self.resolve_bundle()["bundle_hash"]


_registry: PromptRegistry | None = None
_registry_lock = threading.Lock()


def prompt_registry() -> PromptRegistry:
    """Process-wide registry (pass an explicit ``AuditStore`` in tests)."""
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = PromptRegistry()
    return _registry


def reset_registry() -> None:
    """Drop the singleton so the next call re-reads the store (tests, env)."""
    global _registry
    with _registry_lock:
        _registry = None


def active_version(template_id: str) -> int:
    """The active version number for a template, or 0 (the shipped body) on any failure.

    The audit ledger records this beside `prompt_id`; hardcoding 0 made every chat row claim
    the builtin even after the operator had published and activated a version.
    """
    try:
        entry = prompt_registry().get(template_id) or {}
        return int(entry.get("active") or 0)
    except Exception:  # noqa: BLE001 — attribution must never break a call
        return 0


def builtin_body(template_id: str, fallback: str = "") -> str:
    """The shipped body for ``template_id`` without touching the database.

    Used by the module-level accessors below as the last-resort fallback, so a
    prompt lookup can never fail even before the registry is importable.
    """
    entry = builtin_catalogue().get(template_id)
    return entry.body if entry is not None else fallback


def active_body(template_id: str, *, fallback: str = "", **variables: Any) -> str:
    """The body currently in force for ``template_id``, rendered.

    **This is the accessor every call site uses**, and it is deliberately the
    simplest possible contract: return a string, never raise. It collapses three
    failure paths into the shipped constant — an unknown template, an unreadable
    registry, and a malformed edited body — because every one of these prompts sits
    inside a research loop where an exception would abort a brief.

    Returns ``fallback`` (typically the module's own constant) only when the
    registry cannot produce anything at all.
    """
    try:
        rendered = prompt_registry().render(template_id, **variables)
        if rendered.text.strip():
            return rendered.text
    except Exception as exc:  # noqa: BLE001 — a prompt must never break a run
        log.warning("prompt %s could not be resolved from the registry: %s", template_id, exc)
    if variables:
        try:
            return fallback.format_map(_MissingRecorder(variables))
        except Exception:  # noqa: BLE001
            pass
    return fallback
