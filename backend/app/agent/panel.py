"""Multi-model consensus & bull/bear debate (FEATURE_IDEAS #4).

Runs the SAME research brief across 2+ models in parallel -- any mix of local
(LM Studio / Ollama / llama.cpp) and cloud (Gemini / OpenAI / Anthropic) --
then reconciles their independent findings:

  Phase A -- Parallel research: each panelist gets its own agent loop (tools),
      but identical tool experiments are computed ONCE per panel and shared
      (``shared_cache`` in runner.py), so N models doing research at the same
      time don't pay N x the compute on identical backtests.
  Phase B -- Verdicts: each report's ``## VERDICT`` (bias + conviction) is
      parsed, with a deterministic fallback from its trade plan.
  Phase C -- Debate (optional): members may be cast as ``bull`` / ``bear`` /
      ``researcher`` so the panel is explicitly adversarial.
  Phase D -- Synthesis: a moderator model (or a deterministic aggregator when
      no real model is configured) produces CONSENSUS, DISAGREEMENTS,
      SYNTHESIS and an aggregated TRADE PLAN where every idea carries a
      ``consensus`` count (how many panelists support it).

The parent panel session stores the moderator's report; each member run lives
in its own child session (``kind="panel_member"``) so every tool step is
replayable from the Research page.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..core import db
from .config import LOCAL_OPENAI_PROVIDERS, PROVIDERS, MemberConfig
from .store import SessionStore

log = logging.getLogger("axiom.agent")

DEFAULT_PANELS_FILE = Path(__file__).resolve().parent.parent.parent / "data_cache" / "agent" / "panels.json"

# Frozen at import. A test may monkeypatch ``DEFAULT_PANELS_FILE`` and then pass
# that same path explicitly; comparing an explicit argument against the *live*
# global would make such a store believe it is the default one and write the
# user's real database.
_LEGACY_FILE = DEFAULT_PANELS_FILE


def _panel_columns(panel: Any, *, seq: int, updated_at: float) -> dict[str, Any]:
    """Split a preset into its ``name``/``seq``/``updated_at`` columns plus ``doc``."""
    record = panel if isinstance(panel, dict) else {}
    body = {k: v for k, v in record.items() if k != "name"}
    return {
        "name": str(record.get("name") or ""),
        "seq": int(seq),
        "updated_at": float(updated_at),
        "doc": json.dumps(body, default=str),
    }


def _panel_public(row: Any) -> dict[str, Any]:
    """Rebuild a preset (``name`` first, then the stored body)."""
    try:
        body = json.loads(row["doc"]) if row["doc"] else {}
    except Exception:  # noqa: BLE001 - a corrupt blob must not break the list
        body = {}
    if not isinstance(body, dict):
        body = {}
    return {"name": row["name"], **body}


# Guards the one-time schema + legacy import. It is deliberately separate from
# each store's own ``_lock``: save()/delete() hold that lock while they call
# _open(), so reusing it here would deadlock (threading.Lock is not reentrant).
_INIT_LOCK = threading.Lock()

ROLES = ("researcher", "bull", "bear", "neutral")
MODES = ("consensus", "debate", "auto")

# Distinct research angles assigned to same-model copies so N parallel sessions
# of the SAME model each come to their own conclusion (feature #4).
PERSPECTIVES = [
    "Trend & momentum angle: lead with trend-following/momentum signals and the trend regime.",
    "Mean-reversion angle: lead with overbought/oversold and reversion-to-mean signals.",
    "Risk-first angle: lead with risk — drawdowns, volatility, tail scenarios and position sizing.",
    "Catalyst & news angle: lead with the qualitative layer — news, macro and earnings catalysts.",
    "Value & fundamentals angle: lead with valuation and fundamental screens.",
    "Breadth & correlation angle: lead with cross-asset correlation, breadth and diversification.",
]
# Temperature offsets per member index so same-model copies sample differently.
_TEMP_OFFSETS = [0.0, 0.2, -0.1, 0.3, -0.2, 0.4, -0.3, 0.1, 0.5, -0.4]


def _assign_diversity(members: list[dict], temperature_base: float = 0.4) -> list[dict]:
    """Give each member without an explicit angle a distinct perspective and a
    temperature offset, so identical models (e.g. 4x Qwen) genuinely diverge
    instead of reproducing the same output."""
    for i, m in enumerate(members):
        if m.get("role") in ("bull", "bear"):
            continue  # the role already provides the angle
        if not m.get("perspective"):
            m["perspective"] = PERSPECTIVES[i % len(PERSPECTIVES)]
        if m.get("temperature") in (None, ""):
            m["temperature"] = round(temperature_base + _TEMP_OFFSETS[i % len(_TEMP_OFFSETS)], 2)
    return members

_VERDICT_RE = re.compile(r"bias\s*[:=]\s*(bull|bear|neutral)", re.IGNORECASE)
_CONVICTION_RE = re.compile(r"conviction\s*[:=]\s*(0?\.\d+|\d\.?\d*)", re.IGNORECASE)
_RATING_RE = re.compile(r"rating\s*[:=]\s*(Buy|Overweight|Hold|Underweight|Sell)", re.IGNORECASE)
_RATING_CANON = {
    "buy": "Buy",
    "overweight": "Overweight",
    "hold": "Hold",
    "underweight": "Underweight",
    "sell": "Sell",
}


class _VerdictDict(dict):
    """Dict subclass whose equality ignores a None rating vs missing key.

    Keeps existing ``assert extract_verdict(...) == {\"bias\": ..., \"conviction\": ...}``
    tests green after we add the optional ``rating`` key.
    """

    def __eq__(self, other):  # type: ignore[override]
        if isinstance(other, dict):
            a = dict(self)
            b = dict(other)
            # treat missing rating and rating=None as equivalent
            if "rating" not in b and a.get("rating") is None:
                a = {k: v for k, v in a.items() if k != "rating"}
            if "rating" not in a and b.get("rating") is None:
                b = {k: v for k, v in b.items() if k != "rating"}
            return a == b
        return NotImplemented

    def __ne__(self, other):  # type: ignore[override]
        eq = self.__eq__(other)
        if eq is NotImplemented:
            return NotImplemented
        return not eq


# ---------------------------------------------------------------------------
# Panel presets
# ---------------------------------------------------------------------------


class PanelStore:
    """Saved multi-model panel presets (data_cache/agent/panels.json)."""

    def __init__(self, path: Path | None = None, *, db_path: str | Path | None = None) -> None:
        if db_path is not None:
            self.db_path: Path | None = Path(db_path)
        elif path is not None and Path(path) != _LEGACY_FILE:
            # An explicit path isolates the store: the database sits beside it.
            self.db_path = Path(path).parent / "axiom.db"
        else:
            self.db_path = None  # the application database
        is_default = path is None or Path(path) == _LEGACY_FILE
        self.legacy_path: Path | None = _LEGACY_FILE if is_default else None
        self.path = Path(path) if path is not None else _LEGACY_FILE
        self._lock = threading.Lock()
        self._ready = False

    @contextmanager
    def _open(self):
        """Yield a connection, running one-time schema + legacy setup first."""
        if not self._ready:
            with _INIT_LOCK:
                if not self._ready:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                        self._import_legacy(conn)
                    self._ready = True
        with db.connect(self.db_path) as conn:
            yield conn

    def _import_legacy(self, conn: Any) -> int:
        """Import the legacy ``{"panels": [...]}`` file once (ledger-keyed).

        The stored array is most-recently-saved first, so the earliest index gets
        the highest ``seq``; ordering falls back to ``seq DESC`` for these rows
        because they all carry ``updated_at = 0``.
        """
        path = self.legacy_path
        if path is None or not path.exists():
            return 0
        key = f"panels:{path}"
        if db.legacy_import_done(conn, key):
            return 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - a corrupt legacy file must not break boot
            log.warning("legacy panel file %s is unreadable; skipping import", path)
            return 0
        panels = data.get("panels") if isinstance(data, dict) else None
        records = [p for p in panels if isinstance(p, dict)] if isinstance(panels, list) else []
        total = len(records)
        rows = [
            _panel_columns(panel, seq=total - index, updated_at=0.0)
            for index, panel in enumerate(records)
        ]
        written = db.insert_many(conn, "panels", rows)
        db.record_legacy_import(conn, key, written)
        if written:
            log.info("imported %d panel preset(s) from %s into SQLite", written, path)
        return written

    def list(self) -> list[dict]:
        """Presets, most recently saved first (the old array's order)."""
        with self._open() as conn:
            rows = conn.execute(
                "SELECT * FROM panels ORDER BY updated_at DESC, seq DESC"
            ).fetchall()
        return [_redact(_panel_public(row)) for row in rows]

    def get(self, name: str) -> dict | None:
        with self._open() as conn:
            row = conn.execute(
                "SELECT * FROM panels WHERE name = :name", {"name": name}
            ).fetchone()
        return _redact(_panel_public(row)) if row is not None else None

    def save(self, panel: dict) -> dict:
        name = str(panel.get("name") or "").strip()
        if not name:
            raise ValueError("A panel preset needs a name.")
        members = panel.get("members") or []
        if not members:
            raise ValueError("A panel preset needs at least one member.")
        for m in members:
            if not m.get("provider"):
                raise ValueError("Every member needs a provider.")
            if m.get("role") not in ROLES:
                m["role"] = "researcher"
        entry = {
            "name": name,
            "mode": panel.get("mode", "consensus") if panel.get("mode", "consensus") in MODES else "consensus",
            "max_rounds": int(panel.get("max_rounds", 10)),
            "members": members,
            "moderator": panel.get("moderator") or {},
        }
        with self._lock, self._open() as conn:
            columns = _panel_columns(entry, seq=0, updated_at=time.time())
            columns.pop("seq")  # assigned inside the INSERT, never by a prior SELECT
            # `updated_at` is refreshed on EVERY save, including an update of an
            # existing preset: the old store re-inserted the entry at the head, so
            # re-saving moved it to the front of list().
            conn.execute(
                "INSERT INTO panels (name, seq, updated_at, doc) VALUES "
                "(:name, (SELECT COALESCE(MAX(seq), 0) FROM panels) + 1, :updated_at, :doc) "
                "ON CONFLICT(name) DO UPDATE SET doc = excluded.doc, "
                "updated_at = excluded.updated_at",
                columns,
            )
        return _redact(entry)

    def delete(self, name: str) -> bool:
        with self._lock, self._open() as conn:
            cur = conn.execute("DELETE FROM panels WHERE name = :name", {"name": name})
        return cur.rowcount > 0


def _redact(obj: Any) -> Any:
    """Deep-copy with any api_key field blanked (never echoed to the UI)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("api_key", "key") and isinstance(v, str):
                out[k] = ""
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


_panels: PanelStore | None = None


def panel_store() -> PanelStore:
    global _panels
    if _panels is None:
        _panels = PanelStore()
    return _panels


# ---------------------------------------------------------------------------
# Local model detection + panelist validation
# ---------------------------------------------------------------------------


def fetch_local_models(base_url: str, timeout: float = 4.0) -> list[str]:
    """List the models actually available on a local OpenAI-compatible server
    (LM Studio / Ollama / llama.cpp). Tries /api/v0/models (LM Studio) then
    /v1/models (OpenAI-compatible). Returns [] when unreachable."""
    try:
        from ..data import http_client
    except Exception:  # noqa: BLE001
        return []
    raw_base = (base_url or "").strip()
    if "," in raw_base:
        raw_base = raw_base.split(",", 1)[0].strip()
    base = raw_base.rstrip("/")
    if not base:
        return []
    candidates = [f"{base}/v1/models"]
    if base.endswith("/v1"):
        candidates.insert(0, f"{base[:-3]}/api/v0/models")
    for url in candidates:
        try:
            r = http_client.get(url, timeout=timeout, headers={"User-Agent": "AxiomTrading/1.0"})
            if r.status_code != 200:
                continue
            data = r.json().get("data", [])
            ids = [str(m.get("id")) for m in data if m.get("id")]
            if ids:
                return ids
        except Exception:  # noqa: BLE001
            continue
    return []


# Providers whose model catalog can be listed over HTTP (OpenAI-style
# GET {base}/models). Local servers need no key; cloud providers
# (OpenRouter, OpenCode Zen) accept an optional Bearer key, which also
# unlocks key-gated models.
CATALOG_PROVIDERS = ("lmstudio", "ollama", "llamacpp", "unsloth", "custom",
                     "openrouter", "opencode")


def fetch_provider_models(provider: str, base_url: str = "",
                          api_key: str = "", timeout: float = 8.0) -> list[str]:
    """List model ids available for a provider (for the Settings page's
    model picker). Local servers are probed keyless; cloud providers send
    the given API key as a Bearer token when one is supplied. Unknown
    providers and unreachable servers yield []."""
    try:
        from ..data import http_client
    except Exception:  # noqa: BLE001
        return []
    name = (provider or "").strip()
    if name not in CATALOG_PROVIDERS:
        return []
    raw_base = (base_url or "").strip()
    if "," in raw_base:
        raw_base = raw_base.split(",", 1)[0].strip()
    base = raw_base.rstrip("/")
    if not base:
        base = (PROVIDERS.get(name, {}).get("base_url", "") or "").strip().rstrip("/")
    if not base:
        return []
    if name in ("lmstudio", "ollama", "llamacpp"):
        return fetch_local_models(base, timeout=min(timeout, 4.0))
    candidates = [f"{base}/models"] if base.endswith("/v1") else [
        f"{base}/v1/models", f"{base}/models"]
    headers = {"User-Agent": "AxiomTrading/1.0"}
    if (api_key or "").strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    for url in candidates:
        try:
            r = http_client.get(url, timeout=timeout, headers=headers)
            if r.status_code != 200:
                continue
            try:
                data = r.json().get("data", [])
            except Exception:  # noqa: BLE001
                continue
            ids = [str(m.get("id")) for m in data if m.get("id")]
            if ids:
                return ids
        except Exception:  # noqa: BLE001
            continue
    return []


def _model_matches(available: list[str], wanted: str) -> bool:
    """Lenient match: LM Studio accepts short ids (e.g. `qwen3.6-27b`) even
    when the /v1/models id is fully qualified (`qwen/qwen3.6-27b@q4_k_m`)."""
    if not wanted:
        return False
    for a in available:
        if a == wanted or a.endswith(wanted) or wanted in a:
            return True
    return False


def validate_panel_members(members: list[dict]) -> list[dict]:
    """Normalize + validate each panelist before a run.

    For local providers the model name is REQUIRED to be a real downloaded
    model. The placeholder default "local-model" (from the PROVIDERS presets)
    is replaced with the first model found on the server; a set-but-unknown
    model raises a clear ValueError with the available list instead of a
    cryptic 400 mid-run.
    """
    out = []
    for i, m in enumerate(members or []):
        m = dict(m)
        provider = str(m.get("provider") or "mock")
        if provider in LOCAL_OPENAI_PROVIDERS:
            base = (str(m.get("base_url") or "").strip()
                    or PROVIDERS.get(provider, {}).get("base_url", ""))
            available = fetch_local_models(base)
            model = (str(m.get("model") or "").strip() or "").split("@")[0]
            if model in ("", "local-model"):
                if available:
                    m["model"] = available[0]
                else:
                    raise ValueError(
                        "Panelist {} ({}): no model set and the local server at "
                        "'{}' is unreachable or reports no models. Start the "
                        "server (LM Studio/Ollama) or type the model name.".format(i + 1, provider, base)
                    )
            elif available and not _model_matches(available, model):
                raise ValueError(
                    "Panelist {}: model '{}' is not loaded on {} ({}). "
                    "Available: {}".format(
                        i + 1, model, provider, base, ", ".join(available[:12])
                    )
                )
        out.append(m)
    return out


# ---------------------------------------------------------------------------
# Verdict parsing + deterministic synthesis
# ---------------------------------------------------------------------------


def extract_verdict(report: str) -> dict[str, Any]:
    """Pull ``## VERDICT  bias: bull  conviction: 0.7`` out of a report.

    Also parses an optional ``rating: <Buy|Overweight|Hold|Underweight|Sell>``
    (case-insensitive). Returns {"bias", "conviction", "rating"} where rating
    is None when absent or not one of the 5 tiers. Backward compatible: equality
    with old 2-key dicts still holds when rating is None (via _VerdictDict).
    """
    if not report:
        return _VerdictDict({"bias": None, "conviction": None, "rating": None})  # type: ignore[return-value]
    b = _VERDICT_RE.search(report)
    c = _CONVICTION_RE.search(report)
    bias = b.group(1).lower() if b else None
    conviction = None
    if c:
        try:
            conviction = max(0.0, min(float(c.group(1)), 1.0))
        except (TypeError, ValueError):  # noqa: BLE001
            conviction = None
    rating = None
    m = _RATING_RE.search(report)
    if m:
        raw = m.group(1).strip().lower()
        rating = _RATING_CANON.get(raw)
    return _VerdictDict({"bias": bias, "conviction": conviction, "rating": rating})  # type: ignore[return-value]


def _num(v) -> float | None:
    try:
        if v is None or v == "" or v == "None":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _median(vals: list) -> float | None:
    clean = [v for v in vals if v is not None]
    if not clean:
        return None
    clean.sort()
    n = len(clean)
    return clean[n // 2] if n % 2 else (clean[n // 2 - 1] + clean[n // 2]) / 2.0


def synthesize(members: list[dict]) -> dict[str, Any]:
    """Deterministic consensus aggregation from member reports (no LLM).

    Groups trade ideas by (symbol, instrument), tallies side support, derives
    a consensus trade plan (supported by >= ceil(n/2) panelists) with a
    ``consensus`` count per idea, flags side-conflicts, and measures verdict
    agreement.
    """
    valid = [m for m in members if m.get("report")]
    n = len(valid) or 1
    quorum = max(1, math.ceil(n / 2))

    buckets: dict[str, dict] = {}
    for m in valid:
        label = m.get("label", "?")
        for idea in (m.get("trade_plan") or []):
            sym = str(idea.get("symbol") or "").upper()
            instr = str(idea.get("instrument") or "")
            key = f"{sym}|{instr}" if sym else f"?|{instr}"
            b = buckets.setdefault(
                key,
                {"symbol": sym, "instrument": instr, "sides": [], "supporters": [],
                 "entries": [], "stops": [], "targets": [], "confidences": []},
            )
            side = str(idea.get("side") or "").upper()
            b["sides"].append(side)
            b["supporters"].append(label)
            b["entries"].append(_num(idea.get("entry")))
            b["stops"].append(_num(idea.get("stop")))
            b["targets"].append(_num(idea.get("target")))
            b["confidences"].append(_num(idea.get("confidence")))

    consensus_trade_plan: list[dict] = []
    conflicts: list[dict] = []
    other_ideas: list[dict] = []
    for b in buckets.values():
        sides = sorted({s for s in b["sides"] if s})
        support = len(b["supporters"])
        if len(sides) > 1:
            conflicts.append(
                {"symbol": b["symbol"], "instrument": b["instrument"],
                 "sides": sides, "supporters": b["supporters"]}
            )
            continue
        side = sides[0] if sides else ""
        conf_vals = [c for c in b["confidences"] if c is not None]
        idea = {
            "symbol": b["symbol"],
            "instrument": b["instrument"],
            "side": side,
            "entry": _median(b["entries"]),
            "stop": _median(b["stops"]),
            "target": _median(b["targets"]),
            "confidence": round(float(sum(conf_vals) / (len(conf_vals) or 1)), 3),
            "consensus": support,
            "consensus_n": n,
        }
        if support >= quorum:
            consensus_trade_plan.append(idea)
        else:
            other_ideas.append(idea)
    consensus_trade_plan.sort(key=lambda i: i["consensus"], reverse=True)

    counts = {"bull": 0, "bear": 0, "neutral": 0}
    verdicts = []
    for m in valid:
        b = (m.get("verdict") or {}).get("bias") or "neutral"
        b = b if b in counts else "neutral"
        counts[b] += 1
        verdicts.append(b)
    agreement = max(counts.values()) / n if n else 0.0

    out: dict[str, Any] = {
        "n_members": n,
        "quorum": quorum,
        "verdict_counts": counts,
        "verdicts": verdicts,
        "agreement_score": round(agreement, 3),
        "conflicts": conflicts,
        "other_ideas": other_ideas,
        "consensus_trade_plan": consensus_trade_plan,
        "disagreement": bool(len(conflicts) > 0 or max(counts.values()) < n),
    }
    # 5-tier rating consensus: when >= half carry a rating, add mode
    try:
        from collections import Counter

        ratings: list[str] = []
        for m in valid:
            r = (m.get("verdict") or {}).get("rating")
            if isinstance(r, str) and r.strip():
                # normalize to canonical if possible
                canon = _RATING_CANON.get(r.strip().lower())
                if canon:
                    ratings.append(canon)
                elif r.strip() in _RATING_CANON.values():
                    ratings.append(r.strip())
                else:
                    # unknown rating (garbage) treated as absent
                    continue
        if len(ratings) * 2 >= n and ratings:
            cnt = Counter(ratings)
            mode = cnt.most_common(1)[0][0]
            out["consensus_rating"] = mode
    except Exception:
        pass
    return out


def _default_moderator(members: list[dict]) -> dict[str, Any]:
    """Pick the first REAL provider as the moderator (mock when all mock)."""
    for m in members:
        if m.get("provider") not in (None, "", "mock"):
            return {"provider": m.get("provider"), "model": m.get("model", ""),
                    "base_url": m.get("base_url", ""), "api_key": m.get("api_key", "")}
    return {"provider": "mock", "model": ""}


# ---------------------------------------------------------------------------
# Role framing + moderator prompt
# ---------------------------------------------------------------------------

#: The moderator's system prompt, hoisted to a module constant so the prompt
#: registry can address it by name (feature #93) like every other prompt. It used
#: to be an inline literal inside :func:`run_moderator`, which made the one prompt
#: that synthesizes an entire panel the one prompt nobody could edit.
MODERATOR_SYSTEM = (
    "You are the moderator of a multi-model quantitative research panel. "
    "Synthesize the panelists' independent reports into a balanced "
    "consensus, flag disagreements, and produce a final trade plan with "
    "a `consensus` count per idea. Use ONLY numbers that appear in the "
    "reports or the panel statistics. Do not invent metrics."
)

#: Panel persona framings, keyed by role (feature #93). The `_role_instruction`
#: accessor keeps its signature; these are the editable bodies behind it.
PANEL_ROLE_SYSTEM: dict[str, str] = {
    "bull": (
        "You are the BULL on this multi-model research panel. Make the strongest "
        "evidence-based case FOR the long side / upside using the tools. Argue your "
        "best thesis, but never invent numbers -- only observed tool results. "
    ),
    "bear": (
        "You are the BEAR on this multi-model research panel. Make the strongest "
        "evidence-based case AGAINST the long side / FOR downside using the tools. "
        "Stress risks, drawdowns and fragility, but never invent numbers -- only "
        "observed tool results. "
    ),
    "neutral": (
        "You are the NEUTRAL arbiter on this multi-model research panel. Weigh both "
        "sides and report the balanced view using the tools. Never invent numbers. "
    ),
    "researcher": (
        "You are an independent RESEARCHER on a multi-model research panel studying the "
        "same brief as the other panelists. Work as you normally would -- the panel will "
        "compare your independent findings. "
    ),
}


def _role_instruction(role: str, mode: str = "consensus") -> str:
    """The persona framing for one panel role (defaults to the researcher).

    Resolved through the prompt registry (feature #93) so a persona can be tuned
    from the UI, falling back to the shipped constant.
    """
    key = str(role or "").lower()
    tid = "panel.role." + (key if key in PANEL_ROLE_SYSTEM else "researcher")
    from .prompts import active_body

    return active_body(tid, fallback=PANEL_ROLE_SYSTEM.get(key, PANEL_ROLE_SYSTEM["researcher"]))


def _moderator_system() -> str:
    """The moderator system prompt, from the registry when one has been published.

    Falls back to the module constant so a registry problem (or auditing switched
    off with no registry rows) can never leave the moderator without a prompt.
    """
    from .prompts import active_body

    return active_body("panel.moderator", fallback=MODERATOR_SYSTEM)


def _verdict_instruction() -> str:
    return (
        "END your report with a final verdict block, exactly:\n"
        "## VERDICT\n"
        "bias: bull|bear|neutral\n"
        "conviction: <number 0 to 1>\n"
        "rating: <Buy|Overweight|Hold|Underweight|Sell> (optional)\n"
        "You MAY end with `## VERDICT bias: <bull|bear|neutral> conviction: <0-1> rating: <Buy|Overweight|Hold|Underweight|Sell>` (rating optional).\n"
    )


def _build_moderator_prompt(members: list[dict], brief: dict, stats: dict) -> str:
    parts = [
        "Below are {} independent analyst reports for ONE research brief. "
        "Synthesize them.".format(len(members)),
        "",
        "## Brief",
        brief.get("objective", "") or "(no objective)",
        "Symbols: " + ", ".join(brief.get("symbols") or []) or "--",
        "Strategies: " + ", ".join(brief.get("strategies") or []) or "--",
        "",
        "## Deterministic panel statistics (computed, trust these)",
        json.dumps(
            {
                "verdict_counts": stats.get("verdict_counts"),
                "agreement_score": stats.get("agreement_score"),
                "conflicts": stats.get("conflicts"),
                "consensus_ideas": [
                    {k: v for k, v in i.items() if k != "consensus_n"}
                    for i in stats.get("consensus_trade_plan", [])
                ],
            },
            default=str,
        ),
        "",
        "## Individual reports",
    ]
    for i, m in enumerate(members, 1):
        verdict = m.get("verdict") or {}
        parts.append(
            "### {n}. {label} -- {provider}/{model} as {role} "
            "(bias {bias}, conviction {conv})\n{report}".format(
                n=i,
                label=m.get("label", "?"),
                provider=m.get("provider", "?"),
                model=m.get("model", "?"),
                role=m.get("role", "researcher"),
                bias=verdict.get("bias", "--"),
                conv=verdict.get("conviction", "--"),
                report=(m.get("report") or "(no report)")[:6000],
            )
        )
    parts.append(
        "\n## Your synthesis -- output ONLY:\n"
        "## CONSENSUS\n(what the panel agrees on, with evidence)\n"
        "## DISAGREEMENTS\n(where members differ and why)\n"
        "## SYNTHESIS\n(your final balanced view, referencing each model where relevant)\n"
        "## TRADE PLAN\n(a JSON array of ideas, each: "
        '{"symbol","instrument","side","entry","stop","target","confidence","rationale","consensus"} '
        "where `consensus` = number of panelists who support the idea)\n"
    )
    return "\n".join(parts)


def _template_report(members: list[dict], brief: dict, stats: dict) -> str:
    """Deterministic fallback consensus report when no real moderator is set."""
    counts = stats.get("verdict_counts", {})
    lines = [
        "# Panel consensus -- {}".format(brief.get("title", "Research brief")),
        "",
        "## CONSENSUS",
        "Panel: {} analyst(s) | Bull {} - Bear {} - Neutral {} | agreement {:.0%}".format(
            stats.get("n_members", 0), counts.get("bull", 0), counts.get("bear", 0),
            counts.get("neutral", 0), stats.get("agreement_score", 0),
        ),
    ]
    if stats.get("consensus_trade_plan"):
        lines.append("")
        lines.append("Supported by the majority of the panel:")
        for i in stats["consensus_trade_plan"]:
            lines.append(
                "- **{side} {symbol}** {instr} - consensus {consensus}/{consensus_n} - "
                "entry {entry} - stop {stop} - target {target} - confidence {confidence}".format(
                    side=(i.get("side") or "").upper(), symbol=i.get("symbol"),
                    instr="(" + i["instrument"] + ")" if i.get("instrument") else "",
                    entry=i.get("entry", "--"), stop=i.get("stop", "--"),
                    target=i.get("target", "--"), confidence=i.get("confidence", "--"),
                    consensus=i.get("consensus"), consensus_n=i.get("consensus_n"),
                )
            )
    else:
        lines.append("")
        lines.append("No single idea was supported by the quorum of the panel.")
    if stats.get("conflicts"):
        lines.append("")
        lines.append("## DISAGREEMENTS")
        for c in stats["conflicts"]:
            lines.append(
                "- **{symbol}**: members took opposing sides ({sides}) - {supporters}".format(
                    symbol=c.get("symbol"), sides="/".join(c.get("sides", [])),
                    supporters=", ".join(c.get("supporters", []))
                )
            )
    lines.append("")
    lines.append("## SYNTHESIS")
    lines.append(
        "The deterministic aggregator produced this report because no real "
        "moderator model was configured (all panelists were mock/dry-run). "
        "Point-wise verdicts: {}".format(stats.get("verdicts", []))
    )
    if stats.get("consensus_trade_plan"):
        lines.append("")
        lines.append("## TRADE PLAN")
        lines.append(json.dumps(stats["consensus_trade_plan"], default=str))
    return "\n".join(lines)


def run_moderator(moderator_cfg: MemberConfig, prompt: str) -> str | None:
    """One-shot moderator LLM call (no tools). Returns the report or None."""
    try:
        from .llm import make_client, call as llm_call

        client = make_client(moderator_cfg)
        msgs = [
            {"role": "system", "content": _moderator_system()},
            {"role": "user", "content": prompt},
        ]
        reply = llm_call(client, msgs, [], role="panel_moderator")
        report = (reply.get("report") or reply.get("content") or "").strip()
        return report or None
    except Exception as exc:  # noqa: BLE001
        log.warning("Moderator synthesis failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Panel orchestration
# ---------------------------------------------------------------------------


def run_panel(store: SessionStore, sid: str) -> dict[str, Any]:
    """Run the panel referenced by the parent session: members in parallel,
    then moderator synthesis. Returns the final panel summary."""
    from .runner import run_agent
    from .morning import extract_trade_plan

    session = store.get(sid)
    if session is None:
        return {"status": "error", "error": "session not found"}
    brief = session.get("brief", {})
    panel_cfg = session.get("panel", {})
    members = panel_cfg.get("members") or []
    mode = panel_cfg.get("mode", "consensus") if panel_cfg.get("mode", "consensus") in MODES else "consensus"
    max_rounds = int(panel_cfg.get("max_rounds", 10))

    if len(members) < 2:
        store.set_status(sid, "error")
        store.append_event(sid, "error", "A panel needs at least 2 members.")
        return {"status": "error", "error": "A panel needs at least 2 members."}

    if mode == "auto" and not any(m.get("role") in ("bull", "bear") for m in members):
        # Two members are exactly the bull/bear pair this mode exists for. The old
        # half-split made the second member "neutral" for len==2.
        roles = ["bull", "bear"] + ["neutral"] * max(0, len(members) - 2)
        for m, role in zip(members, roles, strict=False):
            m["role"] = role

    if panel_cfg.get("diversify", True):
        members = _assign_diversity(members, temperature_base=float(panel_cfg.get("temperature", 0.4)))

    max_concurrency = max(1, int(panel_cfg.get("max_concurrency", 4)))
    store.set_status(sid, "running", provider="panel")
    store.append_event(
        sid, "panel",
        "Panel started: {n} model(s) in parallel ({mode} mode, {c} concurrent), {r} tool rounds each.".format(
            n=len(members), mode=mode, c=max_concurrency, r=max_rounds
        ),
    )

    shared_cache: dict[str, str] = {}
    shared_producers: dict[str, str] = {}

    def _run_member(m: dict) -> dict[str, Any]:
        provider = str(m.get("provider") or "mock")
        model = str(m.get("model") or "")
        label = str(m.get("label") or (f"{provider}/{model}" if model else provider))
        role = str(m.get("role") or "researcher")
        if role not in ROLES:
            role = "researcher"
        member_cfg = MemberConfig(
            provider=provider,
            model=model,
            base_url=str(m.get("base_url") or ""),
            api_key=str(m.get("api_key") or ""),
            temperature=float(m.get("temperature") or panel_cfg.get("temperature", 0.4)),
            max_rounds=max_rounds,
        )
        child_brief = dict(brief)
        role_txt = _role_instruction(role, mode) + _verdict_instruction()
        if m.get("perspective") and role not in ("bull", "bear"):
            role_txt = "Research angle: " + m["perspective"] + "\n\n" + role_txt
        child_brief["context"] = (role_txt + "\n\n" + (brief.get("context") or "")).strip()
        child_brief["title"] = "{} - {} ({})".format(brief.get("title", "Panel"), label, role)
        child_brief["schedule"] = {"enabled": False}
        child_sid = store.create(child_brief, owner=session.get("owner_user") or None)
        store.update(
            child_sid, kind="panel_member", parent=sid, role=role, panel_label=label,
            provider=provider, model=model,
        )
        res = run_agent(
            member_cfg, store, child_sid,
            shared_cache=shared_cache, shared_label=label, shared_producers=shared_producers,
        )
        child = store.get(child_sid) or {}
        report = child.get("report") or ""
        trade_plan = child.get("trade_plan") or []
        if not trade_plan and report:
            try:
                trade_plan = extract_trade_plan(report) or []
            except Exception:  # noqa: BLE001
                trade_plan = []
        verdict = extract_verdict(report)
        if not verdict.get("bias") and trade_plan:
            net = sum(1 if str(i.get("side") or "").upper() == "LONG" else -1 for i in trade_plan if i.get("side"))
            verdict = {"bias": "bull" if net > 0 else ("bear" if net < 0 else "neutral"),
                       "conviction": None}
        return {
            "sid": child_sid,
            "label": label,
            "role": role,
            "perspective": m.get("perspective"),
            "provider": provider,
            "model": model,
            "temperature": m.get("temperature"),
            "status": res.get("status"),
            "error": res.get("error"),
            "report": report,
            "trade_plan": trade_plan,
            "verdict": verdict,
            "n_steps": len(child.get("steps") or []),
        }

    results: list[dict] = []
    member_errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, max_concurrency)) as ex:
        futures = [ex.submit(_run_member, m) for m in members]
        for fut in futures:
            try:
                results.append(fut.result())
            except Exception as exc:  # noqa: BLE001
                member_errors.append(str(exc))

    stats = synthesize(results)

    # Resolve the moderator (the synthesizer). The user may pick:
    #   auto      -> first real provider among the panelists (or mock)
    #   member    -> one of the research agents doubles as moderator (index)
    #   separate  -> a dedicated model (provider/model/base_url/api_key)
    #   none      -> deterministic aggregation only (no extra LLM call)
    moderator_def = panel_cfg.get("moderator") or {}
    mod_mode = moderator_def.get("mode", "auto") if isinstance(moderator_def, dict) else "auto"
    moderator_label = "auto"
    if mod_mode == "member":
        idx = int(moderator_def.get("member_index", 0) or 0)
        idx = max(0, min(idx, len(members) - 1))
        m = members[idx]
        moderator_cfg = MemberConfig(
            provider=str(m.get("provider") or "mock"),
            model=str(m.get("model") or ""),
            base_url=str(m.get("base_url") or ""),
            api_key=str(m.get("api_key") or ""),
            temperature=0.3,
            max_rounds=4,
        )
        moderator_label = str(m.get("label") or f"{m.get('provider')}/{m.get('model')}") + " (member " + str(idx + 1) + ")"
    elif mod_mode == "separate":
        moderator_cfg = MemberConfig(
            provider=str(moderator_def.get("provider") or "mock"),
            model=str(moderator_def.get("model") or ""),
            base_url=str(moderator_def.get("base_url") or ""),
            api_key=str(moderator_def.get("api_key") or ""),
            temperature=0.3,
            max_rounds=4,
        )
        moderator_label = f"{moderator_cfg.provider()}/{moderator_cfg.model()}"
    elif mod_mode == "none":
        moderator_cfg = MemberConfig(provider="mock", model="")
        moderator_label = "deterministic aggregation"
    else:  # auto
        mod_auto = moderator_def.get("provider") and moderator_def or _default_moderator(members)
        moderator_cfg = MemberConfig(
            provider=str(mod_auto.get("provider") or "mock"),
            model=str(mod_auto.get("model") or ""),
            base_url=str(mod_auto.get("base_url") or ""),
            api_key=str(mod_auto.get("api_key") or ""),
            temperature=0.3,
            max_rounds=4,
        )
        moderator_label = f"{moderator_cfg.provider()}/{moderator_cfg.model()}"
    if moderator_cfg.provider() == "mock":
        moderator_report = _template_report(results, brief, stats)
    else:
        moderator_report = run_moderator(
            moderator_cfg, _build_moderator_prompt(results, brief, stats)
        ) or _template_report(results, brief, stats)

    final_trade_plan = []
    try:
        final_trade_plan = extract_trade_plan(moderator_report) or stats["consensus_trade_plan"]
    except Exception:  # noqa: BLE001
        final_trade_plan = stats["consensus_trade_plan"]

    panel_summary = {
        "mode": mode,
        "max_rounds": max_rounds,
        # Keep the configuration the panel was STARTED with, not only the result:
        # overwriting it with the summary made the run impossible to reproduce.
        "config": panel_cfg,
        "moderator": {
            "provider": moderator_cfg.provider(),
            "model": moderator_cfg.model(),
            "source": mod_mode,
            "label": moderator_label,
        },
        "members": [
            {k: v for k, v in m.items() if k not in ("report", "trade_plan", "sid")}
            for m in results
        ],
        "consensus": stats,
        "member_errors": member_errors,
    }
    store.update(
        sid,
        panel=panel_summary,
        report=moderator_report,
        trade_plan=final_trade_plan,
        kind="panel",
    )
    # A panel's consensus plan is a deliverable like a brief's: publish it so it
    # appears on Plans and is reachable by the same evidence/outcome paths.
    if final_trade_plan:
        try:
            from .plan import plan_store

            created = float(session.get("created_at") or time.time())
            published = plan_store().create(
                title=str(brief.get("title") or "Panel research"),
                report=moderator_report,
                market_report=moderator_report,
                trade_plan=final_trade_plan,
                symbol=", ".join(brief.get("symbols") or []),
                session_id=sid,
                date=time.strftime("%Y-%m-%d", time.localtime(created)),
                run_started_at=created,
                run_finished_at=time.time(),
                kind="panel",
            )
            store.update(sid, plan_id=published["id"])
        except Exception:  # noqa: BLE001 — publication must not fail the panel
            log.warning("could not publish panel plan for %s", sid, exc_info=True)
    store.append_event(sid, "panel", "Panel complete: {} report(s), moderator {}.".format(
        len(results), moderator_label))
    store.set_status(sid, "done", provider="panel")
    return {"status": "done", "report": moderator_report, "members": len(results)}

