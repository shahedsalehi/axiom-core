"""SQLite-backed audit ledger: writers, readers and the raw JSONL mirror.

Four append-only tables (schema v12, owned by :mod:`app.core.db`):

``audit_llm_calls``
    one row per LLM HTTP attempt, with the exact redacted request and response.
``audit_http``
    one row per outbound API call (news, sentiment, search, crypto, macro, …).
``audit_decisions``
    one row per trade decision, with its reason and the evidence behind it.
``audit_exports``
    provenance for every bundle handed to a human.

Design rules, mirroring the house persistence contract:

- **Append-only.** ``record_*`` inserts; nothing updates a row afterwards, except
  :meth:`AuditStore.set_decision_outcome`, which writes exactly two columns.
- **``seq`` is computed inside the INSERT** (never by a preceding ``SELECT MAX``),
  so two concurrent writers — which the panel produces by construction — cannot
  read the same value and collide.
- **A list query never reads a body.** Every reader selects an explicit column
  tuple; ``request_json``/``response_json`` appear only in the single-row getters.
- **Every write is best-effort.** A failure logs a warning and returns ``""``;
  an audit problem must never fail a research run.
- **Bodies are redacted and size-capped** before they reach a column, and
  ``body_truncated``/``redactions`` record that it happened.

The JSONL mirror under ``data_cache/audit/`` is the survival copy: it is what a
reviewer can ``jq`` without a database, and it is what would let the ledger be
rebuilt if a migration ever had to.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from app.core import db
from app.core.config import load_settings
from app.core.redact import MARKER, redact, redaction_count

from .context import current_context_row
from .pricing import LOCAL_PROVIDERS, cost_usd, extract_usage, price_for

log = logging.getLogger("axiom.audit.store")

#: Where the JSONL survival copies live. ``AXIOM_AUDIT_RAW_DIR`` exists so the
#: test suite can keep them out of the real ``data_cache/``.
#:
#: **Repo-root ``data_cache/``, not ``backend/data_cache/``.** That is the tree the
#: app treats as its store of record — it is where the SQLite database lives, and
#: the ledger's SQLite rows and its JSONL survival copy belong together. Putting
#: the mirror under ``backend/`` split the one record across two trees (and is
#: exactly the mistake ``parents[2]`` makes: this file is
#: ``<root>/backend/app/audit/store.py``, so the repo root is ``parents[3]``).
DEFAULT_RAW_DIR = Path(__file__).resolve().parents[3] / "data_cache" / "audit"
RAW_DIR_ENV = "AXIOM_AUDIT_RAW_DIR"

#: Written by :func:`AuditStore.counts` and friends: the audit store needs the
#: schema, and the schema is owned by one module per the persistence contract.
_INIT_LOCK = threading.Lock()


def raw_dir() -> Path:
    """Resolve the raw-mirror directory (env override wins, read per call)."""
    override = os.environ.get(RAW_DIR_ENV, "").strip()
    return Path(override) if override else DEFAULT_RAW_DIR


# --------------------------------------------------------------- coercions ---
#
# The STRICT columns enforce types, so every value is coerced here rather than
# trusting a caller. These mirror app.agent.store's helpers on purpose: the two
# stores accept the same loosely-typed documents from the same callers.


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list, tuple)):
        return _json_text(value)
    return str(value)


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number in (float("inf"), float("-inf")):
        return default
    return number


def _as_float_or_none(value: Any) -> float | None:
    """A nullable REAL for the columns that may legitimately be unknown."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_bool_int(value: Any) -> int:
    return 1 if value else 0


def _ok_int(value: Any, status: Any) -> int:
    """Whether a call succeeded, defaulting to the HTTP status.

    Deriving this in the *store* as well as the wrapper matters: a direct caller
    (a test, a script, a future capture point) that passes a status but forgets
    the flag must not have every row silently recorded as a failure. That failure
    mode is invisible — the page renders, the numbers are just wrong.
    """
    if value is not None:
        return _as_bool_int(value)
    try:
        code = int(status or 0)
    except (TypeError, ValueError):
        return 0
    return 1 if 0 < code < 400 else 0


# ------------------------------------------------- provider payload readers ---
#
# These read an *unparsed* provider response. They live here, not in the package
# facade, for two reasons: the store derives usage/finish-reason/tool-names itself
# (see record_llm_call), and the facade imports the store — so putting them in the
# facade would be an import cycle. The facade re-exports them.

def finish_reason_from(response: Any) -> str:
    """Normalize a provider's stop reason from an unparsed payload.

    The providers disagree on both the field and the vocabulary: OpenAI gives
    ``choices[0].finish_reason`` (``stop``/``length``); Anthropic gives a
    top-level ``stop_reason`` where ``max_tokens`` means truncated; Gemini gives
    ``candidates[0].finishReason`` in shouting case (``MAX_TOKENS``, ``STOP``).
    The ledger wants one vocabulary, because "was this report cut off?" is the
    question the column exists to answer.
    """
    if not isinstance(response, dict):
        return ""
    raw = ""
    try:
        choices = response.get("choices") or []
        if choices and isinstance(choices[0], dict):
            raw = str(choices[0].get("finish_reason") or "")
        if not raw:
            raw = str(response.get("stop_reason") or "")
        if not raw:
            candidates = response.get("candidates") or []
            if candidates and isinstance(candidates[0], dict):
                raw = str(candidates[0].get("finishReason") or "")
    except Exception:  # noqa: BLE001
        return ""
    normalized = raw.strip().lower()
    if normalized == "max_tokens":
        return "length"
    return normalized


def tool_names_from(response: Any) -> list[str]:
    """Tool names requested by the model, from an unparsed provider payload.

    A capture point that has the raw body but not the parsed reply should still
    record *what the model asked for* — the single most useful column when reading
    a run back.
    """
    names: list[str] = []
    if not isinstance(response, dict):
        return names
    try:
        choices = response.get("choices") or []
        if choices and isinstance(choices[0], dict):
            for tc in choices[0].get("message", {}).get("tool_calls") or []:
                fn = (tc or {}).get("function") or {}
                if fn.get("name"):
                    names.append(str(fn["name"]))
        for block in response.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name"):
                names.append(str(block["name"]))
        for cand in response.get("candidates") or []:
            for part in (cand or {}).get("content", {}).get("parts", []) or []:
                fc = (part or {}).get("functionCall") or {}
                if fc.get("name"):
                    names.append(str(fc["name"]))
    except Exception:  # noqa: BLE001 — shape probing is best-effort by definition
        return names
    return names


#: Historical private name, kept because the package facade used it.
_tool_names_from = tool_names_from


