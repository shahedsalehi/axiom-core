"""Central settings loader + startup config validation (secrets hygiene).

Single place that knows the ``AXIOM_*`` environment variables:

    - :class:`Settings` — small frozen dataclass snapshot of the env vars this
      app actually consumes at the edge (logging, CORS, API token, paths).
    - :func:`load_settings` — fresh snapshot straight from the environment
      (call sites that must observe mid-process env changes, e.g. the API
      token which tests and ops treat as request-time state).
    - :func:`get_settings` — cached accessor (module-level singleton) for
      startup-time consumers; :func:`reset_settings` clears the cache.
    - :meth:`Settings.validate` — pure diagnostics, levels ``warn``/``error``;
      :func:`run_startup_validation` logs them at boot and, when
      ``AXIOM_CONFIG_STRICT=1``, raises RuntimeError on any error-level
      diagnostic (opt-in fail-fast).

Secrets hygiene: raw secret values never leave this module — logging paths
use :func:`mask_secret` (``***<last4>`` or ``<unset>``) only.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field

Diagnostic = tuple[str, str, str]  # (level, field, message); level: "warn" | "error"

ENV_API_TOKEN = "AXIOM_API_TOKEN"
ENV_CORS_ORIGINS = "AXIOM_CORS_ORIGINS"
ENV_LOG_JSON = "AXIOM_LOG_JSON"
ENV_HOST = "AXIOM_HOST"
ENV_DB_PATH = "AXIOM_DB_PATH"
ENV_DATABASE_URL = "AXIOM_DATABASE_URL"
ENV_EVENT_LOG = "AXIOM_EVENT_LOG"
ENV_CONFIG_STRICT = "AXIOM_CONFIG_STRICT"
ENV_AUTH_ENABLED = "AXIOM_AUTH_ENABLED"
ENV_TEACH_ENABLED = "AXIOM_TEACH_ENABLED"
ENV_EVIDENCE_ENABLED = "AXIOM_EVIDENCE_ENABLED"
ENV_SESSION_TTL_MIN = "AXIOM_SESSION_TTL_MIN"
ENV_AUTH_MAX_FAILURES = "AXIOM_AUTH_MAX_FAILURES"
ENV_AUTH_FAILURE_WINDOW_MIN = "AXIOM_AUTH_FAILURE_WINDOW_MIN"
ENV_AUTH_LOCKOUT_MIN = "AXIOM_AUTH_LOCKOUT_MIN"
ENV_PRIORS_ENABLED = "AXIOM_PRIORS_ENABLED"
ENV_VERIFY_ENABLED = "AXIOM_VERIFY_ENABLED"
ENV_VERIFY_HOUR = "AXIOM_VERIFY_HOUR"
ENV_VERIFY_WEBHOOK_URL = "AXIOM_VERIFY_WEBHOOK_URL"
ENV_VERIFY_GROUNDED_THRESHOLD = "AXIOM_VERIFY_GROUNDED_THRESHOLD"
# ENV_TEACH_ENABLED is already defined above (it arrived with the teach lane);
# only P0-2's boost flag is new here.
ENV_RAG_TEACH_BOOST = "AXIOM_RAG_TEACH_BOOST"
ENV_DAG_ENABLED = "AXIOM_DAG_ENABLED"
ENV_RAG_MODE = "AXIOM_RAG_MODE"
ENV_RAG_EMBEDDING = "AXIOM_RAG_EMBEDDING"
ENV_RERANK_ENABLED = "AXIOM_RERANK_ENABLED"

# --- Audit & tracing (feature #91/#92) -------------------------------------
# The audit ledger records every LLM call and every outbound API call. It is ON
# by default (research that cannot be audited cannot be published), with a kill
# switch for constrained deployments and the test suite.
ENV_AUDIT_ENABLED = "AXIOM_AUDIT_ENABLED"
ENV_AUDIT_DB = "AXIOM_AUDIT_DB"
ENV_AUDIT_STORE_BODIES = "AXIOM_AUDIT_STORE_BODIES"
ENV_AUDIT_MAX_BODY = "AXIOM_AUDIT_MAX_BODY"
ENV_AUDIT_RAW_MIRROR = "AXIOM_AUDIT_RAW_MIRROR"
ENV_AUDIT_RAW_FOLD = "AXIOM_AUDIT_RAW_FOLD"
ENV_AUDIT_RETAIN_DAYS = "AXIOM_AUDIT_RETAIN_DAYS"
ENV_REPLAY_MODE = "AXIOM_REPLAY_MODE"

DEFAULT_SESSION_TTL_MIN = 720
DEFAULT_AUTH_MAX_FAILURES = 5
DEFAULT_AUTH_FAILURE_WINDOW_MIN = 15
DEFAULT_AUTH_LOCKOUT_MIN = 15
DEFAULT_VERIFY_HOUR = 3
DEFAULT_VERIFY_GROUNDED_THRESHOLD = 0.85

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

# Hosts whose bind is loopback-only; anything else (including 0.0.0.0 / empty,
# the tools/restart-servers.ps1 convention) is treated as externally reachable.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


#: Valid AXIOM_RAG_MODE values (P1-3 hybrid RAG).
RAG_MODES = ("auto", "trigram", "hybrid")

#: Valid AXIOM_RAG_EMBEDDING values (P1-3 hybrid RAG).
RAG_EMBEDDINGS = ("local", "openai", "off")

DEFAULT_RAG_MODE = "auto"
DEFAULT_RAG_EMBEDDING = "local"

# --- Audit defaults ---------------------------------------------------------
DEFAULT_AUDIT_MAX_BODY = 262144  # 256 KB per side (request / response)
DEFAULT_AUDIT_RAW_FOLD = 2000  # JSONL lines per segment before rotating

#: Valid AXIOM_REPLAY_MODE values (audit plan recommendation #4). The audit
#: ledger is the authoritative conversation; `replay` is the legacy in-document
#: copy. ``standard`` keeps today's behaviour, ``full`` stops truncating, ``off``
#: stops writing it at all (the runner then relies on the ledger).
REPLAY_MODES = ("full", "standard", "off")
DEFAULT_REPLAY_MODE = "standard"


def parse_replay_mode(raw: str | None) -> str:
    """Normalize AXIOM_REPLAY_MODE; ``standard`` when unset/blank/unknown."""
    v = (raw or "").strip().lower()
    return v if v in REPLAY_MODES else DEFAULT_REPLAY_MODE


def parse_rag_mode(raw: str | None) -> str:
    """Normalize AXIOM_RAG_MODE; ``auto`` when unset/blank/unknown."""
    v = (raw or "").strip().lower()
    return v if v in RAG_MODES else DEFAULT_RAG_MODE


def parse_rag_embedding(raw: str | None) -> str:
    """Normalize AXIOM_RAG_EMBEDDING; ``local`` when unset/blank/unknown."""
    v = (raw or "").strip().lower()
    return v if v in RAG_EMBEDDINGS else DEFAULT_RAG_EMBEDDING


def parse_csv_origins(raw: str | None) -> list[str]:
    """Split a comma-separated origin list; strip whitespace, drop empties."""
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def parse_boolish(raw: str | None) -> bool | None:
    """Parse a boolean-ish env value; None when unrecognized/blank."""
    v = (raw or "").strip().lower()
    if v in _TRUE_VALUES:
        return True
    if v in _FALSE_VALUES:
        return False
    return None


def mask_secret(v: str | None) -> str:
    """Masked summary safe for logs: ``***`` + last 4 chars, or ``<unset>``."""
    s = (v or "").strip()
    if not s:
        return "<unset>"
    return "***" + s[-4:]


def describe_db_target(url: str, path: str) -> str:
    """Log-safe database target description (never includes credentials)."""
    if url:
        scheme = url.partition("://")[0].strip().lower() if "://" in url else "sqlite"
        return f"{scheme} (from {ENV_DATABASE_URL})"
    if path:
        return f"{path} (from {ENV_DB_PATH})"
    return "default (data_cache/axiom.db)"


def parse_int_or(raw: str | None, default: int) -> int:
    """Parse an int env value; ``default`` when unset/blank/malformed."""
    try:
        return int((raw or "").strip())
    except (TypeError, ValueError):
        return default


def parse_positive_int_or(raw: str | None, default: int) -> int:
    """Parse an int env value; ``default`` when unset/blank/malformed/non-positive.

    Fail-safe flavor used by the brute-force guard knobs: a zero or negative
    threshold/window/lockout would weaken (or invert) the guard, so the
    default wins and :meth:`Settings.validate` surfaces a diagnostic.
    """
    v = parse_int_or(raw, default)
    return v if v > 0 else default


def parse_float_or(raw: str | None, default: float) -> float:
    """Parse a float env value; ``default`` when unset/blank/malformed."""
    try:
        return float((raw or "").strip())
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of the AXIOM_* environment (see :func:`load`)."""

    api_token: str = ""
    cors_origins_extra: list[str] = field(default_factory=list)
    log_json: bool = False
    host: str = ""
    db_path: str = ""
    database_url: str = ""
    event_log: str = ""
    config_strict: bool = False
    auth_enabled: bool = True
    teach_enabled: bool = True
    evidence_enabled: bool = False
    session_ttl_min: int = DEFAULT_SESSION_TTL_MIN
    auth_max_failures: int = DEFAULT_AUTH_MAX_FAILURES
    auth_failure_window_min: int = DEFAULT_AUTH_FAILURE_WINDOW_MIN
    auth_lockout_min: int = DEFAULT_AUTH_LOCKOUT_MIN
    priors_enabled: bool = False
    verify_enabled: bool = False
    verify_hour: int = DEFAULT_VERIFY_HOUR
    verify_webhook_url: str = ""
    verify_grounded_threshold: float = DEFAULT_VERIFY_GROUNDED_THRESHOLD
    # teach_enabled already exists (teach lane); P0-2 adds the retrieval boost.
    rag_teach_boost: bool = True
    dag_enabled: bool = False
    rag_mode: str = DEFAULT_RAG_MODE
    rag_embedding: str = DEFAULT_RAG_EMBEDDING
    rerank_enabled: bool = False
    # --- Audit & tracing (feature #91/#92) ---
    audit_enabled: bool = True
    audit_db: str = ""
    audit_store_bodies: bool = True
    audit_max_body: int = DEFAULT_AUDIT_MAX_BODY
    audit_raw_mirror: bool = True
    audit_raw_fold: int = DEFAULT_AUDIT_RAW_FOLD
    audit_retain_days: int = 0  # 0 = keep forever
    replay_mode: str = DEFAULT_REPLAY_MODE

    @classmethod
    def load(cls) -> Settings:
        """Fresh read from the process environment."""
        return cls(
            api_token=(os.getenv(ENV_API_TOKEN) or "").strip(),
            cors_origins_extra=parse_csv_origins(os.getenv(ENV_CORS_ORIGINS)),
            log_json=os.getenv(ENV_LOG_JSON) == "1",
            host=(os.getenv(ENV_HOST) or "").strip(),
            db_path=os.environ.get(ENV_DB_PATH) or "",
            database_url=(os.getenv(ENV_DATABASE_URL) or "").strip(),
            event_log=os.environ.get(ENV_EVENT_LOG) or "",
            config_strict=parse_boolish(os.getenv(ENV_CONFIG_STRICT)) is True,
            auth_enabled=parse_boolish(os.getenv(ENV_AUTH_ENABLED)) is not False,
            teach_enabled=parse_boolish(os.getenv(ENV_TEACH_ENABLED)) is not False,
            evidence_enabled=parse_boolish(os.getenv(ENV_EVIDENCE_ENABLED)) is True,
            session_ttl_min=parse_int_or(
                os.getenv(ENV_SESSION_TTL_MIN), DEFAULT_SESSION_TTL_MIN
            ),
            auth_max_failures=parse_positive_int_or(
                os.getenv(ENV_AUTH_MAX_FAILURES), DEFAULT_AUTH_MAX_FAILURES
            ),
            auth_failure_window_min=parse_positive_int_or(
                os.getenv(ENV_AUTH_FAILURE_WINDOW_MIN), DEFAULT_AUTH_FAILURE_WINDOW_MIN
            ),
            auth_lockout_min=parse_positive_int_or(
                os.getenv(ENV_AUTH_LOCKOUT_MIN), DEFAULT_AUTH_LOCKOUT_MIN
            ),
            priors_enabled=parse_boolish(os.getenv(ENV_PRIORS_ENABLED)) is True,
            verify_enabled=parse_boolish(os.getenv(ENV_VERIFY_ENABLED)) is True,
            verify_hour=parse_int_or(
                os.getenv(ENV_VERIFY_HOUR), DEFAULT_VERIFY_HOUR
            ),
            verify_webhook_url=(os.getenv(ENV_VERIFY_WEBHOOK_URL) or "").strip(),
            verify_grounded_threshold=parse_float_or(
                os.getenv(ENV_VERIFY_GROUNDED_THRESHOLD),
                DEFAULT_VERIFY_GROUNDED_THRESHOLD,
            ),
            # teach_enabled is parsed above already; this is P0-2's addition.
            rag_teach_boost=parse_boolish(os.getenv(ENV_RAG_TEACH_BOOST)) is not False,
            dag_enabled=parse_boolish(os.getenv(ENV_DAG_ENABLED)) is True,
            rag_mode=parse_rag_mode(os.getenv(ENV_RAG_MODE)),
            rag_embedding=parse_rag_embedding(os.getenv(ENV_RAG_EMBEDDING)),
            rerank_enabled=parse_boolish(os.getenv(ENV_RERANK_ENABLED)) is True,
            # Audit is ON by default: `is not False` keeps an unset var enabled
            # while an explicit 0 disables it (same shape as auth_enabled).
            audit_enabled=parse_boolish(os.getenv(ENV_AUDIT_ENABLED)) is not False,
            audit_db=(os.getenv(ENV_AUDIT_DB) or "").strip(),
            audit_store_bodies=parse_boolish(os.getenv(ENV_AUDIT_STORE_BODIES)) is not False,
            audit_max_body=parse_positive_int_or(
                os.getenv(ENV_AUDIT_MAX_BODY), DEFAULT_AUDIT_MAX_BODY
            ),
            audit_raw_mirror=parse_boolish(os.getenv(ENV_AUDIT_RAW_MIRROR)) is not False,
            audit_raw_fold=parse_positive_int_or(
                os.getenv(ENV_AUDIT_RAW_FOLD), DEFAULT_AUDIT_RAW_FOLD
            ),
            audit_retain_days=parse_int_or(os.getenv(ENV_AUDIT_RETAIN_DAYS), 0),
            replay_mode=parse_replay_mode(os.getenv(ENV_REPLAY_MODE)),
        )

    def expects_non_loopback_bind(self) -> bool:
        """True unless AXIOM_HOST explicitly pins us to a loopback address.

        Empty/unset means "assume non-loopback" per the restart-servers
        convention (uvicorn binds 0.0.0.0).
        """
        return self.host.strip().lower() not in _LOOPBACK_HOSTS

    def normalized_origins(self) -> list[str]:
        """Extra origins case-normalized for duplicate detection."""
        return [o.lower() for o in self.cors_origins_extra]

    def validate(self, base_origins: Sequence[str] | None = None) -> list[Diagnostic]:
        """Pure config diagnostics; default policy is log-only upstream."""
        diags: list[Diagnostic] = []

        # Missing API token while expected to serve non-loopback traffic.
        if not self.api_token and self.expects_non_loopback_bind():
            diags.append(
                (
                    "warn",
                    ENV_API_TOKEN,
                    "blank while a non-loopback bind is expected "
                    f"(host={self.host or '<unset>'}); CORS shared-secret bypass is "
                    f"disabled (api_token={mask_secret(self.api_token)})",
                )
            )

        # Two database locations configured at once: AXIOM_DATABASE_URL wins, so
        # the legacy path would be silently ignored.
        if self.database_url and self.db_path:
            diags.append(
                (
                    "warn",
                    ENV_DATABASE_URL,
                    f"set together with {ENV_DB_PATH}; {ENV_DATABASE_URL} wins and "
                    f"{ENV_DB_PATH} is ignored",
                )
            )

        # A URL naming a backend this build does not implement should fail at
        # boot, not on the first query.
        if "://" in self.database_url:
            scheme = self.database_url.partition("://")[0].strip().lower()
            if scheme != "sqlite":
                diags.append(
                    (
                        "error",
                        ENV_DATABASE_URL,
                        f"backend {scheme!r} is not implemented; this build ships sqlite only",
                    )
                )

        # Malformed extra origins are hard errors: they can never match a real
        # Origin header, so they are almost certainly typos.
        for origin in self.cors_origins_extra:
            if not (origin.startswith("http://") or origin.startswith("https://")):
                diags.append(
                    (
                        "error",
                        ENV_CORS_ORIGINS,
                        f"entry {origin!r} does not start with http:// or https://",
                    )
                )

        # Unknown boolean-ish values (typos like "yea") silently mean off today;
        # surface them so intent isn't lost.
        for env_name in (
            ENV_LOG_JSON,
            ENV_CONFIG_STRICT,
            ENV_AUTH_ENABLED,
            ENV_TEACH_ENABLED,
            ENV_EVIDENCE_ENABLED,
            ENV_PRIORS_ENABLED,
            ENV_RAG_TEACH_BOOST,
            ENV_DAG_ENABLED,
            ENV_RERANK_ENABLED,
            ENV_AUDIT_ENABLED,
            ENV_AUDIT_STORE_BODIES,
            ENV_AUDIT_RAW_MIRROR,
        ):
            raw = (os.getenv(env_name) or "").strip()
            if raw and parse_boolish(raw) is None:
                diags.append(
                    (
                        "warn",
                        env_name,
                        f"unrecognized boolean value {raw!r} "
                        "(expected one of 1/0/true/false/yes/no/on/off)",
                    )
                )

        # Session TTL: malformed values silently fall back to the default and a
        # non-positive TTL expires sessions immediately — both worth surfacing.
        raw_ttl = (os.getenv(ENV_SESSION_TTL_MIN) or "").strip()
        if raw_ttl:
            try:
                ttl_val = int(raw_ttl)
            except ValueError:
                diags.append(
                    (
                        "warn",
                        ENV_SESSION_TTL_MIN,
                        f"non-integer value {raw_ttl!r}; using default "
                        f"{DEFAULT_SESSION_TTL_MIN}",
                    )
                )
            else:
                if ttl_val <= 0:
                    diags.append(
                        (
                            "warn",
                            ENV_SESSION_TTL_MIN,
                            f"non-positive TTL {ttl_val}; sessions expire immediately",
                        )
                    )

        # Brute-force guard knobs: malformed and non-positive values silently
        # fall back to the default (parse_positive_int_or); surface both so
        # intent isn't lost — a zero/negative threshold or window would weaken
        # or invert the guard.
        for env_name, default_val in (
            (ENV_AUTH_MAX_FAILURES, DEFAULT_AUTH_MAX_FAILURES),
            (ENV_AUTH_FAILURE_WINDOW_MIN, DEFAULT_AUTH_FAILURE_WINDOW_MIN),
            (ENV_AUTH_LOCKOUT_MIN, DEFAULT_AUTH_LOCKOUT_MIN),
        ):
            raw_guard = (os.getenv(env_name) or "").strip()
            if not raw_guard:
                continue
            try:
                guard_val = int(raw_guard)
            except ValueError:
                diags.append(
                    (
                        "warn",
                        env_name,
                        f"non-integer value {raw_guard!r}; using default "
                        f"{default_val}",
                    )
                )
            else:
                if guard_val <= 0:
                    diags.append(
                        (
                            "warn",
                            env_name,
                            f"non-positive value {guard_val}; using default "
                            f"{default_val}",
                        )
                    )

        # Nightly verifier daemon (P0-3): hour must be 0-23, threshold 0-1.
        # Out-of-range values fall back at read time is NOT applied here (the
        # verifier clamps); surface a diagnostic so typos aren't silent.
        raw_hour = (os.getenv(ENV_VERIFY_HOUR) or "").strip()
        if raw_hour:
            try:
                hour_val = int(raw_hour)
            except ValueError:
                diags.append(
                    (
                        "warn",
                        ENV_VERIFY_HOUR,
                        f"non-integer value {raw_hour!r}; using default "
                        f"{DEFAULT_VERIFY_HOUR}",
                    )
                )
            else:
                if not 0 <= hour_val <= 23:
                    diags.append(
                        (
                            "warn",
                            ENV_VERIFY_HOUR,
                            f"out-of-range hour {hour_val}; expected 0-23",
                        )
                    )
        raw_thr = (os.getenv(ENV_VERIFY_GROUNDED_THRESHOLD) or "").strip()
        if raw_thr:
            try:
                thr_val = float(raw_thr)
            except ValueError:
                diags.append(
                    (
                        "warn",
                        ENV_VERIFY_GROUNDED_THRESHOLD,
                        f"non-numeric value {raw_thr!r}; using default "
                        f"{DEFAULT_VERIFY_GROUNDED_THRESHOLD}",
                    )
                )
            else:
                if not 0.0 <= thr_val <= 1.0:
                    diags.append(
                        (
                            "warn",
                            ENV_VERIFY_GROUNDED_THRESHOLD,
                            f"out-of-range threshold {thr_val}; expected 0-1",
                        )
                    )

        # Unknown RAG tier values silently fall back to the defaults
        # (parse_rag_mode/parse_rag_embedding); surface them so intent isn't lost.
        raw_mode = (os.getenv(ENV_RAG_MODE) or "").strip()
        if raw_mode and raw_mode.lower() not in RAG_MODES:
            diags.append(
                (
                    "warn",
                    ENV_RAG_MODE,
                    f"unrecognized value {raw_mode!r} "
                    "(expected one of auto/trigram/hybrid); using auto",
                )
            )
        raw_emb = (os.getenv(ENV_RAG_EMBEDDING) or "").strip()
        if raw_emb and raw_emb.lower() not in RAG_EMBEDDINGS:
            diags.append(
                (
                    "warn",
                    ENV_RAG_EMBEDDING,
                    f"unrecognized value {raw_emb!r} "
                    "(expected one of local/openai/off); using local",
                )
            )

        # Audit knobs. A negative retention is nonsense (it would purge
        # everything), and an unknown replay mode silently means `standard` —
        # both are surfaced so intent isn't lost.
        raw_retain = (os.getenv(ENV_AUDIT_RETAIN_DAYS) or "").strip()
        if raw_retain:
            try:
                retain_val = int(raw_retain)
            except ValueError:
                diags.append(
                    (
                        "warn",
                        ENV_AUDIT_RETAIN_DAYS,
                        f"non-integer value {raw_retain!r}; audit rows are kept forever",
                    )
                )
            else:
                if retain_val < 0:
                    diags.append(
                        (
                            "warn",
                            ENV_AUDIT_RETAIN_DAYS,
                            f"negative value {retain_val}; treated as 0 (keep forever)",
                        )
                    )
        raw_replay = (os.getenv(ENV_REPLAY_MODE) or "").strip()
        if raw_replay and raw_replay.lower() not in REPLAY_MODES:
            diags.append(
                (
                    "warn",
                    ENV_REPLAY_MODE,
                    f"unrecognized value {raw_replay!r} "
                    "(expected one of full/standard/off); using standard",
                )
            )
        # An audit body cap of 0 would mean "store every body in full", which is
        # almost certainly not what a typo intended; the positive-int parser
        # already falls back, so just say so.
        raw_max_body = (os.getenv(ENV_AUDIT_MAX_BODY) or "").strip()
        if raw_max_body:
            try:
                body_val = int(raw_max_body)
            except ValueError:
                diags.append(
                    (
                        "warn",
                        ENV_AUDIT_MAX_BODY,
                        f"non-integer value {raw_max_body!r}; using default "
                        f"{DEFAULT_AUDIT_MAX_BODY}",
                    )
                )
            else:
                if body_val <= 0:
                    diags.append(
                        (
                            "warn",
                            ENV_AUDIT_MAX_BODY,
                            f"non-positive value {body_val}; using default "
                            f"{DEFAULT_AUDIT_MAX_BODY}",
                        )
                    )

        # Duplicate origins after normalization (within extras or already
        # covered by the built-in allowlist) — harmless but noisy config.
        seen: set[str] = {o.lower() for o in (base_origins or ())}
        for origin in self.normalized_origins():
            if origin in seen:
                diags.append(
                    (
                        "warn",
                        ENV_CORS_ORIGINS,
                        f"duplicate origin after normalization: {origin}",
                    )
                )
            seen.add(origin)

        return diags