def _json_text(value: Any) -> str:
    try:
        return json.dumps(value, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return json.dumps(str(value))


def _json_or(text: Any, fallback: Any) -> Any:
    if not isinstance(text, str) or not text:
        return fallback
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return fallback


def _parse_body(text: Any, fallback: Any = None) -> Any:
    """Read a body column back for display.

    A body is stored as JSON when the capture point had a structure, and verbatim
    when it had plain text (a non-JSON error page). Only attempt JSON decoding
    when it looks like JSON, so HTML comes back as HTML instead of an empty dict.
    """
    if text is None:
        return fallback
    if not isinstance(text, str):
        return text
    stripped = text.strip()
    if not stripped:
        return fallback
    if stripped[0] in "{[":
        return _json_or(stripped, fallback)
    return text


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def sha16(text: str) -> str:
    """Stable short fingerprint for a prompt body or a document (16 hex chars)."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def sha256_file(path: str | Path) -> str:
    """Full sha256 of a file (used to fingerprint an export bundle)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def cap_body(value: Any, limit: int) -> tuple[str, bool]:
    """Serialize ``value`` and cap it at ``limit`` bytes.

    Returns ``(text, truncated)``. Serialization happens first so a dict becomes
    JSON rather than a Python repr — the ledger should be machine-readable.
    A plain string (a non-JSON error page, a raw text reply) is stored verbatim
    rather than JSON-quoted: smaller, and readable in a ``jq`` dump.
    """
    text = value if isinstance(value, str) else _json_text(value)
    if limit <= 0:
        return text, False
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= limit:
        return text, False
    # Cut on a byte boundary and mark it, so nothing silently loses its tail.
    head = encoded[: max(0, limit - 24)].decode("utf-8", "ignore")
    return head + "\n…[truncated]", True


# ------------------------------------------------------------------- seq SQL ---
#
# Mirrors app.agent.store: inline in the INSERT so two writers cannot read the
# same MAX(seq) before either writes.

def _seq_expr(table: str) -> str:
    return f"(SELECT COALESCE(MAX(seq), 0) FROM {table})"


# ------------------------------------------------ column projections (reads) ---
#
# Explicit column tuples exist so a list query provably cannot read a body: the
# tests assert the generated SQL contains no `request_json`/`response_json`.

CALL_COLUMNS: tuple[str, ...] = (
    "id, seq, ts, ended_at, duration_ms, session_id, parent_id, plan_id, role, "
    "round, attempt, provider, api, model, base_url, key_id, endpoint, stream, "
    "status, ok, finish_reason, error, n_messages, prompt_chars, response_chars, "
    "n_tool_calls, tool_names, tokens_prompt, tokens_completion, tokens_total, "
    "tokens_estimated, cost_usd, system_sha, prompt_id, prompt_version, "
    "request_id, body_truncated, redactions"
)

HTTP_COLUMNS: tuple[str, ...] = (
    "id, seq, ts, duration_ms, session_id, caller, provider, kind, method, url, "
    "host, path, status, ok, response_bytes, error, from_cache, request_body, "
    "response_preview, redactions"
)

DECISION_COLUMNS: tuple[str, ...] = (
    "id, seq, ts, session_id, plan_id, kind, subject, side, instrument, "
    "confidence, sizing, risk_score, reason, rationale, evidence_refs, call_ids, "
    "step_ids, outcome, outcome_pct, prompt_id, prompt_version, actor, extra"
)

EXPORT_COLUMNS: tuple[str, ...] = (
    "id, seq, ts, scope, scope_id, kind, format, path, bytes, sha256, files, "
    "filters, actor"
)

#: JSON-encoded columns, decoded on the way out so callers never see raw text.
_CALL_JSON_FIELDS = ("tool_names",)
_HTTP_JSON_FIELDS: tuple[str, ...] = ()
_DECISION_JSON_FIELDS = ("evidence_refs", "call_ids", "step_ids", "extra")
_EXPORT_JSON_FIELDS = ("files", "filters")

#: INTEGER-as-bool columns, returned as real booleans.
_CALL_BOOL_FIELDS = ("ok", "stream", "tokens_estimated", "body_truncated")
_HTTP_BOOL_FIELDS = ("ok", "from_cache")


def _decode(row: Mapping[str, Any], json_fields: tuple[str, ...], bool_fields: tuple[str, ...]) -> dict:
    """Turn a row into a JSON-safe dict: JSON columns parsed, ints→bool."""
    out = {k: row[k] for k in row.keys()}
    for f in json_fields:
        if f in out:
            out[f] = _json_or(out[f], [] if f != "extra" and f != "filters" else {})
    for f in bool_fields:
        if f in out:
            out[f] = bool(out[f])
    return out


class AuditStore:
    """The audit ledger. One instance per database; safe to call from any thread."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        # ``None`` means "the application database", resolved at call time so
        # AXIOM_DATABASE_URL / AXIOM_AUDIT_DB stay live (the same seam the rest
        # of the stores use, and what makes the test suite isolate cleanly).
        self.db_path = Path(db_path) if db_path is not None else None
        # Keyed on the resolved target, not a bool: `_target()` is resolved per
        # call, so changing the audit DB at runtime otherwise skipped its schema.
        self._ready: set[str] = set()

    # ------------------------------------------------------------- plumbing --

    def _target(self) -> str | Path | None:
        """Resolve the database: explicit path > AXIOM_AUDIT_DB > app database."""
        if self.db_path is not None:
            return self.db_path
        try:
            override = (load_settings().audit_db or "").strip()
        except Exception:  # noqa: BLE001 — settings must never break audit
            override = ""
        if override:
            return Path(override)
        return None

    @contextmanager
    def _open(self) -> Iterator[Any]:
        """A connection with the schema ensured (once per process per database)."""
        target = db.database_target(self._target()).describe()
        if target not in self._ready:
            with _INIT_LOCK:
                if target not in self._ready:
                    with db.connect(self._target()) as conn:
                        db.init_schema(conn)
                    self._ready.add(target)
        with db.connect(self._target()) as conn:
            yield conn

    def available(self) -> bool:
        """True when the ledger can be written (False on any schema failure)."""
        try:
            with self._open() as conn:
                conn.execute("SELECT 1 FROM audit_llm_calls LIMIT 1")
            return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------ raw mirror --

    def _mirror(self, name: str, payload: dict) -> None:
        """Append one line to the JSONL survival copy (best-effort).

        Folds to ``<name>.NNNN.jsonl`` once the active file passes
        ``AXIOM_AUDIT_RAW_FOLD`` lines, so a long-lived instance does not grow one
        unbounded file. A failure is logged and swallowed — the SQLite row is the
        authoritative record.
        """
        try:
            if not load_settings().audit_raw_mirror:
                return
            fold = max(1, int(load_settings().audit_raw_fold))
            root = raw_dir()
            root.mkdir(parents=True, exist_ok=True)
            active = root / f"{name}.jsonl"
            line = _json_text(payload) + "\n"
            key = str(active)
            with _MIRROR_LOCK:
                # Seed the counter from the file once per process, not on every write.
                count = _MIRROR_LINES.get(key)
                if count is None:
                    count = _count_lines(active) if active.exists() else 0
                if active.exists() and count >= fold:
                    index = 1
                    while (root / f"{name}.{index:04d}.jsonl").exists():
                        index += 1
                    try:
                        active.replace(root / f"{name}.{index:04d}.jsonl")
                        count = 0
                    except OSError as exc:
                        # Another process holds the file open (Windows). Keep appending
                        # rather than dropping the survival copy for this row.
                        log.debug("audit mirror fold deferred for %s: %s", name, exc)
                with active.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                _MIRROR_LINES[key] = count + 1
        except Exception as exc:  # noqa: BLE001
            log.debug("audit raw mirror write failed: %s", exc)

    # ------------------------------------------------------------ LLM calls --

    def record_llm_call(self, **fields: Any) -> str:
        """Insert one LLM call row; returns its id (``""`` on failure).

        Accepts the loosely-typed shape the capture layer builds. Attribution
        fields default from the ambient :mod:`app.audit.context`, so a caller only
        has to pass what is genuinely specific to this call.
        """
        try:
            settings = load_settings()
            cap = int(settings.audit_max_body or 0)
            store_bodies = bool(settings.audit_store_bodies)

            ctx = current_context_row()
            stats: dict[str, int] = {}

            request_raw = fields.get("request", {})
            response_raw = fields.get("response", {})
            if not store_bodies:
                request_text, request_trunc = _json_text(
                    {"_omitted": "AXIOM_AUDIT_STORE_BODIES=0"}
                ), False
                response_text, response_trunc = "", False
            else:
                # Redact BEFORE capping: a secret in the last bytes of a huge body
                # must not survive because we cut it off after scrubbing.
                request_text, request_trunc = cap_body(
                    redact(request_raw, stats=stats), cap
                )
                response_text, response_trunc = cap_body(
                    redact(response_raw, stats=stats), cap
                )

            call_id = _text(fields.get("id")) or _new_id()
            # Usage, finish reason and tool names are all derivable from the raw
            # response, so the store derives them rather than trusting the caller
            # to have done it. A direct caller (a script, a test, a future capture
            # point) that passes only `response=` then still produces a row with
            # real numbers — and a missing derivation would be invisible, because
            # the page renders fine with zeros in it.
            usage = extract_usage(response_raw)
            tokens_prompt = _as_int(fields.get("tokens_prompt")) or usage["prompt"]
            tokens_completion = _as_int(fields.get("tokens_completion")) or usage["completion"]
            tokens_total = _as_int(fields.get("tokens_total")) or usage["total"]
            if not tokens_total:
                tokens_total = tokens_prompt + tokens_completion
            estimated = fields.get("tokens_estimated")
            if estimated is None:
                estimated = 0 if usage["found"] else 1
            finish_reason = _text(fields.get("finish_reason")) or finish_reason_from(response_raw)
            tool_names = fields.get("tool_names")
            if not tool_names:
                tool_names = tool_names_from(response_raw)
            cost = fields.get("cost_usd")
            if cost in (None, ""):
                cost = cost_usd(
                    _text(fields.get("model")),
                    tokens_prompt,
                    tokens_completion,
                    _text(fields.get("provider")),
                )
            # The hash is the durable prompt→output link, so derive it from the
            # rendered prompt when the caller supplies the text. A caller that
            # forgets the hash would otherwise leave the one column that ties a
            # report to a prompt version permanently blank.
            system_sha = _text(fields.get("system_sha"))
            if not system_sha and fields.get("system_text"):
                system_sha = sha16(_text(fields.get("system_text")))
            row = {
                "id": call_id,
                "ts": _as_float(fields.get("ts"), time.time()),
                "ended_at": _as_float(fields.get("ended_at"), time.time()),
                "duration_ms": _as_int(fields.get("duration_ms")),
                "session_id": _text(fields.get("session_id") or ctx["session_id"]),
                "parent_id": _text(fields.get("parent_id") or ctx["parent_id"]),
                "plan_id": _text(fields.get("plan_id") or ctx["plan_id"]),
                "role": _text(fields.get("role") or ctx["role"]),
                "round": _as_int(fields.get("round", ctx["round"])),
                "attempt": max(1, _as_int(fields.get("attempt"), 1)),
                "provider": _text(fields.get("provider")),
                "api": _text(fields.get("api")),
                "model": _text(fields.get("model")),
                "base_url": _text(fields.get("base_url")),
                "key_id": _text(fields.get("key_id")),
                "endpoint": _text(fields.get("endpoint")),
                "stream": _as_bool_int(fields.get("stream")),
                "status": _as_int(fields.get("status")),
                "ok": _ok_int(fields.get("ok"), fields.get("status")),
                "finish_reason": finish_reason,
                "error": _text(redact(fields.get("error") or "", stats=stats)),
                "n_messages": _as_int(fields.get("n_messages")),
                "prompt_chars": _as_int(fields.get("prompt_chars")),
                "response_chars": _as_int(fields.get("response_chars")),
                "n_tool_calls": _as_int(fields.get("n_tool_calls")) or len(tool_names or []),
                "tool_names": _json_text(tool_names or []),
                "tokens_prompt": tokens_prompt,
                "tokens_completion": tokens_completion,
                "tokens_total": tokens_total,
                "tokens_estimated": _as_bool_int(estimated),
                "cost_usd": _as_float(cost),
                "system_sha": system_sha,
                "prompt_id": _text(fields.get("prompt_id") or ctx.get("prompt_id")),
                "prompt_version": _as_int(fields.get("prompt_version") or ctx.get("prompt_version")),
                "request_id": _text(fields.get("request_id")),
                "request_json": request_text,
                "response_json": response_text,
                "body_truncated": _as_bool_int(request_trunc or response_trunc),
                "redactions": redaction_count(stats) + _as_int(fields.get("redactions")),
            }
            names = list(row)
            sql = (
                f"INSERT INTO audit_llm_calls (seq, {', '.join(names)}) "
                f"VALUES ({_seq_expr('audit_llm_calls')} + 1, "
                f"{', '.join(':' + n for n in names)})"
            )
            with self._open() as conn:
                conn.execute(sql, row)

            self._mirror(
                "llm",
                {
                    "id": call_id,
                    "ts": row["ts"],
                    "session_id": row["session_id"],
                    "role": row["role"],
                    "round": row["round"],
                    "model": row["model"],
                    "status": row["status"],
                    "request": request_text,
                    "response": response_text,
                },
            )
            return call_id
        except Exception as exc:  # noqa: BLE001 — audit must never break a run
            log.warning("failed to record LLM call for audit: %s", exc)
            return ""

    def get_call(self, call_id: str, *, include_bodies: bool = True) -> dict | None:
        """One call in full, or None. Bodies are parsed JSON, not raw text."""
        cols = "*, " if include_bodies else f"{CALL_COLUMNS}, "
        with self._open() as conn:
            row = conn.execute(
                f"SELECT {cols.rstrip(', ')} FROM audit_llm_calls WHERE id = :id",
                {"id": call_id},
            ).fetchone()
        if row is None:
            return None
        out = _decode(row, _CALL_JSON_FIELDS, _CALL_BOOL_FIELDS)
        if include_bodies:
            out["request"] = _parse_body(out.get("request_json"), {})
            out["response"] = _parse_body(out.get("response_json"), {})
        return out

    def list_calls(self, **filters: Any) -> list[dict]:
        """Newest-first call rows — metadata only, never a body.

        Filters: ``session_id``, ``role``, ``provider``, ``model``, ``ok``,
        ``since``, ``until``, ``min_tokens``, ``q`` (matches error/tool names),
        ``limit``, ``offset``.
        """
        where, params = self._call_where(filters)
        limit = max(1, min(_as_int(filters.get("limit"), 100), 1000))
        offset = max(0, _as_int(filters.get("offset")))
        sql = (
            f"SELECT {CALL_COLUMNS} FROM audit_llm_calls {where} "
            "ORDER BY ts DESC, seq DESC LIMIT :limit OFFSET :offset"
        )
        params.update({"limit": limit, "offset": offset})
        with self._open() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_decode(r, _CALL_JSON_FIELDS, _CALL_BOOL_FIELDS) for r in rows]

    def count_calls(self, **filters: Any) -> int:
        where, params = self._call_where(filters)
        with self._open() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM audit_llm_calls {where}", params
            ).fetchone()
        return int(row["n"]) if row else 0

    @staticmethod
    def _call_where(filters: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        clauses: list[str] = []
        params: dict[str, Any] = {}
        simple = {
            "session_id": "session_id = :session_id",
            "parent_id": "parent_id = :parent_id",
            "plan_id": "plan_id = :plan_id",
            "role": "role = :role",
            "provider": "provider = :provider",
            "model": "model = :model",
            "prompt_id": "prompt_id = :prompt_id",
        }
        for key, clause in simple.items():
            value = filters.get(key)
            if value not in (None, ""):
                clauses.append(clause)
                params[key] = value
        if filters.get("ok") is not None:
            clauses.append("ok = :ok")
            params["ok"] = _as_bool_int(filters["ok"])
        since = _as_float_or_none(filters.get("since"))
        if since is not None:
            clauses.append("ts >= :since")
            params["since"] = since
        until = _as_float_or_none(filters.get("until"))
        if until is not None:
            clauses.append("ts <= :until")
            params["until"] = until
        min_tokens = _as_float_or_none(filters.get("min_tokens"))
        if min_tokens is not None:
            clauses.append("tokens_total >= :min_tokens")
            params["min_tokens"] = int(min_tokens)
        q = (filters.get("q") or "").strip()
        if q:
            clauses.append("(error LIKE :q OR tool_names LIKE :q OR model LIKE :q)")
            params["q"] = f"%{q}%"
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    # ----------------------------------------------------------- HTTP calls --

    def record_http(self, **fields: Any) -> str:
        """Insert one outbound-HTTP row; returns its id (``""`` on failure)."""
        try:
            ctx = current_context_row()
            stats: dict[str, int] = {}
            url = _text(fields.get("url"))
            # A bearer token embedded in the PATH (Discord/Slack webhooks) has no
            # query prefix for the value patterns to key on. Collect long path
            # segments so the same secret can be scrubbed from host/path/preview.
            url_secrets: list[str] = []
            try:
                from urllib.parse import urlparse

                url_secrets = [
                    segment
                    for segment in urlparse(url).path.split("/")
                    if len(segment) >= 20
                ]
            except Exception:  # noqa: BLE001 — an unparsable URL has no secrets to find
                url_secrets = []
            url_safe = redact(url, stats=stats)
            # Host/path are derivable from the URL, so derive them when the caller
            # did not: a direct writer passing only a URL must still produce a row
            # the UI can group by provider host. They are derived from the REDACTED
            # url, and explicit values are scrubbed too.
            host = _text(fields.get("host"))
            path = _text(fields.get("path"))
            if not host or not path:
                try:
                    from urllib.parse import urlparse

                    parsed = urlparse(url_safe)
                    # `netloc` includes `user:password@`; a URL with embedded credentials
                    # must not put them on the audit row (redaction would catch many, but
                    # the column is supposed to be a hostname).
                    host = host or parsed.hostname or ""
                    try:
                        port = parsed.port
                    except ValueError:
                        port = None
                    if port:
                        host = f"{host}:{port}"
                    path = path or parsed.path
                except Exception:  # noqa: BLE001 — an unparsable URL keeps ''
                    pass
            host = redact(host, stats=stats)
            path = redact(path, stats=stats)
            request_body, _ = cap_body(redact(fields.get("request_body") or "", stats=stats), 8192)
            preview = _text(redact(fields.get("response_preview") or "", stats=stats))
            for secret in url_secrets:
                preview = preview.replace(secret, MARKER)
                path = path.replace(secret, MARKER)
            if len(preview) > 2048:
                preview = preview[:2048] + "…"
            row = {
                "id": _text(fields.get("id")) or _new_id(),
                "ts": _as_float(fields.get("ts"), time.time()),
                "duration_ms": _as_int(fields.get("duration_ms")),
                "session_id": _text(fields.get("session_id") or ctx["session_id"]),
                "caller": _text(fields.get("caller") or ctx["caller"]),
                "provider": _text(fields.get("provider")),
                "kind": _text(fields.get("kind")),
                "method": _text(fields.get("method"), "GET").upper(),
                "url": url_safe,
                "host": host,
                "path": path,
                "status": _as_int(fields.get("status")),
                "ok": _ok_int(fields.get("ok"), fields.get("status")),
                "response_bytes": _as_int(fields.get("response_bytes")),
                "error": _text(redact(fields.get("error") or "", stats=stats)),
                "from_cache": _as_bool_int(fields.get("from_cache")),
                "request_body": request_body,
                "response_preview": preview,
                "redactions": redaction_count(stats),
            }
            names = list(row)
            sql = (
                f"INSERT INTO audit_http (seq, {', '.join(names)}) "
                f"VALUES ({_seq_expr('audit_http')} + 1, "
                f"{', '.join(':' + n for n in names)})"
            )
            with self._open() as conn:
                conn.execute(sql, row)
            self._mirror(
                "http",
                {
                    "id": row["id"],
                    "ts": row["ts"],
                    "session_id": row["session_id"],
                    "provider": row["provider"],
                    "kind": row["kind"],
                    "method": row["method"],
                    "url": row["url"],
                    "status": row["status"],
                    "duration_ms": row["duration_ms"],
                    "response_preview": preview,
                },
            )
            return row["id"]
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to record HTTP call for audit: %s", exc)
            return ""

    def list_http(self, **filters: Any) -> list[dict]:
        """Newest-first outbound-call rows (never a full body)."""
        clauses: list[str] = []
        params: dict[str, Any] = {}
        for key in ("session_id", "provider", "kind", "method"):
            value = filters.get(key)
            if value not in (None, ""):
                clauses.append(f"{key} = :{key}")
                params[key] = value
        if filters.get("ok") is not None:
            clauses.append("ok = :ok")
            params["ok"] = _as_bool_int(filters["ok"])
        since = _as_float_or_none(filters.get("since"))
        if since is not None:
            clauses.append("ts >= :since")
            params["since"] = since
        until = _as_float_or_none(filters.get("until"))
        if until is not None:
            clauses.append("ts <= :until")
            params["until"] = until
        q = (filters.get("q") or "").strip()
        if q:
            clauses.append("(url LIKE :q OR error LIKE :q OR caller LIKE :q)")
            params["q"] = f"%{q}%"
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        limit = max(1, min(_as_int(filters.get("limit"), 100), 1000))
        offset = max(0, _as_int(filters.get("offset")))
        params.update({"limit": limit, "offset": offset})
        sql = (
            f"SELECT {HTTP_COLUMNS} FROM audit_http {where} "
            "ORDER BY ts DESC, seq DESC LIMIT :limit OFFSET :offset"
        )
        with self._open() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_decode(r, _HTTP_JSON_FIELDS, _HTTP_BOOL_FIELDS) for r in rows]

    def get_http(self, row_id: str) -> dict | None:
        with self._open() as conn:
            row = conn.execute(
                f"SELECT {HTTP_COLUMNS} FROM audit_http WHERE id = :id", {"id": row_id}
            ).fetchone()
        return _decode(row, _HTTP_JSON_FIELDS, _HTTP_BOOL_FIELDS) if row else None

    # ------------------------------------------------------------- decisions --

    def record_decision(self, **fields: Any) -> str:
        """Insert one decision row; returns its id (``""`` on failure)."""
        try:
            ctx = current_context_row()
            stats: dict[str, int] = {}
            decision_id = _text(fields.get("id")) or _new_id()
            row = {
                "id": decision_id,
                "ts": _as_float(fields.get("ts"), time.time()),
                "session_id": _text(fields.get("session_id") or ctx["session_id"]),
                "plan_id": _text(fields.get("plan_id") or ctx["plan_id"]),
                "kind": _text(fields.get("kind"), "idea"),
                "subject": _text(fields.get("subject")).strip().upper(),
                "side": _text(fields.get("side")).strip().lower(),
                "instrument": _text(fields.get("instrument")).strip().lower(),
                "confidence": _text(fields.get("confidence")).strip().lower(),
                "sizing": _text(fields.get("sizing")).strip().lower(),
                "risk_score": _as_float_or_none(fields.get("risk_score")),
                "reason": _text(redact(fields.get("reason") or "", stats=stats)),
                "rationale": _text(redact(fields.get("rationale") or "", stats=stats)),
                "evidence_refs": _json_text(fields.get("evidence_refs") or []),
                "call_ids": _json_text(fields.get("call_ids") or []),
                "step_ids": _json_text(fields.get("step_ids") or []),
                "outcome": _text(fields.get("outcome")),
                "outcome_pct": _as_float_or_none(fields.get("outcome_pct")),
                "prompt_id": _text(fields.get("prompt_id")),
                "prompt_version": _as_int(fields.get("prompt_version")),
                "actor": _text(fields.get("actor"), "agent"),
                "extra": _json_text(fields.get("extra") or {}),
            }
            names = list(row)
            sql = (
                f"INSERT INTO audit_decisions (seq, {', '.join(names)}) "
                f"VALUES ({_seq_expr('audit_decisions')} + 1, "
                f"{', '.join(':' + n for n in names)})"
            )
            with self._open() as conn:
                conn.execute(sql, row)
            return decision_id
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to record decision for audit: %s", exc)
            return ""

    def set_decision_outcome(self, decision_id: str, outcome: str, pct: float | None = None) -> bool:
        """Fill in a decision's realized outcome — the one permitted mutation.

        Deliberately writes exactly two columns, so an outcome pass can never
        rewrite the reason or the evidence it is scoring.
        """
        try:
            with self._open() as conn:
                cur = conn.execute(
                    "UPDATE audit_decisions SET outcome = :outcome, outcome_pct = :pct "
                    "WHERE id = :id",
                    {"outcome": _text(outcome), "pct": _as_float_or_none(pct), "id": decision_id},
                )
            return cur.rowcount > 0
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to write decision outcome %s: %s", decision_id, exc)
            return False

    def list_decisions(self, **filters: Any) -> list[dict]:
        clauses: list[str] = []
        params: dict[str, Any] = {}
        for key in ("session_id", "plan_id", "subject", "kind", "outcome", "actor"):
            value = filters.get(key)
            if value not in (None, ""):
                clauses.append(f"{key} = :{key}")
                # `subject` is stored upper-cased (it is normally a ticker), so the
                # filter must normalize identically. Without this, write/read
                # disagree: record_decision(subject="gld") stores "GLD" and
                # list_decisions(subject="gld") finds nothing — a filter that
                # silently returns an empty list looks exactly like "no decisions".
                params[key] = str(value).strip().upper() if key == "subject" else value
        since = _as_float_or_none(filters.get("since"))
        if since is not None:
            clauses.append("ts >= :since")
            params["since"] = since
        until = _as_float_or_none(filters.get("until"))
        if until is not None:
            clauses.append("ts <= :until")
            params["until"] = until
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        limit = max(1, min(_as_int(filters.get("limit"), 200), 2000))
        offset = max(0, _as_int(filters.get("offset")))
        params.update({"limit": limit, "offset": offset})
        sql = (
            f"SELECT {DECISION_COLUMNS} FROM audit_decisions {where} "
            "ORDER BY ts DESC, seq DESC LIMIT :limit OFFSET :offset"
        )
        with self._open() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_decode(r, _DECISION_JSON_FIELDS, ()) for r in rows]

    def get_decision(self, decision_id: str) -> dict | None:
        with self._open() as conn:
            row = conn.execute(
                f"SELECT {DECISION_COLUMNS} FROM audit_decisions WHERE id = :id",
                {"id": decision_id},
            ).fetchone()
        return _decode(row, _DECISION_JSON_FIELDS, ()) if row else None

    # --------------------------------------------------------------- exports --

    def record_export(self, **fields: Any) -> str:
        try:
            row = {
                "id": _text(fields.get("id")) or _new_id(),
                "ts": _as_float(fields.get("ts"), time.time()),
                "scope": _text(fields.get("scope")),
                "scope_id": _text(fields.get("scope_id")),
                "kind": _text(fields.get("kind"), "bundle"),
                "format": _text(fields.get("format"), "zip"),
                "path": _text(fields.get("path")),
                "bytes": _as_int(fields.get("bytes")),
                "sha256": _text(fields.get("sha256")),
                "files": _json_text(fields.get("files") or []),
                "filters": _json_text(fields.get("filters") or {}),
                "actor": _text(fields.get("actor")),
            }
            names = list(row)
            sql = (
                f"INSERT INTO audit_exports (seq, {', '.join(names)}) "
                f"VALUES ({_seq_expr('audit_exports')} + 1, "
                f"{', '.join(':' + n for n in names)})"
            )
            with self._open() as conn:
                conn.execute(sql, row)
            return row["id"]
        except Exception as exc:  # noqa: BLE001
            log.warning("failed to record export for audit: %s", exc)
            return ""

    def list_exports(self, limit: int = 100) -> list[dict]:
        with self._open() as conn:
            rows = conn.execute(
                f"SELECT {EXPORT_COLUMNS} FROM audit_exports "
                "ORDER BY ts DESC, seq DESC LIMIT :limit",
                {"limit": max(1, min(_as_int(limit, 100), 1000))},
            ).fetchall()
        return [_decode(r, _EXPORT_JSON_FIELDS, ()) for r in rows]

    def get_export(self, export_id: str) -> dict | None:
        with self._open() as conn:
            row = conn.execute(
                f"SELECT {EXPORT_COLUMNS} FROM audit_exports WHERE id = :id",
                {"id": export_id},
            ).fetchone()
        return _decode(row, _EXPORT_JSON_FIELDS, ()) if row else None

    # ----------------------------------------------------------- prompt store --
    #
    # The prompt registry (app.agent.prompts) is the domain logic; these are the
    # rows. Kept here rather than in a second SQLite store because both answer
    # "what produced this research?" and belong to one backup/one migration.

    def upsert_template(self, **fields: Any) -> None:
        """Insert-or-update a template's metadata row (never its bodies)."""
        tid = _text(fields.get("id"))
        if not tid:
            raise ValueError("prompt template requires an id")
        row = {
            "id": tid,
            "kind": _text(fields.get("kind"), "system"),
            "label": _text(fields.get("label")),
            "description": _text(fields.get("description")),
            "variables": _json_text(fields.get("variables") or []),
            "source": _text(fields.get("source"), "builtin"),
            "updated_at": _as_float(fields.get("updated_at")),
        }
        with self._open() as conn:
            conn.execute(
                f"INSERT INTO prompt_templates "
                f"(seq, id, kind, label, description, variables, source, updated_at, active_version) "
                f"VALUES ({_seq_expr('prompt_templates')} + 1, :id, :kind, :label, "
                f":description, :variables, :source, :updated_at, 0) "
                "ON CONFLICT(id) DO UPDATE SET kind = excluded.kind, "
                "label = excluded.label, description = excluded.description, "
                "variables = excluded.variables, source = excluded.source",
                row,
            )

    def list_templates(self) -> list[dict]:
        with self._open() as conn:
            rows = conn.execute(
                "SELECT id, kind, label, description, variables, source, updated_at, "
                "active_version FROM prompt_templates ORDER BY kind, id"
            ).fetchall()
        out = []
        for r in rows:
            d = {k: r[k] for k in r.keys()}
            d["variables"] = _json_or(d.get("variables"), [])
            out.append(d)
        return out

    def get_template(self, template_id: str) -> dict | None:
        with self._open() as conn:
            row = conn.execute(
                "SELECT id, kind, label, description, variables, source, updated_at, "
                "active_version FROM prompt_templates WHERE id = :id",
                {"id": template_id},
            ).fetchone()
        if row is None:
            return None
        d = {k: row[k] for k in row.keys()}
        d["variables"] = _json_or(d.get("variables"), [])
        return d

    def set_active_version(self, template_id: str, version: int) -> bool:
        with self._open() as conn:
            cur = conn.execute(
                "UPDATE prompt_templates SET active_version = :v, updated_at = :ts "
                "WHERE id = :id",
                {"v": _as_int(version), "ts": time.time(), "id": template_id},
            )
        return cur.rowcount > 0

    def list_versions(self, template_id: str) -> list[dict]:
        with self._open() as conn:
            rows = conn.execute(
                "SELECT version, sha, change_note, author, created_at FROM prompt_versions "
                "WHERE template_id = :tid ORDER BY version DESC",
                {"tid": template_id},
            ).fetchall()
        return [{k: r[k] for k in r.keys()} for r in rows]

    def get_version(self, template_id: str, version: int) -> dict | None:
        with self._open() as conn:
            row = conn.execute(
                "SELECT template_id, version, body, sha, change_note, author, created_at "
                "FROM prompt_versions WHERE template_id = :tid AND version = :v",
                {"tid": template_id, "v": _as_int(version)},
            ).fetchone()
        return {k: row[k] for k in row.keys()} if row else None

    def add_version(self, **fields: Any) -> dict:
        """Append one immutable version row; returns it.

        The next version number is computed **inside** the INSERT via a scoped
        ``MAX`` so two concurrent publishers cannot both claim version *n* (the
        UNIQUE index on ``(template_id, version)`` is the backstop).
        """
        tid = _text(fields.get("template_id"))
        body = _text(fields.get("body"))
        if not tid:
            raise ValueError("prompt version requires a template_id")
        row = {
            "id": _new_id(),
            "template_id": tid,
            "bodysha": sha16(body),
            "body": body,
            "change_note": _text(fields.get("change_note")),
            "author": _text(fields.get("author")),
            "created_at": _as_float(fields.get("created_at"), time.time()),
        }
        with self._open() as conn:
            conn.execute(
                "INSERT INTO prompt_versions "
                "(seq, id, template_id, version, body, sha, change_note, author, created_at) "
                f"VALUES ({_seq_expr('prompt_versions')} + 1, :id, :template_id, "
                "(SELECT COALESCE(MAX(version), 0) + 1 FROM prompt_versions "
                " WHERE template_id = :template_id), :body, :bodysha, :change_note, "
                ":author, :created_at)",
                row,
            )
            got = conn.execute(
                "SELECT version, sha, change_note, author, created_at FROM prompt_versions "
                "WHERE template_id = :tid ORDER BY version DESC LIMIT 1",
                {"tid": tid},
            ).fetchone()
        return {k: got[k] for k in got.keys()}

    def delete_versions(self, template_id: str) -> int:
        """Drop every published version of a template (reset to builtin).

        Deliberately does NOT touch the templates row: the registry owns whether
        a template is known, and a reset must leave that intact.
        """
        with self._open() as conn:
            cur = conn.execute(
                "DELETE FROM prompt_versions WHERE template_id = :tid", {"tid": template_id}
            )
            conn.execute(
                "UPDATE prompt_templates SET active_version = 0, updated_at = :ts WHERE id = :id",
                {"ts": time.time(), "id": template_id},
            )
        return cur.rowcount

    def insert_version_raw(self, **fields: Any) -> None:
        """Insert a version with an EXPLICIT version number (legacy import/tests).

        Used by the registry's one-time seed of version 0 from the in-code
        builtin, where the number must be exact rather than next-in-sequence.
        """
        row = {
            "id": _text(fields.get("id")) or _new_id(),
            "template_id": _text(fields.get("template_id")),
            "version": _as_int(fields.get("version")),
            "body": _text(fields.get("body")),
            "sha": _text(fields.get("sha")) or sha16(_text(fields.get("body"))),
            "change_note": _text(fields.get("change_note"), "built-in default"),
            "author": _text(fields.get("author")),
            "created_at": _as_float(fields.get("created_at"), time.time()),
        }
        with self._open() as conn:
            conn.execute(
                "INSERT INTO prompt_versions "
                "(seq, id, template_id, version, body, sha, change_note, author, created_at) "
                f"VALUES ({_seq_expr('prompt_versions')} + 1, :id, :template_id, :version, "
                ":body, :sha, :change_note, :author, :created_at) "
                "ON CONFLICT(template_id, version) DO NOTHING",
                row,
            )

    # ---------------------------------------------------------------- stats --
    #
    # Every aggregate is one aggregate query — the overview page must not pull
    # 20k rows into Python to count them.

    def counts(self) -> dict[str, int]:
        """Row counts per table plus the ts span (for the settings card)."""
        out: dict[str, int] = {}
        with self._open() as conn:
            for table in (
                "audit_llm_calls",
                "audit_http",
                "audit_decisions",
                "audit_exports",
                "prompt_templates",
                "prompt_versions",
            ):
                try:
                    row = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
                    out[table] = int(row["n"]) if row else 0
                except Exception:  # noqa: BLE001 — a missing table reports 0
                    out[table] = 0
            row = conn.execute(
                "SELECT COALESCE(MIN(ts), 0) AS lo, COALESCE(MAX(ts), 0) AS hi "
                "FROM audit_llm_calls"
            ).fetchone()
            out["oldest_ts"] = _as_float(row["lo"]) if row else 0.0
            out["newest_ts"] = _as_float(row["hi"]) if row else 0.0
        return out

    def stats(self, *, since: float | None = None, until: float | None = None) -> dict:
        """Aggregate the ledger for the Overview tab / a report appendix.

        Returns totals, per-provider/model/role breakdowns, a token + cost
        roll-up, an error rate and latency percentiles. All JSON-safe.
        """
        clauses: list[str] = []
        params: dict[str, Any] = {}
        if since is not None:
            clauses.append("ts >= :since")
            params["since"] = since
        if until is not None:
            clauses.append("ts <= :until")
            params["until"] = until
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        with self._open() as conn:
            totals = conn.execute(
                "SELECT COUNT(*) AS calls, "
                "COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0) AS ok_calls, "
                "COALESCE(SUM(tokens_prompt), 0) AS tokens_prompt, "
                "COALESCE(SUM(tokens_completion), 0) AS tokens_completion, "
                "COALESCE(SUM(tokens_total), 0) AS tokens_total, "
                "COALESCE(SUM(cost_usd), 0) AS cost_usd, "
                "COALESCE(AVG(duration_ms), 0) AS avg_ms, "
                "COALESCE(SUM(CASE WHEN body_truncated = 1 THEN 1 ELSE 0 END), 0) AS truncated, "
                "COALESCE(SUM(CASE WHEN tokens_estimated = 1 THEN 1 ELSE 0 END), 0) AS estimated, "
                "COALESCE(SUM(redactions), 0) AS redactions "
                f"FROM audit_llm_calls {where}",
                params,
            ).fetchone()

            def _group_rows(column: str, limit: int = 20) -> list[Any]:
                return conn.execute(
                    f"SELECT {column} AS k, COUNT(*) AS n, "
                    "COALESCE(SUM(tokens_total), 0) AS tokens, "
                    "COALESCE(SUM(cost_usd), 0) AS cost, "
                    "COALESCE(AVG(duration_ms), 0) AS avg_ms "
                    f"FROM audit_llm_calls {where} GROUP BY {column} "
                    "ORDER BY n DESC LIMIT :limit",
                    {**params, "limit": limit},
                ).fetchall()

            # Every query runs and is materialised inside the connection block;
            # the shaping below happens after it closes, so nothing can touch a
            # closed connection by accident (which is exactly what bit the first
            # cut of this method — the group helper was called post-close).
            grouped = {
                "by_provider": _group_rows("provider"),
                "by_model": _group_rows("model"),
                "by_role": _group_rows("role"),
            }

            # Latency percentiles need the individual values; the window filter
            # is folded into the statement so a scoped overview stays scoped.
            dur_clauses = [*clauses, "duration_ms > 0"]
            durations = [
                _as_float(r["duration_ms"])
                for r in conn.execute(
                    "SELECT duration_ms FROM audit_llm_calls WHERE "
                    + " AND ".join(dur_clauses)
                    + " ORDER BY duration_ms",
                    params,
                ).fetchall()
            ]
            http_totals = conn.execute(
                "SELECT COUNT(*) AS calls, "
                "COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0) AS ok_calls, "
                "COALESCE(SUM(response_bytes), 0) AS bytes, "
                "COALESCE(AVG(duration_ms), 0) AS avg_ms "
                f"FROM audit_http {where}",
                params,
            ).fetchone()
            http_by_provider = conn.execute(
                "SELECT provider AS k, kind, COUNT(*) AS n, "
                "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS fails "
                f"FROM audit_http {where} GROUP BY provider, kind ORDER BY n DESC LIMIT 20",
                params,
            ).fetchall()
            decision_totals = conn.execute(
                "SELECT COUNT(*) AS n, "
                "COALESCE(SUM(CASE WHEN outcome = 'hit' THEN 1 ELSE 0 END), 0) AS hits, "
                "COALESCE(SUM(CASE WHEN outcome = 'miss' THEN 1 ELSE 0 END), 0) AS misses "
                f"FROM audit_decisions {where}",
                params,
            ).fetchone()

        calls = int(totals["calls"]) if totals else 0
        ok_calls = int(totals["ok_calls"]) if totals else 0

        def _shape(rows: list[Any]) -> list[dict]:
            return [
                {
                    "key": r["k"] or "",
                    "calls": int(r["n"]),
                    "tokens": int(r["tokens"]),
                    "cost_usd": round(_as_float(r["cost"]), 6),
                    "avg_ms": round(_as_float(r["avg_ms"]), 1),
                }
                for r in rows
            ]

        return {
            "calls": calls,
            "ok_calls": ok_calls,
            "failed_calls": calls - ok_calls,
            "error_rate": round((calls - ok_calls) / calls, 4) if calls else 0.0,
            "tokens_prompt": int(totals["tokens_prompt"]) if totals else 0,
            "tokens_completion": int(totals["tokens_completion"]) if totals else 0,
            "tokens_total": int(totals["tokens_total"]) if totals else 0,
            "cost_usd": round(_as_float(totals["cost_usd"]), 6) if totals else 0.0,
            "avg_duration_ms": round(_as_float(totals["avg_ms"]), 1) if totals else 0.0,
            "p50_ms": _percentile(durations, 0.50),
            "p95_ms": _percentile(durations, 0.95),
            "bodies_truncated": int(totals["truncated"]) if totals else 0,
            "tokens_estimated_calls": int(totals["estimated"]) if totals else 0,
            "redactions": int(totals["redactions"]) if totals else 0,
            "by_provider": _shape(grouped["by_provider"]),
            "by_model": _shape(grouped["by_model"]),
            "by_role": _shape(grouped["by_role"]),
            "http": {
                "calls": int(http_totals["calls"]) if http_totals else 0,
                "failed": (
                    int(http_totals["calls"]) - int(http_totals["ok_calls"])
                    if http_totals
                    else 0
                ),
                "response_bytes": int(http_totals["bytes"]) if http_totals else 0,
                "avg_duration_ms": (
                    round(_as_float(http_totals["avg_ms"]), 1) if http_totals else 0.0
                ),
                "by_provider": [
                    {
                        "provider": r["k"] or "",
                        "kind": r["kind"] or "",
                        "calls": int(r["n"]),
                        "failed": int(r["fails"]),
                    }
                    for r in http_by_provider
                ],
            },
            "decisions": {
                "total": int(decision_totals["n"]) if decision_totals else 0,
                "hits": int(decision_totals["hits"]) if decision_totals else 0,
                "misses": int(decision_totals["misses"]) if decision_totals else 0,
            },
            "since": since,
            "until": until,
        }

    @staticmethod
    def _uses_known_rates(provider: str, model: str, base_url: str) -> bool:
        provider = provider.strip().lower()
        if provider in LOCAL_PROVIDERS and provider != "custom":
            return True
        origin = {
            "openai": "https://api.openai.com",
            "anthropic": "https://api.anthropic.com",
            "gemini": "https://generativelanguage.googleapis.com",
        }.get(provider)
        base_url = base_url.strip().lower().rstrip("/")
        return bool(origin and (not base_url or base_url == origin or base_url.startswith(origin + "/"))
                    and price_for(model, provider) is not None)

    def spend_in_window(self, *, since: float, until: float) -> dict:
        """Track pricing-table estimates and unpriced calls in a half-open window."""
        with self._open() as conn:
            rows = conn.execute(
                "SELECT provider, model, base_url, COUNT(*) AS n, SUM(cost_usd) AS cost "
                "FROM audit_llm_calls WHERE ts >= :since AND ts < :until "
                "GROUP BY provider, model, base_url",
                {"since": since, "until": until},
            ).fetchall()
        priced_cost = 0.0
        priced_calls = unpriced_calls = 0
        for row in rows:
            if self._uses_known_rates(row["provider"], row["model"], row["base_url"]):
                priced_cost += _as_float(row["cost"])
                priced_calls += int(row["n"])
            else:
                unpriced_calls += int(row["n"])
        return {
            "priced_cost_usd": round(priced_cost, 6) if priced_calls else None,
            "unpriced_calls": unpriced_calls,
        }

    def session_cost(self, session_id: str) -> dict:
        """Token/cost roll-up for one session, split by model and by pass."""
        with self._open() as conn:
            rows = conn.execute(
                "SELECT model, role, provider, base_url, COUNT(*) AS n, SUM(tokens_total) AS tokens, "
                "SUM(cost_usd) AS cost, SUM(tokens_estimated) AS estimated "
                "FROM audit_llm_calls WHERE session_id = :sid GROUP BY model, role, provider, base_url",
                {"sid": session_id},
            ).fetchall()
        by_model: dict[str, dict] = {}
        by_role: dict[str, dict] = {}
        total_tokens = total_cost = total_calls = 0
        unpriced_calls = estimated_token_calls = 0
        priced_cost = 0.0
        for r in rows:
            n, tokens = int(r["n"]), int(r["tokens"])
            cost = _as_float(r["cost"])
            total_tokens += tokens
            total_cost += cost
            total_calls += n
            estimated_token_calls += int(r["estimated"])
            if self._uses_known_rates(r["provider"], r["model"], r["base_url"]):
                priced_cost += cost
            else:
                unpriced_calls += n
            for bucket, key in ((by_model, r["model"] or "—"), (by_role, r["role"] or "—")):
                entry = bucket.setdefault(key, {"calls": 0, "tokens": 0, "cost_usd": 0.0})
                entry["calls"] += n
                entry["tokens"] += tokens
                entry["cost_usd"] = round(entry["cost_usd"] + cost, 6)
        return {
            "session_id": session_id,
            "calls": total_calls,
            "tokens_total": total_tokens,
            "cost_usd": round(total_cost, 6),
            "priced_cost_usd": round(priced_cost, 6) if total_calls > unpriced_calls else None,
            "unpriced_calls": unpriced_calls,
            "estimated_token_calls": estimated_token_calls,
            "by_model": by_model,
            "by_role": by_role,
        }

    def timeline(self, *, session_id: str, limit: int = 2000) -> list[dict]:
        """The unified, time-ordered harness for one session.

        Merges every record type the ledger holds into one array of typed entries
        so the console can render "what happened, in order" without the frontend
        joining four lists. Deliberately reads only columns — the bodies are
        fetched per entry when a human expands one.
        """
        sid = (session_id or "").strip()
        if not sid:
            return []
        window = max(1, min(_as_int(limit, 2000), 5000))
        out: list[dict] = []
        with self._open() as conn:
            for r in conn.execute(
                f"SELECT {CALL_COLUMNS} FROM audit_llm_calls WHERE session_id = :sid "
                "ORDER BY ts, seq",
                {"sid": sid},
            ).fetchall():
                d = _decode(r, _CALL_JSON_FIELDS, _CALL_BOOL_FIELDS)
                out.append(
                    {
                        "t": d["ts"],
                        "kind": "llm",
                        "id": d["id"],
                        "role": d["role"],
                        "round": d["round"],
                        "attempt": d["attempt"],
                        "provider": d["provider"],
                        "model": d["model"],
                        "status": d["status"],
                        "ok": d["ok"],
                        "duration_ms": d["duration_ms"],
                        "tokens_total": d["tokens_total"],
                        "cost_usd": d["cost_usd"],
                        "tool_names": d["tool_names"],
                        "finish_reason": d["finish_reason"],
                        "error": d["error"],
                        "system_sha": d["system_sha"],
                        "prompt_id": d["prompt_id"],
                        "prompt_version": d["prompt_version"],
                        "body_truncated": d["body_truncated"],
                    }
                )
            for r in conn.execute(
                f"SELECT {DECISION_COLUMNS} FROM audit_decisions WHERE session_id = :sid "
                "ORDER BY ts, seq",
                {"sid": sid},
            ).fetchall():
                d = _decode(r, _DECISION_JSON_FIELDS, ())
                out.append(
                    {
                        "t": d["ts"],
                        "kind": "decision",
                        "id": d["id"],
                        "decision_kind": d["kind"],
                        "subject": d["subject"],
                        "side": d["side"],
                        "confidence": d["confidence"],
                        "sizing": d["sizing"],
                        "risk_score": d["risk_score"],
                        "reason": d["reason"],
                        "outcome": d["outcome"],
                    }
                )
            for r in conn.execute(
                f"SELECT {HTTP_COLUMNS} FROM audit_http WHERE session_id = :sid "
                "ORDER BY ts, seq",
                {"sid": sid},
            ).fetchall():
                d = _decode(r, _HTTP_JSON_FIELDS, _HTTP_BOOL_FIELDS)
                out.append(
                    {
                        "t": d["ts"],
                        "kind": "http",
                        "id": d["id"],
                        "provider": d["provider"],
                        "http_kind": d["kind"],
                        "method": d["method"],
                        "url": d["url"],
                        "status": d["status"],
                        "ok": d["ok"],
                        "duration_ms": d["duration_ms"],
                    }
                )
        out.sort(key=lambda e: (e.get("t") or 0, e.get("kind") or ""))
        return out[:window]

    # ---------------------------------------------------------------- purge --

    def purge(self, *, before: float, scope: str = "all") -> dict[str, int]:
        """Delete ledger rows older than ``before``; returns per-table counts.

        ``scope`` selects which tables: ``calls`` (LLM), ``http``, ``decisions``,
        ``exports``, or ``all`` (the default — a retention sweep should not leave
        the HTTP ledger behind by accident). Exports are never deleted from disk
        here — only their provenance row — so a purge can never destroy a file
        that was already handed to a human.
        """
        tables = {
            "calls": ("audit_llm_calls", "ts"),
            "http": ("audit_http", "ts"),
            "decisions": ("audit_decisions", "ts"),
            "exports": ("audit_exports", "ts"),
        }
        chosen = list(tables) if scope in ("all", "", None) else [scope]
        out: dict[str, int] = {}
        with self._open() as conn:
            for key in chosen:
                entry = tables.get(key)
                if entry is None:
                    continue
                table, column = entry
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE {column} < :before", {"before": before}
                )
                out[key] = cur.rowcount
        return out

    def vacuum(self) -> None:
        """Reclaim space after a large purge (best-effort)."""
        try:
            with self._open() as conn:
                conn.execute("VACUUM")
        except Exception as exc:  # noqa: BLE001
            log.debug("audit vacuum skipped: %s", exc)


def _percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile of an already-sorted list (0.0 when empty)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return round(ordered[idx], 1)


def _count_lines(path: Path) -> int:
    """Cheap line count for the mirror fold check (streamed, not read whole)."""
    try:
        with path.open("rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


# ------------------------------------------------------------- singleton -----

#: Serializes the mirror's fold-and-append. The fold used to count the whole file on
#: every write (O(n) per audit row) and rename it without a lock, so a second writer
#: could append into the file being renamed or lose it.
_MIRROR_LOCK = threading.Lock()
_MIRROR_LINES: dict[str, int] = {}

_store: AuditStore | None = None
_store_lock = threading.Lock()


def audit_store() -> AuditStore:
    """Process-wide ledger (explicit-path construction stays available for tests)."""
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = AuditStore()
    return _store


def current_store() -> AuditStore:
    """The ledger, read through the module global at **call** time.

    The distinction matters and has bitten twice. ``audit_store`` is re-exported by
    value from the package facade, so ``from app.audit import audit_store`` inside a
    module freezes a pointer to whichever function existed at import time — and a
    later patch (a test, a reconfiguration) is silently ignored, which shows up as
    an *empty read* rather than an error.

    Every module that needs the ledger should call this instead, or import the
    module (``from . import store as store_mod``) and call ``store_mod.audit_store()``.
    """
    return audit_store()


def reset_store() -> None:
    """Drop the singleton so the next call re-resolves the database (tests/env)."""
    global _store
    with _store_lock:
        _store = None


# A tiny helper the exporters and tests share: is this row's body worth showing?
def body_is_present(row: Mapping[str, Any]) -> bool:
    """True when a call row carries an actual captured body."""
    text = row.get("response_json") or row.get("request_json") or ""
    return bool(str(text).strip()) and str(text).strip() not in ("{}", "[]")


_PROMPT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def valid_prompt_id(template_id: str) -> bool:
    """Prompt ids are kebab/dotted lowercase (house filename convention)."""
    return bool(_PROMPT_ID_RE.match((template_id or "").strip()))