_lock = threading.Lock()
_cache: Settings | None = None


def get_settings() -> Settings:
    """Cached settings snapshot (first load wins until reset_settings())."""
    global _cache
    if _cache is None:
        with _lock:
            if _cache is None:
                _cache = Settings.load()
    return _cache


def reset_settings() -> None:
    """Drop the cache so the next get_settings() re-reads the environment."""
    global _cache
    with _lock:
        _cache = None


# Explicit alias for call sites that must observe live env changes
# (request-time secrets such as the API token).
load_settings = Settings.load


def run_startup_validation(
    logger: logging.Logger | None = None,
    *,
    base_origins: Sequence[str] | None = None,
    settings: Settings | None = None,
) -> list[Diagnostic]:
    """Validate startup config: log every diagnostic; raise under strict mode.

    Default behavior is log-only. When ``AXIOM_CONFIG_STRICT=1`` any
    error-level diagnostic raises RuntimeError (opt-in fail-fast).
    """
    lg = logger or logging.getLogger("axiom")
    cfg = settings if settings is not None else get_settings()
    diags = cfg.validate(base_origins=base_origins)
    lg.info(
        "config summary: api_token=%s cors_origins_extra=%d log_json=%s host=%s strict=%s "
        "auth=%s evidence=%s priors_enabled=%s session_ttl_min=%d auth_max_failures=%d "
        "auth_failure_window_min=%d auth_lockout_min=%d verify_enabled=%s verify_hour=%d "
        "verify_threshold=%s teach=%s rag_teach_boost=%s dag=%s "
        "rag_mode=%s rag_embedding=%s rerank=%s "
        "audit=%s audit_bodies=%s audit_max_body=%d audit_mirror=%s audit_retain_days=%d "
        "replay_mode=%s database=%s",
        mask_secret(cfg.api_token),
        len(cfg.cors_origins_extra),
        cfg.log_json,
        cfg.host or "<unset>",
        cfg.config_strict,
        cfg.auth_enabled,
        cfg.evidence_enabled,
        cfg.priors_enabled,
        cfg.session_ttl_min,
        cfg.auth_max_failures,
        cfg.auth_failure_window_min,
        cfg.auth_lockout_min,
        cfg.verify_enabled,
        cfg.verify_hour,
        cfg.verify_grounded_threshold,
        cfg.teach_enabled,
        cfg.rag_teach_boost,
        cfg.dag_enabled,
        cfg.rag_mode,
        cfg.rag_embedding,
        cfg.rerank_enabled,
        cfg.audit_enabled,
        cfg.audit_store_bodies,
        cfg.audit_max_body,
        cfg.audit_raw_mirror,
        cfg.audit_retain_days,
        cfg.replay_mode,
        describe_db_target(cfg.database_url, cfg.db_path),
    )
    for level, field_name, message in diags:
        line = f"config {field_name}: {message}"
        if level == "error":
            lg.error(line)
        else:
            lg.warning(line)
    errors = [d for d in diags if d[0] == "error"]
    if errors and cfg.config_strict:
        raise RuntimeError(
            "startup config validation failed (AXIOM_CONFIG_STRICT=1): "
            + "; ".join(f"{name}: {msg}" for _, name, msg in errors)
        )
    return diags
