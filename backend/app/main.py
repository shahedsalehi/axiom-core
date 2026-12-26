"""FastAPI application exposing the Axiom Trading backtest platform."""

from __future__ import annotations

import json
import logging
import os
import platform as _platform
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date
from typing import TYPE_CHECKING

import pandas as pd

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse as StarletteJSONResponse

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from .data.alpaca import AlpacaClient as AlpacaClient

from . import analytics, universe
from .core import analytics_db
from .core.accounts import (
    COOKIE_NAME,
    MIN_PASSWORD_LENGTH,
    ROLE_ADMIN,
    ROLE_MEMBER,
    SESSIONS,
    USERS,
    VALID_ROLES,
    is_admin,
    session_ttl_seconds,
)
from .core.config import get_settings, load_settings, run_startup_validation
from .core.login_guard import LOGIN_GUARD
from .core.logbuffer import install_if_enabled as install_log_ring
from .core.middleware import (
    REQUEST_ID_HEADER,
    AuthMiddleware,
    RequestIdMiddleware,
    current_request_id,
    error_payload,
)
from .backup import router as backup_router
from .search import router as search_router
from .exportapi import router as export_router
from .syshealth import router as syshealth_router
from .digest import router as digest_router
from .modules.crypto import router as crypto_router
from .core.modules import ModuleRegistry
from .core.origins import local_origins
from .modules.agent.module import register as register_agent_module
from .modules.alpaca.module import register as register_alpaca_module
from .modules.plans.module import register as register_plans_module
from .modules.library.module import register as register_library_module
from .modules.options.module import register as register_options_module
from .modules.audit.module import register as register_audit_module
from .modules.prompts.module import register as register_prompts_module
from .modules.backtests.module import register as register_backtests_module
from .modules.plugins.module import register as register_plugins_module
from .modules.watchlists.module import register as register_watchlists_module
from .modules.portfolio.module import register as register_portfolio_module
from .modules.execution.module import register as register_execution_module
from .modules.notify.module import register as register_notify_module
from .modules.econ.module import register as register_econ_module
from .modules.skills.module import register as register_skills_module
from .modules.jobs.module import register as register_jobs_module
from .agent.config import AgentConfig
from .engine.engine import (
    BacktestConfig as BacktestConfig,
    run_backtest as run_backtest,
)
from .agent.runner import run_agent
from .jobs.scheduler import JobScheduler
from .agent.store import SessionStore
from .data import market_hours
from .data.fetcher import DataFetcher, HealthCheck, fetch_intraday, get_profile, get_quotes, quote_cache_stats
from .data.local_cache import LocalCache, to_intraday_records, to_records
from .engine import strategies
from .engine.portfolio import PortfolioConfig, run_portfolio
from .engine.runstore import RunStore
from .engine.screener import build_diversified_basket
# `app.main` doubles as the facade the routers under `app/modules/*` import from
# (they do `from ...main import get_data, strategylib, ...`). A name this file only
# re-exports is written in the PEP 484 `X as X` form so ruff treats it as an
# intentional re-export rather than an unused import — removing it breaks those
# routers at import time, which a bare `ruff check --fix` will happily do.
from .engine.strategylib import (
    PRESETS as PRESETS,
    StrategyLibrary,
    compare_entries as compare_entries,
)
from .schemas import (
    BasketRequest,
    CorrelationRequest,
    CreateUserRequest,
    DownloadRequest,
    LoginRequest,
    PasswordChangeRequest,
    PortfolioConstructionRequest,
    PortfolioRequest,
    ResetPasswordRequest,
    RunSaveRequest,
    StrategySaveRequest,
    UpdateUserRequest,
)

# T4.3 observability: structured JSON logging behind AXIOM_LOG_JSON=1
# (env read centralized in app.core.config)
if get_settings().log_json:
    class _JsonFormatter(logging.Formatter):
        def format(self, record: logging.LogRecord) -> str:  # noqa: A003
            import datetime as _dt
            import json as _json

            payload = {
                "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "msg": record.getMessage(),
            }
            if record.exc_info and record.exc_info[0]:
                payload["exc_info"] = self.formatException(record.exc_info)
            return _json.dumps(payload, ensure_ascii=False)

    _h = logging.StreamHandler()
    _h.setFormatter(_JsonFormatter())
    _root = logging.getLogger()
    _root.handlers.clear()
    _root.addHandler(_h)
    _root.setLevel(logging.INFO)
else:
    logging.basicConfig(level=logging.INFO)
log = logging.getLogger("axiom")

# The in-process log ring (P0): bounded, redacted, and readable at
# GET /api/system/logs. Installed after the handlers above so a background job's
# traceback is still there tomorrow; AXIOM_LOG_RING=0 skips it entirely.
install_log_ring()

# T4.3 observability state
_START_TIME = time.time()
_request_counts: dict[tuple[str, str], int] = {}
_counts_lock = threading.Lock()


def _bucket_path(path: str) -> str:
    """Bucket to first 2 /api segments to bound label cardinality."""
    p = path.split("?", 1)[0].split("#", 1)[0]
    if not p.startswith("/api"):
        # non-api: bucket to first segment
        segs = [s for s in p.strip("/").split("/") if s]
        return "/" + segs[0] if segs else "/"
    parts = p.strip("/").split("/")
    # parts[0] == "api"
    if len(parts) >= 2:
        return f"/{parts[0]}/{parts[1]}"
    return f"/{parts[0]}"


APP_VERSION = "1.1.0"

app = FastAPI(title="Axiom Trading Desk", version=APP_VERSION)


@app.middleware("http")
async def _metrics_middleware(request, call_next):
    try:
        response = await call_next(request)
    except Exception:
        raise
    finally:
        try:
            bucket = _bucket_path(request.url.path)
            key = (request.method, bucket)
            with _counts_lock:
                _request_counts[key] = _request_counts.get(key, 0) + 1
        except Exception:  # noqa: BLE001
            pass
    return response

app.include_router(backup_router)
app.include_router(search_router)
app.include_router(export_router)
app.include_router(syshealth_router)
app.include_router(digest_router)
# P5-4: the "Lab" surface can be switched off for a lean install. Disabling a module removes
# its routes; the code stays (surface parity) and the flag is a deployment choice, not a fork.
#   AXIOM_DISABLED_MODULES=crypto,econ,backtests,plugins,library,options
_DISABLEABLE_MODULES = (
    "crypto",
    "econ",
    "backtests",
    "plugins",
    "library",
    "options",
    "portfolio",
    "execution",
    "alpaca",
    "notify",
    "watchlists",
    "experimental",
    "desk_legacy",
)


def _module_enabled(name: str) -> bool:
    """False when the module is named in AXIOM_DISABLED_MODULES (core modules are never off)."""
    if name not in _DISABLEABLE_MODULES:
        return True
    raw = os.environ.get("AXIOM_DISABLED_MODULES", "")
    disabled = {part.strip().lower() for part in raw.split(",") if part.strip()}
    return name.lower() not in disabled


if _module_enabled("crypto"):  # P5-4
    app.include_router(crypto_router.router)

if _module_enabled("experimental"):
    from .modules.experimental.router import (
        api_explain_detail as api_explain_detail,
        api_explain_list as api_explain_list,
        api_strategy_parse as api_strategy_parse,
        api_strategy_run as api_strategy_run,
        api_surveillance as api_surveillance,
        api_unusual as api_unusual,
        router as _experimental_router,
    )

    app.include_router(_experimental_router)

if _module_enabled("desk_legacy"):
    from .modules.desk_legacy.router import (
        _alpaca_client as _alpaca_client,
        _alpaca_errors as _alpaca_errors,
        _ideas_from_source as _ideas_from_source,
        _tca_bars_for_symbol as _tca_bars_for_symbol,
        api_blotter_plan_vs_execution as api_blotter_plan_vs_execution,
        api_coach_report as api_coach_report,
        api_events as api_events,
        api_grading_overview as api_grading_overview,
        api_grading_plan as api_grading_plan,
        api_risk_correlation as api_risk_correlation,
        api_risk_precheck as api_risk_precheck,
        api_risk_stressbook as api_risk_stressbook,
        api_risk_stressbook_custom as api_risk_stressbook_custom,
        api_scores as api_scores,
        api_tca_orders as api_tca_orders,
        api_tca_overview as api_tca_overview,
        router as _desk_legacy_router,
    )

    app.include_router(_desk_legacy_router)


# Wave W1-B: module registry pilot — each backend module registers its
# manifest + APIRouter here (see app/core/modules.py for the pattern).
_module_registry = ModuleRegistry()
register_watchlists_module(_module_registry)
register_portfolio_module(_module_registry)
register_execution_module(_module_registry)
register_notify_module(_module_registry)
register_econ_module(_module_registry)
register_backtests_module(_module_registry)
register_plugins_module(_module_registry)
register_agent_module(_module_registry)
register_alpaca_module(_module_registry)
register_plans_module(_module_registry)
register_library_module(_module_registry)
register_options_module(_module_registry)
# Audit & tracing (features #91/#92/#94): the read surface over the ledger.
register_audit_module(_module_registry)
# Prompt registry (feature #93): see/edit/version every prompt the app sends.
register_prompts_module(_module_registry)
# Skill library (P1): SKILL.md procedures, versions and preflight.
register_skills_module(_module_registry)
# Jobs (P2): the scheduler's public surface.
register_jobs_module(_module_registry)
for _module_name in (
    "watchlists",
    "portfolio",
    "execution",
    "notify",
    "backtests",
    "plugins",
    "agent",
    "alpaca",
    "plans",
    "library",
    "options",
    "audit",
    "prompts",
    "skills",
    "jobs",
    "econ",
):
    if _module_enabled(_module_name):
        app.include_router(_module_registry.router(_module_name))

# Wave W3-G: wire the extension SDK — dynamic router proxy + load plugins at startup.
try:
    from .ext.router_proxy import router as _ext_proxy_router

    app.include_router(_ext_proxy_router)
except Exception:  # noqa: BLE001
    log.exception("Extension router proxy mount failed; /api/ext/* unavailable")

# Guarded: a broken plugin is logged and skipped, never blocks boot.
try:
    from .ext.loader import load_all as _ext_load_all

    _ext_load_all()
except Exception:  # noqa: BLE001
    log.exception("Extension plugin bootstrap failed; starting without plugins")

# --- CORS lockdown: allowlist + optional shared-secret bypass ---
#
# The allowlist is COMPUTED from this machine's own names and addresses (see
# app/core/origins.py), not hardcoded. The hand-written list it replaced named a LAN IP that
# had since changed, so a phone on the same Wi-Fi was refused at login with
# `403 Origin not allowed` and no explanation.
#
# Local addresses only: a cross-origin request from another machine's IP or domain is still
# refused, which is what stops both an unrelated page and DNS rebinding. `AXIOM_CORS_ORIGINS`
# adds a reverse-proxy domain or tunnel when one is used.
def _allowed_origins() -> list[str]:
    """Computed allowlist: this machine's own names/addresses + AXIOM_CORS_ORIGINS.

    Recomputed through the 60 s cache rather than read from the import-time snapshot, so a
    DHCP lease change does not require a restart to let the phone back in.
    """
    return local_origins(extra=load_settings().cors_origins_extra)


_BASE_CORS_ORIGINS: list[str] = _allowed_origins()


def _api_token() -> str:
    # Fresh snapshot by design — the shared-secret bypass token is read at
    # request time so ops can rotate it without a restart (see test_cors.py).
    return load_settings().api_token


class CORSLockMiddleware(BaseHTTPMiddleware):
    """Reject cross-origin requests with unknown Origin unless X-Axiom-Token matches."""

    async def dispatch(self, request, call_next):
        origin = request.headers.get("origin")
        if not origin:
            return await call_next(request)
        allowed = _allowed_origins()
        token = _api_token()
        is_allowed = origin in allowed
        has_valid_token = bool(token and request.headers.get("x-axiom-token") == token)
        if not is_allowed and not has_valid_token:
            return StarletteJSONResponse(status_code=403, content={"detail": "Origin not allowed"})
        # Allowed — forward and ensure CORS header is present for dynamic/token cases
        response = await call_next(request)
        # If the inner CORSMiddleware already set the header (static allowlist), keep it.
        # Otherwise inject for dynamic origins or token bypass so browser accepts.
        has_acao = any(k.lower() == "access-control-allow-origin" for k in response.headers.keys())
        if not has_acao:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Vary"] = "Origin"
        return response


# Wave-G auth enforcement: opt-in via AXIOM_AUTH_ENABLED. Registered FIRST so
# it ends up INNERMOST of the user middlewares: request flow is
# RequestId -> CORSLock -> CORS -> Auth -> routes. That keeps 401s wrapped by
# request-id stamping and lets CORSMiddleware answer browser preflights
# (which carry no cookies) before AuthMiddleware ever sees them.
app.add_middleware(AuthMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# CORSLock must be outermost so it sees preflight before CORSMiddleware.
app.add_middleware(CORSLockMiddleware)

# Ops hardening: request-id stamping + unhandled-error shaping, outermost so it
# sees every exception raised below it (handler in unhandled_exception_handler
# is the backstop for anything raised above the user-middleware stack).
app.add_middleware(RequestIdMiddleware)

cache = LocalCache()
fetcher = DataFetcher(cache)
health = HealthCheck()
runstore = RunStore()
strategylib = StrategyLibrary()


def _connectivity_monitor():
    """Lazily resolve the connectivity monitor (owned by the connectivity
    agent — tolerate it being absent during parallel development)."""
    try:
        from .data.connectivity import get_monitor

        return get_monitor()
    except Exception:  # noqa: BLE001
        return None


def _stooq_available() -> bool:
    try:
        from .data import stooq  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


def _maybe_refresh_symbol(symbol: str, start: str, end: str, cached: pd.DataFrame | None = None) -> bool:
    """Refresh a symbol only when the freshness policy says it's worthwhile.

    Closed market / recent fetch -> policy says no -> the cache is served.
    Never raises when cached data already exists (keeps serving it).

    Returns True when a fetch actually ran, so the caller knows whether its frame is
    stale. ``cached`` lets a caller that already loaded the FULL history pass it in
    instead of paying for a second parquet parse (see ``get_data``).
    """
    full = cached if cached is not None else cache.load(symbol)
    last_bar = full.index.max().date() if full is not None and len(full) else None
    last_fetch = cache.last_fetch(symbol)
    if not market_hours.should_refresh_daily(last_fetch, last_bar):
        return False
    try:
        fetcher.fetch(symbol, start=start or "2000-01-01", end=end or date.today().isoformat(), force=False)
        return True
    except Exception as exc:  # noqa: BLE001
        if full is None or full.empty:
            raise HTTPException(
                status_code=404,
                detail=f"No data available for '{symbol}' ({exc}). Try the Market Data page to add it.",
            ) from exc
        log.warning("Refresh failed for %s (%s); serving cached data", symbol, exc)
        return False


def get_data(symbol: str, start: str = None, end: str = None, auto_fetch: bool = True) -> pd.DataFrame:
    """Load cached data; refresh on demand only when the freshness policy says
    a re-download is worthwhile (closed market / recent fetch = serve cache)."""
    df = cache.load(symbol, start=start, end=end)
    if auto_fetch:
        # The old order parsed the same parquet THREE times on the common path
        # (serve the cache): once here, once inside the freshness probe, once more
        # after it. A universe scan paid that per symbol. Re-read only when a fetch
        # actually ran.
        #
        # The loaded frame is only safe to reuse as the freshness probe when the
        # caller asked for the whole history: a date-filtered frame's last bar is the
        # window end, which would make the policy refetch for no reason.
        probe = df if (start is None and end is None) else None
        if _maybe_refresh_symbol(symbol, start, end, cached=probe):
            df = cache.load(symbol, start=start, end=end)
    if df is None or df.empty:
        raise HTTPException(
            status_code=404,
            detail=f"No data available for '{symbol}'. Try the Market Data page to add it.",
        )
    return df


def load_universe_dfs(symbols: list[str], start: str, end: str, auto_fetch: bool = True) -> dict[str, pd.DataFrame]:
    """Load a basket of symbols into a dict of dataframes, auto-downloading."""
    out = {}
    for sym in symbols:
        try:
            out[sym] = get_data(sym, start, end, auto_fetch)
        except HTTPException:
            continue
    return out


def _record_user_experiment(tool: str, args: dict, result: dict) -> None:
    """Record a UI-initiated backtest into the experiment store (source='user'),
    so the Experiments page can separate the user's runs from the agent's."""
    if not isinstance(result, dict):
        return
    try:
        from .agent.experiments import experiment_store

        experiment_store().record(tool, args, result, source="user")
    except Exception:  # noqa: BLE001
        pass


def _date_to_ts(date_str: str, day_end: bool = False) -> float | None:
    """'YYYY-MM-DD' -> epoch; `day_end` shifts to end-of-day for inclusive 'to'."""
    from datetime import datetime

    try:
        d = datetime.strptime(date_str.strip(), "%Y-%m-%d")
    except (ValueError, AttributeError):
        return None
    dt = d.replace(hour=23, minute=59, second=59) if day_end else d.replace(hour=0, minute=0, second=0)
    return dt.timestamp()


def _intraday_ann_factor(interval: str) -> float:
    """Bars per year for an intraday interval (6.5h session) — #28."""
    minutes = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120}.get(interval, 15)
    bars_per_day = (6.5 * 60) / minutes
    return round(bars_per_day * 252)


def _data_cache_age_s() -> float | None:
    """Age in seconds of the newest file under the data_cache tree; None when
    the directory is missing/empty. Never raises."""
    try:
        newest = 0.0
        for p in cache.root.rglob("*"):
            try:
                if p.is_file():
                    mtime = p.stat().st_mtime
                    if mtime > newest:
                        newest = mtime
            except OSError:  # noqa: BLE001 — unreadable entry: skip it
                continue
        if newest <= 0.0:
            return None
        return round(max(0.0, time.time() - newest), 3)
    except Exception:  # noqa: BLE001 — health must never throw on a bad cache dir
        return None


def _health_git_sha() -> str:
    """The running commit, for a client's version-skew check. Never raises.

    `provenance.git_sha()` already resolves this once per process for the reproducibility stamp
    on sessions and export bundles, so this is a read of a cached value in the normal case.
    """
    try:
        from .audit.provenance import git_sha

        return git_sha()
    except Exception:  # noqa: BLE001
        return ""


def _ops_health() -> dict:
    """Scheduler heartbeat, desk freshness, reconciliation and bar-cache age (P4-4).

    Every section is computed defensively: a self-hosted instance whose scheduler never started
    should say so, not fail the health check.
    """
    out: dict = {}
    try:
        from .jobs.store import job_store

        store = job_store()
        jobs = store.list() or []
        runs = store.recent_runs(1) or []
        out["scheduler"] = {
            "jobs": len(jobs),
            "enabled": sum(1 for j in jobs if j.get("enabled")),
            "last_run_at": (runs[0] or {}).get("started_at") if runs else None,
            "last_run_status": (runs[0] or {}).get("status") if runs else None,
        }
    except Exception:  # noqa: BLE001
        out["scheduler"] = {"jobs": None, "enabled": None, "note": "job store unavailable"}
    try:
        from .agent.store import session_store

        sessions = session_store().list(limit=5, kind="desk")
        newest = sessions[0] if sessions else None
        out["desk"] = {
            "last_session_id": (newest or {}).get("id"),
            "last_created_at": (newest or {}).get("created_at"),
            "last_status": (newest or {}).get("status"),
            "age_hours": (
                round((time.time() - float(newest["created_at"])) / 3600.0, 1)
                if newest and newest.get("created_at")
                else None
            ),
        }
    except Exception:  # noqa: BLE001
        out["desk"] = {"last_session_id": None, "note": "session store unavailable"}
    try:
        from .portfolio import ledger as ledger_mod

        ledger = ledger_mod.ledger_store()
        out["ledger"] = {
            "positions": len(ledger.list(status="open", limit=1000)),
            "fingerprint": list(ledger.fingerprint()),
        }
    except Exception:  # noqa: BLE001
        out["ledger"] = {"positions": None}
    try:
        newest_bar = None
        for sym in cache.cached_symbols():
            d = cache.last_bar_date(sym)
            if d and (newest_bar is None or str(d) > str(newest_bar)):
                newest_bar = d
        out["data"] = {"newest_bar": newest_bar, "cache_age_s": _data_cache_age_s()}
    except Exception:  # noqa: BLE001
        out["data"] = {"newest_bar": None}
    return out


@app.get("/api/health")
def api_health():
    """Server health: status, epoch time, Yahoo connectivity, cached symbol count,
    plus app version / uptime / data-cache freshness (ops hardening sweep)."""
    mon = _connectivity_monitor()
    yahoo = mon.throttle(30) if mon is not None else {"reachable": None}
    # modules: count + names from registry (data-only, never fails boot)
    try:
        _mods = _module_registry.list()
        _mod_names = [m.name for m in _mods]
    except Exception:  # noqa: BLE001
        _mods = []
        _mod_names = []
    # plugins: loaded slugs + tiers via ext loader
    _plugin_slugs: list[str] = []
    _plugin_tiers: dict[str, str] = {}
    try:
        from .ext import loader as _ext_loader  # lazy to avoid cycle

        _plugin_slugs = sorted(_ext_loader.live_slugs())
        for _slug in _plugin_slugs:
            _manifest = _ext_loader.get_manifest(_slug) or {}
            _plugin_tiers[_slug] = str(_manifest.get("tier") or "optional")
        # include disabled/failed candidates' tiers if registry empty? fallback to discover
        if not _plugin_slugs:
            try:
                for _cand in _ext_loader.discover():
                    _plugin_tiers.setdefault(str(_cand.get("slug")), str(_cand.get("tier") or "optional"))
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    # ops-hardening depth: version/uptime/cache age — computed defensively so
    # the endpoint can never 500 on a bad cache dir or clock hiccup.
    try:
        _version = APP_VERSION
        _uptime_s = round(time.time() - _START_TIME, 3)
        _cache_age_s = _data_cache_age_s()
    except Exception:  # noqa: BLE001
        _version = APP_VERSION
        _uptime_s = None
        _cache_age_s = None
    return {
        "ok": True,
        "status": "ok",
        "version": _version,
        "time": time.time(),
        "yahoo": yahoo,
        "cached_symbols": len(cache.cached_symbols()),
        "modules": {"count": len(_mod_names), "names": _mod_names},
        "plugins": {"loaded": _plugin_slugs, "tiers": _plugin_tiers, "count": len(_plugin_slugs)},
        # Plan P4-4: the ops questions a self-hosted desk actually asks — is the scheduler
        # alive, when did the desk last run, is the data current. Fail-soft throughout: a
        # missing store degrades to null, never a 500.
        "ops": _ops_health(),
        "uptime_seconds": round(time.time() - _START_TIME, 3),
        "uptime_s": _uptime_s,
        "data_cache_age_s": _cache_age_s,
        "python_version": _platform.python_version(),
        # The commit this process is running. Sessions already stamp it for reproducibility; the
        # CLI compares it against its own checkout so a client and a server from different trees
        # fail loudly instead of confusingly. Fail-soft: `git_sha()` never raises.
        "git_sha": _health_git_sha(),
    }


@app.get("/api/modules")
def api_modules():
    """Return enabled backend modules so the frontend sidebar hides disabled workspaces."""
    names = sorted(_module_registry.names()) if _module_registry else []
    return {"modules": _module_registry.list(), "names": names, "count": len(names)}


# --- Wave-G: auth flow (opt-in via AXIOM_AUTH_ENABLED; response contract is
# frozen — the frontend builds against it exactly) ---------------------------


def _current_user(request: Request) -> dict | None:
    """The signed-in user row (cookie session or Bearer PAT), or None."""
    cookies = getattr(request, "cookies", None) or {}
    raw_cookie = cookies.get(COOKIE_NAME) or "" if hasattr(cookies, "get") else ""
    user = SESSIONS.validate_user(raw_cookie) if raw_cookie else None
    if user is not None:
        return user
    headers = getattr(request, "headers", None)
    authz = (headers.get("authorization") or "").strip() if hasattr(headers, "get") else ""
    if authz[:7].lower() == "bearer ":
        from .core.pat import PAT_PREFIX, validate_pat

        bearer = authz[7:].strip()
        if bearer.startswith(PAT_PREFIX):
            return validate_pat(bearer)
    return None


def _current_scope(request: Request) -> str:
    """The caller's memory-partition bucket ("" when auth is deliberately off)."""
    user = _current_user(request) or {}
    return str(user.get("username") or user.get("id") or "")


def _admin_gate(request: Request) -> JSONResponse | None:
    """None when the caller is an admin; otherwise the response to return.

    The middleware already blocks ``/api/admin/*`` for non-admins. This is a
    second line of defence that keeps each handler honest on its own.

    With auth deliberately disabled (``AXIOM_AUTH_ENABLED=0``) the caller *is* the
    operator: returning 401 there made every admin action unreachable on exactly the
    single-user deployment that has nothing to protect. Auth ON still requires a real
    admin, and the middleware remains the first gate.
    """
    from .core.accounts import auth_enabled

    if not auth_enabled():
        return None
    user = _current_user(request)
    if user is None:
        return JSONResponse(status_code=401, content={"ok": False, "error": "authentication required"})
    if not is_admin(user):
        return JSONResponse(
            status_code=403, content={"ok": False, "error": "administrator access required"}
        )
    return None


def require_admin(
    request: Request | None,
    detail: str = "Administrator access required.",
) -> None:
    """Raise HTTPException 401/403 unless caller is an admin (or auth is disabled)."""
    if request is None:
        return
    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=getattr(gate, "status_code", 403), detail=detail)


_TRUSTED_PROXY_NETS = None


def _client_ip(request: Request) -> str:
    """Extract client IP, honoring X-Forwarded-For only from a local/private reverse proxy."""
    import ipaddress

    global _TRUSTED_PROXY_NETS
    if _TRUSTED_PROXY_NETS is None:
        _TRUSTED_PROXY_NETS = tuple(
            ipaddress.ip_network(cidr)
            for cidr in (
                "127.0.0.0/8",
                "10.0.0.0/8",
                "172.16.0.0/12",
                "192.168.0.0/16",
                "::1/128",
                "fc00::/7",
            )
        )

    host = (request.client.host if request.client else "") or "unknown"
    try:
        addr = ipaddress.ip_address(host)
        trusted_proxy = any(addr in net for net in _TRUSTED_PROXY_NETS)
    except ValueError:
        trusted_proxy = False
    if trusted_proxy:
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            candidate = xff.split(",")[0].strip()
            try:
                ipaddress.ip_address(candidate)
                return candidate
            except ValueError:
                pass
    return host


def _public_user(user: dict) -> dict:
    """Safe projection of a user row for the admin UI — never the password hash."""
    return {
        "id": user.get("id", ""),
        "username": user.get("username", ""),
        "display_name": user.get("display_name", ""),
        "role": user.get("role", ""),
        "disabled": bool(user.get("disabled")),
        "must_change_password": bool(user.get("must_change_password")),
        "created_at": user.get("created_at", ""),
        "last_login_at": user.get("last_login_at", ""),
    }


def _require_password(body_password: str) -> None:
    """Shared length check for every place a password is chosen."""
    if len(body_password or "") < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"password must be at least {MIN_PASSWORD_LENGTH} characters",
        )


@app.get("/api/auth/me")
def auth_me(request: Request):
    """Auth state probe: always 200 so the SPA can decide which screen to render."""
    if not load_settings().auth_enabled:
        return {"enabled": False}
    user = _current_user(request)
    if user is None:
        return {"enabled": True, "authenticated": False, "user": None}
    return {
        "enabled": True,
        "authenticated": True,
        "user": user["username"],
        "role": user["role"],
        "display_name": user["display_name"],
        "must_change_password": bool(user["must_change_password"]),
    }


@app.post("/api/auth/password")
def auth_change_password(body: PasswordChangeRequest, request: Request):
    """Change your own password; also clears a pending forced change."""
    user = _current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="authentication required")
    if not USERS.verify(user["username"], body.current_password):
        raise HTTPException(status_code=400, detail="current password is incorrect")
    _require_password(body.new_password)
    if body.new_password == body.current_password:
        raise HTTPException(status_code=400, detail="the new password must be different")
    if not USERS.set_password(
        user["username"],
        body.new_password,
        must_change=False,
        keep_session_token=request.cookies.get(COOKIE_NAME),
    ):
        raise HTTPException(status_code=400, detail="password could not be changed")
    return {"ok": True}


@app.post("/api/auth/login")
def auth_login(body: LoginRequest, request: Request):
    """Verify credentials against the SQLite user store; sets an HttpOnly cookie.

    Verifies the password even when the identity is locked: a correct password is
    allowed through and clears the counters. Locking before verification let an
    unauthenticated caller who knows only the admin's username keep the real owner
    out indefinitely. A wrong password on a locked identity still gets HTTP 429.
    Active only when auth is enabled.
    """
    username = body.username.strip()
    client_ip = _client_ip(request)
    locked = LOGIN_GUARD.is_locked(username, client_ip)
    user = USERS.verify(username, body.password) if username else None
    if user is None:
        if locked:
            rid = current_request_id()
            return JSONResponse(
                status_code=429,
                content={"ok": False, "detail": "too many attempts", "request_id": rid},
                headers={REQUEST_ID_HEADER: rid},
            )
        LOGIN_GUARD.record_failure(username, client_ip)
        return JSONResponse(status_code=401, content={"ok": False, "error": "invalid credentials"})
    LOGIN_GUARD.reset(username, client_ip)
    ttl_s = session_ttl_seconds()
    raw_token = SESSIONS.create(user["username"], ttl_s)
    USERS.note_login(user["username"])
    resp = JSONResponse(
        content={
            "ok": True,
            "user": user["username"],
            "role": user["role"],
            "must_change_password": bool(user["must_change_password"]),
        }
    )
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    resp.set_cookie(
        key=COOKIE_NAME,
        value=raw_token,
        max_age=max(0, int(ttl_s)),
        httponly=True,
        # Mark the cookie Secure whenever the browser is actually on HTTPS, including
        # behind a reverse proxy. Forcing it on for plain localhost would break the
        # single-machine install; leaving it off on a tunnel would send a session in clear.
        secure=request.url.scheme == "https" or forwarded == "https",
        samesite="lax",
        path="/",
    )
    return resp


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    """Revoke the presented session server-side and clear the cookie."""
    raw_token = request.cookies.get(COOKIE_NAME)
    if raw_token:
        SESSIONS.revoke(raw_token)
    resp = JSONResponse(content={"ok": True})
    resp.delete_cookie(key=COOKIE_NAME, path="/", httponly=True, samesite="lax")
    return resp


@app.get("/api/auth/tokens")
def auth_list_tokens(request: Request):
    """List Personal Access Tokens belonging to the signed-in user."""
    from .core.pat import list_pats

    user = _current_user(request)
    if user is None:
        if not load_settings().auth_enabled:
            return {"tokens": []}
        raise HTTPException(status_code=401, detail="authentication required")
    return {"tokens": list_pats(str(user["id"]))}


@app.post("/api/auth/tokens")
def auth_create_token(payload: dict, request: Request):
    """Create a scoped Personal Access Token (`ax_pat_...`) for CLI or remote MCP use."""
    from .core.pat import create_pat

    user = _current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="authentication required")
    return create_pat(
        str(user["id"]),
        str(user["username"]),
        str(user["role"]),
        str(payload.get("name") or "cli"),
        scopes=str(payload.get("scopes") or "read"),
        ttl_days=int(payload.get("ttl_days") or 90),
    )


@app.delete("/api/auth/tokens/{pat_id}")
def auth_revoke_token(pat_id: str, request: Request):
    """Revoke one of the current user's Personal Access Tokens."""
    from .core.pat import revoke_pat

    user = _current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="authentication required")
    if not revoke_pat(pat_id, str(user["id"])):
        raise HTTPException(status_code=404, detail="Token not found.")
    return {"ok": True, "revoked": pat_id}


# ------------------------------------------------------- family admin area ---
# Admin-only user management: one admin runs the instance and adds family
# members. Enforced by AuthMiddleware for /api/admin/* and re-checked per route.


@app.get("/api/admin/users")
def admin_list_users(request: Request):
    """Every account, admins first — powers the family-admin screen."""
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    me = _current_user(request) or {}
    return {"users": [_public_user(u) for u in USERS.list()], "me": me.get("id", "")}


@app.post("/api/admin/users")
def admin_create_user(body: CreateUserRequest, request: Request):
    """Create a family-member account with an initial password to share."""
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    username = body.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="username must not be blank")
    _require_password(body.password)
    if body.role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail=f"role must be one of {', '.join(VALID_ROLES)}")
    created = USERS.create(
        username,
        body.password,
        role=body.role,
        display_name=body.display_name,
        must_change=body.must_change_password,
    )
    if not created:
        raise HTTPException(status_code=409, detail=f"user {username!r} already exists")
    return {"ok": True, "user": _public_user(USERS.get(username) or {})}


@app.patch("/api/admin/users/{user_id}")
def admin_update_user(user_id: str, body: UpdateUserRequest, request: Request):
    """Rename, re-role, or enable/disable a member."""
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    target = USERS.get_by_id(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="user not found")
    if body.role is not None and body.role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail=f"role must be one of {', '.join(VALID_ROLES)}")
    me = _current_user(request) or {}
    # Refuse the two ways to lock everyone out of the instance.
    if target["id"] == me.get("id") and (body.disabled is True or body.role == ROLE_MEMBER):
        raise HTTPException(
            status_code=400,
            detail="you cannot disable or demote your own account",
        )
    losing_an_admin = body.disabled is True or (
        body.role is not None and body.role != ROLE_ADMIN
    )
    if losing_an_admin and is_admin(target) and USERS.count_admins() <= 1:
        raise HTTPException(status_code=400, detail="this is the only enabled admin account")
    if body.display_name is not None:
        USERS.set_display_name(target["username"], body.display_name)
    if body.role is not None:
        USERS.set_role(target["username"], body.role)
    if body.disabled is not None:
        USERS.set_disabled(target["username"], body.disabled)
    return {"ok": True, "user": _public_user(USERS.get_by_id(user_id) or {})}


@app.post("/api/admin/users/{user_id}/password")
def admin_reset_password(user_id: str, body: ResetPasswordRequest, request: Request):
    """Set a new password for a member (they can be asked to change it)."""
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    target = USERS.get_by_id(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="user not found")
    _require_password(body.password)
    if not USERS.set_password(
        target["username"],
        body.password,
        must_change=body.must_change_password,
        revoke_all=True,
    ):
        raise HTTPException(status_code=400, detail="password could not be set")
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: str, request: Request):
    """Delete a member and end their sessions."""
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    target = USERS.get_by_id(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="user not found")
    me = _current_user(request) or {}
    if target["id"] == me.get("id"):
        raise HTTPException(status_code=400, detail="you cannot delete your own account")
    if is_admin(target) and USERS.count_admins() <= 1:
        raise HTTPException(status_code=400, detail="this is the only enabled admin account")
    USERS.delete(target["username"])
    return {"ok": True}


@app.get("/api/metrics")
def api_metrics():
    """Prometheus metrics (text format): uptime, module/plugin counts, request totals."""
    lines: list[str] = []
    uptime = round(time.time() - _START_TIME, 3)
    lines.append("# HELP axiom_uptime_seconds Server uptime in seconds")
    lines.append("# TYPE axiom_uptime_seconds gauge")
    lines.append(f"axiom_uptime_seconds {uptime}")
    # module count
    try:
        _mod_count = len(_module_registry.list())
    except Exception:  # noqa: BLE001
        _mod_count = 0
    lines.append("# HELP axiom_module_count Number of registered modules")
    lines.append("# TYPE axiom_module_count gauge")
    lines.append(f"axiom_module_count {_mod_count}")
    # plugins
    lines.append("# HELP axiom_plugin_loaded_total Loaded plugins by slug and tier")
    lines.append("# TYPE axiom_plugin_loaded_total gauge")
    try:
        from .ext import loader as _ext_loader2

        for _slug in sorted(_ext_loader2.live_slugs()):
            _tier = str((_ext_loader2.get_manifest(_slug) or {}).get("tier") or "optional")
            # sanitize label values
            _slug_esc = _slug.replace('"', '\\"')
            _tier_esc = _tier.replace('"', '\\"')
            lines.append(f'axiom_plugin_loaded_total{{slug="{_slug_esc}",tier="{_tier_esc}"}} 1')
    except Exception:  # noqa: BLE001
        pass
    # request totals
    lines.append("# HELP axiom_request_total Total HTTP requests by method and path")
    lines.append("# TYPE axiom_request_total counter")
    with _counts_lock:
        for (method, path), cnt in sorted(_request_counts.items()):
            m_esc = method.replace('"', '\\"')
            p_esc = path.replace('"', '\\"')
            lines.append(f'axiom_request_total{{method="{m_esc}",path="{p_esc}"}} {cnt}')
    # nightly verifier (P0-3): counters backed by data_cache/agent/verifier/_counters.json
    lines.append("# HELP axiom_verifier_runs_total Total nightly verifier runs")
    lines.append("# TYPE axiom_verifier_runs_total counter")
    lines.append("# HELP axiom_verifier_failed_total Failed session checks by check name")
    lines.append("# TYPE axiom_verifier_failed_total counter")
    lines.append("# HELP axiom_verifier_sessions_scanned Total sessions scanned by the verifier")
    lines.append("# TYPE axiom_verifier_sessions_scanned counter")
    try:
        from .agent.verifier import load_counters as _verifier_counters

        _vc = _verifier_counters()
        lines.append(f"axiom_verifier_runs_total {int(_vc.get('runs_total') or 0)}")
        _ft = _vc.get("failed_total") or {}
        if isinstance(_ft, dict):
            for _check in sorted(_ft.keys()):
                _c_esc = str(_check).replace('"', '\\"')
                try:
                    _c_val = int(_ft.get(_check) or 0)
                except (TypeError, ValueError):
                    _c_val = 0
                lines.append(f'axiom_verifier_failed_total{{check="{_c_esc}"}} {_c_val}')
        lines.append(f"axiom_verifier_sessions_scanned {int(_vc.get('sessions_scanned') or 0)}")
    except Exception:  # noqa: BLE001 — metrics must never 500
        lines.append("axiom_verifier_runs_total 0")
        lines.append("axiom_verifier_sessions_scanned 0")
    from fastapi.responses import PlainTextResponse

    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


@app.get("/metrics")
def root_metrics():
    """Loopback Prometheus scrape endpoint outside /api/* (Nginx blocks /metrics externally)."""
    return api_metrics()


@app.get("/api/connectivity")
def api_connectivity():
    """Active market-data connectivity status (reachable, state, latency,
    per-endpoint breakdown). Re-probes at most every 30s via the monitor."""
    mon = _connectivity_monitor()
    if mon is None:
        return {"reachable": None, "state": "unknown", "endpoints": {}, "available": False}
    return mon.throttle(30)


@app.get("/api/connectivity/log")
def api_connectivity_log(n: int = 20):
    """Recent connectivity events (newest first) from the monitor's ring log."""
    n = max(1, min(int(n), 100))
    mon = _connectivity_monitor()
    if mon is None:
        return []
    return mon.recent_events(n)


@app.get("/api/universe")
def api_universe():
    """The master symbol catalog, keyed by symbol.

    Every entry carries its metadata: ``{symbol, name, region, group, asset_class, tier,
    sector, currency}``. ``tier=core`` is seeded on first boot; ``extended`` is fetched
    lazily the first time a strategy or backtest asks for it.
    """
    return universe.build_universe()


@app.get("/api/strategies/plugins")
def api_plugins_list():
    """Strategy plugin system (#47): list/load drop-in strategy files."""
    from .engine.plugins import list_plugins

    return list_plugins()


@app.post("/api/strategies/plugins")
def api_plugins_create(payload: dict, request: Request):
    """Generate a strategy plugin from a template (#47/#50).

    Admin-only: a strategy plugin is Python imported into the app process.
    """
    from .engine.plugins import create_plugin

    gate = _admin_gate(request)
    if gate is not None:
        raise HTTPException(status_code=403, detail="Only an administrator may write a strategy plugin.")
    try:
        fname = create_plugin(
            str(payload.get("symbol") or ""),
            str(payload.get("name") or ""),
            lookback=int(payload.get("lookback", 20)),
            label=str(payload.get("label") or ""),
        )
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from .engine.plugins import load_strategy_plugins

    load_strategy_plugins()
    return {"created": fname, "strategies": strategies.list_strategies()}


@app.get("/api/strategies")
def api_strategies():
    """List all registered backtest strategies (built-ins + plugin-loaded).
    Returns {strategies: [...]} with name/params/metadata per strategy."""
    return {"strategies": strategies.list_strategies()}


@app.get("/api/symbols")
def api_symbols():
    """List symbols that are cached locally (ready to backtest)."""
    rows = []
    for sym in cache.cached_symbols():
        dates = cache.cached_dates(sym)
        rows.append(
            {
                "symbol": sym,
                "cached": True,
                **dates,
            }
        )
    return {"symbols": rows}


@app.post("/api/download")
def api_download(req: DownloadRequest):
    """Download (or refresh) symbols from Yahoo into the local cache."""
    if health.throttle() is False:
        # still attempt; yfinance will surface errors if offline
        log.warning("Yahoo health check suggests connectivity issues.")
    if not req.symbols:
        raise HTTPException(status_code=400, detail="No symbols provided.")
    result = fetcher.update_all(
        req.symbols, start=req.start, end=req.end, force=req.force
    )
    # Feature #10: mark which cache files now carry raw (unadjusted) prices.
    for sym, status in result.items():
        if status.get("ok"):
            df = cache.load(sym)
            status["has_raw"] = bool(df is not None and not df.empty and "OpenRaw" in df.columns)
    return {"results": result}


@app.post("/api/download/seed")
def api_download_seed():
    """Download the CORE universe (~60 symbols: US/CA index ETFs, TSX leaders, megacaps).

    The extended catalog is not seeded — each of those symbols is fetched the first time a
    strategy, screen or backtest asks for it, so first boot stays ~60 network calls rather
    than ~215.
    """
    result = fetcher.update_all(universe.SEED_SYMBOLS)
    return {"results": result}


@app.get("/api/data/status")
def api_data_status():
    """Cache freshness status: how many symbols are up-to-date vs stale, the
    oldest/newest fetch time, which sources were used, and quote-cache hit
    stats. Computed from the local meta store — no network calls."""
    symbols = cache.cached_symbols()
    fresh = 0
    stale = 0
    oldest: float | None = None
    newest: float | None = None
    sources: dict[str, int] = {}
    for sym in symbols:
        meta = cache.get_meta(sym)
        lf = meta.get("last_fetch")
        try:
            lf = float(lf) if lf is not None else None
        except (TypeError, ValueError):
            lf = None
        src = meta.get("source")
        if src:
            sources[str(src)] = sources.get(str(src), 0) + 1
        if market_hours.should_refresh_daily(lf, cache.last_bar_date(sym)):
            stale += 1
        else:
            fresh += 1
        if lf is not None:
            oldest = min(oldest, lf) if oldest is not None else lf
            newest = max(newest, lf) if newest is not None else lf
    hits, misses = quote_cache_stats()
    return {
        "symbols_cached": len(symbols),
        "fresh": fresh,
        "stale": stale,
        "oldest_fetch": oldest,
        "newest_fetch": newest,
        "sources_used": sources,
        "quote_cache_hits": hits,
        "quote_cache_misses": misses,
    }


@app.get("/api/data/providers")
def api_data_providers(hours: float = 24.0, failures: int = 10):
    """Health of the market-data providers: calls, failures, rate limits, latency.

    `GET /api/data/status` says what is in the *cache*. This says what happened when we
    went to the network — the question an operator asks when one symbol will not backtest.
    Aggregates come from `data_fetch_log` (per attempt, pruned after 30 days), which is
    the only place a **yfinance** failure is visible: `yfinance` does not pass through
    `http_client`, so the HTTP audit ledger never sees those calls.

    ``hours`` is the window for the aggregates; ``failures`` is how many recent failures
    to return inline so a UI needs one request.
    """
    from .data import telemetry

    summary = telemetry.fetch_log().summary(hours=hours)
    cached = cache.cached_symbols()
    return {
        **summary,
        "symbols_cached": len(cached),
        "recent_failures": telemetry.fetch_log().recent(
            max(1, min(int(failures), 100)), failures_only=True
        ),
        "generated_at": time.time(),
    }


@app.get("/api/data/fetches")
def api_data_fetches(
    limit: int = 100,
    provider: str = "",
    symbol: str = "",
    failures_only: bool = False,
):
    """Recent market-data calls, newest first: provider, symbol, status, rows, latency.

    The raw rows behind `/api/data/providers`. ``failures_only=true`` is the useful
    filter when something is wrong.
    """
    from .data import telemetry

    return {
        "rows": telemetry.fetch_log().recent(
            limit,
            provider=provider,
            symbol=symbol,
            failures_only=failures_only,
        )
    }


@app.post("/api/data/documents/backfill")
def api_data_documents_backfill(payload: dict = Body(None)):
    """Backfill the news archive from Finnhub company-news (one year max on the free tier).

    Body: ``{symbols: [...], start: YYYY-MM-DD, end: YYYY-MM-DD, chunk_days: 90}``. Starts a
    background run - a year across a dozen symbols is hundreds of paced calls - and returns the
    shared status document. Poll POST-less ``GET`` on the same path.
    """
    from .data import backfill as backfill_mod

    body = payload or {}
    symbols = body.get("symbols") or []
    if isinstance(symbols, str):
        symbols = [part.strip() for part in symbols.split(",") if part.strip()]
    symbols = [str(s).strip().upper() for s in symbols if str(s).strip()]
    if not symbols:
        raise HTTPException(status_code=400, detail="symbols is required")
    start = str(body.get("start") or "").strip()[:10]
    end = str(body.get("end") or "").strip()[:10]
    if not start or not end:
        from datetime import date as _date, timedelta as _timedelta

        end = end or _date.today().isoformat()
        start = start or (_date.today() - _timedelta(days=365)).isoformat()
    state = backfill_mod.start_backfill(
        symbols,
        start,
        end,
        chunk_days=int(body.get("chunk_days") or 90),
        yahoo_fallback=bool(body.get("yahoo_fallback", True)),
    )
    return {"ok": True, **state}


@app.get("/api/data/documents/backfill")
def api_data_documents_backfill_status():
    """The archive backfill's progress: symbols done, calls made, documents saved, errors."""
    from .data import backfill as backfill_mod

    return {"ok": True, **backfill_mod.status()}


@app.get("/api/data/documents")
def api_data_documents(symbol: str = "", as_of: str = "", limit: int = 50):
    """The point-in-time news archive: what was published on or before ``as_of``.

    Every fetched headline is stored with the feed's own publication date, so a dated run can
    read what was public then instead of being told "withheld". Undated items are not stored.
    """
    from .data.documents import document_store

    store = document_store()
    return {
        "count": store.count(as_of=as_of or None),
        "as_of": as_of,
        "symbol": symbol.upper(),
        "documents": store.search(symbol=symbol, as_of=as_of or None, limit=limit),
    }


@app.get("/api/data/catalog")
def api_data_catalog():
    """What is actually IN the parquet bar cache, one row per cached symbol.

    `/api/data/status` reports *freshness* from the fetch metadata and needs no
    symbol; `/api/data/{symbol}` needs a symbol up front. Neither answers "what do
    I have, and how much of it?". This does, for every cached symbol in a single
    DuckDB query, instead of loading each parquet file to find out.

    Returns `available: false` rather than an error when the optional `duckdb`
    package is not installed, so the UI can degrade instead of 500ing.
    """
    if not analytics_db.available():
        return {
            "available": False,
            "symbols": [],
            "total_symbols": 0,
            "total_bars": 0,
            "first_date": None,
            "last_date": None,
        }
    rows = analytics_db.bars_overview()
    dates = [d for row in rows for d in (row["first_date"], row["last_date"]) if d]
    return {
        "available": True,
        "symbols": rows,
        "total_symbols": len(rows),
        "total_bars": sum(int(row["bars"]) for row in rows),
        "first_date": min(dates) if dates else None,
        "last_date": max(dates) if dates else None,
    }


@app.get("/api/data/bars")
def api_data_bars(
    symbols: str = Query("", description="Comma-separated symbols; empty means every cached symbol"),
    start: str = Query(None, description="Inclusive start date (YYYY-MM-DD)"),
    end: str = Query(None, description="Inclusive end date (YYYY-MM-DD)"),
    limit: int = Query(2000, ge=1, le=50_000, description="Max rows returned (newest kept)"),
):
    """Cross-symbol OHLCV read straight from the parquet cache via DuckDB.

    `/api/data/{symbol}` serves one symbol through the pandas cache. This reads a
    whole set — or every cached symbol — in ONE query, which is what a
    universe-wide screen or correlation needs. Returns {symbols, rows, start, end,
    data}, with `data` capped to the newest `limit` rows.
    """
    if not analytics_db.available():
        raise HTTPException(
            status_code=503,
            detail="DuckDB analytics is unavailable (the duckdb package is not installed).",
        )
    wanted = [s.strip().upper() for s in (symbols or "").split(",") if s.strip()]
    if len(wanted) == 1:
        frame = analytics_db.read_bars(symbol=wanted[0], start=start, end=end)
    else:
        # read_bars takes one symbol or all of them; a multi-symbol ask filters the
        # all-symbols frame, which is still a single parquet scan.
        frame = analytics_db.read_bars(symbol=None, start=start, end=end)
        if wanted and frame is not None and not frame.empty and "symbol" in frame.columns:
            frame = frame[frame["symbol"].isin(wanted)]
    if frame is None or frame.empty:
        raise HTTPException(status_code=404, detail="No cached bars matched that request.")
    present = (
        sorted(str(s) for s in frame["symbol"].unique())
        if "symbol" in frame.columns
        else wanted
    )
    return {
        "symbols": present,
        "rows": len(frame),
        "start": str(frame.index.min().date()),
        "end": str(frame.index.max().date()),
        "data": to_records(frame, limit=limit),
    }


@app.get("/api/data/{symbol}")
def api_data(symbol: str, start: str = Query(None), end: str = Query(None),
             limit: int = Query(None, ge=1, le=100_000),
             adjusted: bool = Query(True, description="adjusted prices (feature #10)")):
    """Cached OHLCV bars for a symbol, optionally date-sliced and unadjusted.
    Query: start, end, limit (capped at 100k rows), adjusted (feature #10).
    Returns {symbol, rows, start, end, adjusted, data}."""
    df = cache.load(symbol, start=start, end=end, adjusted=adjusted)
    if df is None or df.empty:
        raise HTTPException(status_code=404, detail=f"No cached data for {symbol}. Run download first.")
    return {
        "symbol": symbol,
        "rows": len(df),
        "start": str(df.index.min().date()),
        "end": str(df.index.max().date()),
        "adjusted": bool(adjusted),
        "data": to_records(df, limit=limit),
    }


@app.get("/api/intraday/{symbol}")
def api_intraday(
    symbol: str,
    period: str = Query("5d"),
    interval: str = Query("15m"),
    limit: int = Query(None, ge=1, le=2000),
):
    """Recent intraday OHLCV from Yahoo, persisted for replay (feature #59)."""
    try:
        df = fetch_intraday(symbol, period=period, interval=interval, max_rows=limit, cache=cache)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if df is None or df.empty:
        raise HTTPException(status_code=404, detail=f"No intraday data for {symbol}.")
    return {
        "symbol": symbol,
        "period": period,
        "interval": interval,
        "rows": len(df),
        "start": str(df.index.min()),
        "end": str(df.index.max()),
        "cached": cache.intraday_exists(symbol, interval),
        "data": to_intraday_records(df),
    }


@app.get("/api/profile/{symbol}")
def api_profile(symbol: str, fundamentals: bool = Query(True), sector: bool = Query(True)):
    """Static profile for a symbol: fundamentals (EPS, revenue, P/E…) + sector/classification."""
    return get_profile(symbol, with_fundamentals=fundamentals, with_sector=sector)


# ---------- Options (Trading OS #37) ----------


@app.get("/api/data/{symbol}/quality")
def api_quality(symbol: str):
    """Data gap / quality report for a cached symbol (feature #11)."""
    return cache.quality_report(symbol)


@app.post("/api/data/quality")
def api_quality_many(symbols: list[str] = Body(...)):
    """Quality report for many cached symbols at once."""
    return {"symbols": [cache.quality_report(s) for s in symbols]}


class BackfillHistoryRequest(BaseModel):
    symbol: str
    years: int = Field(20, ge=1, le=100)
    source: str = "stooq"


@app.post("/api/data/backfill-history")
def api_backfill_history(req: BackfillHistoryRequest):
    """Backfill deep historical daily data into the local cache from a broader
    free source (stooq by default). Merges additively — never truncates
    existing rows. Body {symbol, years=20, source='stooq'}; returns
    {symbol, ok, source, added_start, rows_before, rows_after, added_rows}."""
    symbol = req.symbol.strip().upper()
    if not symbol:
        raise HTTPException(status_code=400, detail="symbol is required")
    try:
        return fetcher.backfill_history(symbol, years=req.years, source=req.source)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        log.exception("Backfill failed for %s", symbol)
        raise HTTPException(status_code=400, detail=f"Backfill failed: {exc}") from exc


def _df_to_pattern_bars(df: pd.DataFrame, limit: int = 800) -> list[dict]:
    """DataFrame -> [{date, open, high, low, close, volume}], capped to the
    most recent `limit` rows."""
    if df is None or df.empty:
        return []
    frame = df.tail(limit)
    out = []
    for ts, row in frame.iterrows():
        out.append(
            {
                "date": ts.strftime("%Y-%m-%d"),
                "open": row.get("Open"),
                "high": row.get("High"),
                "low": row.get("Low"),
                "close": row.get("Close"),
                "volume": row.get("Volume"),
            }
        )
    return out


def _resample_ohlcv(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Resample daily OHLCV to a coarser rule ('W-FRI', 'ME'), dropping empty
    buckets. Used to build higher timeframes from cached daily bars."""
    if df is None or df.empty:
        return df
    agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    agg = {k: v for k, v in agg.items() if k in df.columns}
    return df.resample(rule).agg(agg).dropna(subset=["Close"])


@app.get("/api/patterns/{symbol}")
def api_patterns(
    symbol: str,
    timeframes: str = Query("1d,1w", description="comma-separated: 1d,1w,1mo"),
    limit: int = Query(800, ge=60, le=2000, description="max bars per timeframe"),
):
    """Pattern recognition (feature #12): swing highs/lows, support/resistance
    trendlines, head & shoulders, and flags per timeframe, plus cross-timeframe
    alignment signals. Fetch via the cached data layer (no network).
    Query: timeframes (1d,1w,1mo), limit (max bars per tf, capped at 2000).
    Returns analyze_symbol output; graceful empty dict when data is missing."""
    from .patterns import analyze_symbol

    def _graceful(note: str) -> dict:
        return {
            "symbol": symbol,
            "by_tf": {},
            "alignments": [],
            "generated_at": "",
            "note": note,
        }

    try:
        df = cache.load(symbol)
        if df is None or df.empty:
            return _graceful(f"No cached data for {symbol}.")
        tfs = [t.strip().lower() for t in (timeframes or "1d,1w").split(",") if t.strip()]
        rules = {"1d": None, "1w": "W-FRI", "1mo": "ME"}
        bars_by_tf = {}
        for tf in tfs:
            rule = rules.get(tf)
            if rule is None:
                continue
            frame = df if rule is None else _resample_ohlcv(df, rule)
            bars_by_tf[tf] = _df_to_pattern_bars(frame, limit=limit)
        if not bars_by_tf:
            return _graceful(f"Unsupported timeframes for {symbol}: {timeframes!r}.")
        return analyze_symbol(bars_by_tf, symbol=symbol)
    except Exception as exc:  # noqa: BLE001
        return _graceful(f"Could not analyze {symbol}: {exc}")


@app.post("/api/portfolio/construction")
def api_portfolio_construction(req: PortfolioConstructionRequest):
    """Portfolio construction engine (#24): Markowitz max-Sharpe, risk-parity,
    inverse-vol and equal weight vectors from strategy/asset return series."""
    returns_dict = {}
    for sym in req.symbols:
        df = get_data(sym, req.start, req.end, auto_fetch=True)
        if df is not None and not df.empty:
            returns_dict[sym] = df["Close"].pct_change().dropna()
    if len(returns_dict) < 2:
        raise HTTPException(status_code=404, detail="Need at least 2 symbols with overlapping data.")
    try:
        return analytics.portfolio_construction(
            returns_dict, rf=req.rf, l2_gamma=req.l2_gamma
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/correlation")
def api_correlation(req: CorrelationRequest):
    """Pairwise correlation matrix of daily returns across cached symbols.
    Body {symbols, start?, end?}; returns {symbols, matrix, labels, returns}."""
    returns_dict = {}
    for sym in req.symbols:
        df = cache.load(sym, start=req.start, end=req.end)
        if df is not None and not df.empty:
            returns_dict[sym] = df["Close"].pct_change().dropna()
    if not returns_dict:
        raise HTTPException(status_code=404, detail="No cached data for the requested symbols.")
    return analytics.compute_correlations(returns_dict)


@app.post("/api/correlation/rolling")
def api_correlation_rolling(req: CorrelationRequest, window: int = Query(63, ge=5, le=500),
                            step: int = Query(5, ge=1, le=30)):
    """Rolling pair-correlation time series (feature #28)."""
    returns_dict = {}
    for sym in req.symbols:
        df = cache.load(sym, start=req.start, end=req.end)
        if df is not None and not df.empty:
            returns_dict[sym] = df["Close"].pct_change().dropna()
    if len(returns_dict) < 2:
        raise HTTPException(status_code=404, detail="Need at least 2 cached symbols.")
    return analytics.rolling_correlations(returns_dict, window=window, step=step)


@app.post("/api/portfolio/positions-mark")
def api_positions_mark(payload: dict):
    """Mark-to-market a manual position book against live quotes (#27, #30).

    Body: {"positions": [{"symbol", "qty", "avg_cost"}], "base_currency": "USD"}
    Positions quoted in other currencies (e.g. CAD for .TO) are converted to
    the base currency with a live FX rate, so a multi-currency book sums to a
    single number.
    """
    positions = payload.get("positions") or []
    if not positions:
        raise HTTPException(status_code=400, detail="Provide at least one position.")
    base_currency = str(payload.get("base_currency") or "USD").strip().upper()
    clean = []
    for p in positions:
        sym = str(p.get("symbol") or "").strip().upper()
        if not sym:
            continue
        qty = float(p.get("qty") or 0)
        cost = float(p.get("avg_cost") or 0)
        if qty == 0:
            continue
        if qty < 0 or cost < 0:
            raise HTTPException(status_code=400, detail=f"Position qty and avg_cost must be >= 0 ({sym}).")
        clean.append({"symbol": sym, "qty": qty, "cost": cost})
    if not clean:
        raise HTTPException(status_code=400, detail="No valid positions provided.")
    quotes = {q["symbol"]: q for q in get_quotes([c["symbol"] for c in clean])}

    fx_cache: dict[str, float | None] = {}

    def fx_to_base(currency: str | None) -> float | None:
        """Live rate: 1 unit of `currency` = ? units of base (#30)."""
        ccy = (currency or "").upper()
        if not ccy or ccy == base_currency:
            return 1.0
        if ccy in fx_cache:
            return fx_cache[ccy]
        # Yahoo FX pairs are quoted as BASE=CCY, e.g. CAD=X is USD/CAD.
        pair = f"{base_currency}{ccy}=X"
        rate = None
        try:
            q = get_quotes([pair])
            if q and q[0].get("price"):
                rate = float(q[0]["price"])
        except Exception:  # noqa: BLE001
            rate = None
        fx_cache[ccy] = rate
        return rate

    rows = []
    total_cost = 0.0
    total_mv = 0.0
    day_cost = 0.0
    for c in clean:
        q = quotes.get(c["symbol"]) or {}
        price = q.get("price")
        if price is None:
            rows.append({"symbol": c["symbol"], "qty": c["qty"], "avg_cost": c["cost"],
                         "error": q.get("error", "no quote")})
            continue
        ccy = q.get("currency") or "USD"
        fx = fx_to_base(ccy)
        fx_price = (price * fx) if fx else None
        if fx_price is None:
            rows.append({"symbol": c["symbol"], "qty": c["qty"], "avg_cost": c["cost"],
                         "error": f"no FX rate {ccy}->{base_currency}"})
            continue
        mv = fx_price * c["qty"]
        cost = c["cost"] * c["qty"]
        prev = q.get("regular_market_previous_close") or q.get("previous_close")
        day_pl = ((price - prev) * c["qty"] * fx) if prev and fx else None
        total_cost += cost
        total_mv += mv
        if day_pl is not None:
            day_cost += day_pl
        rows.append(
            {
                "symbol": c["symbol"],
                "qty": c["qty"],
                "avg_cost": c["cost"],
                "price": round(price, 4),
                "change_pct": q.get("change_pct"),
                "currency": ccy,
                "fx": round(fx, 4),
                "cost_basis": round(cost, 2),
                "market_value": round(mv, 2),
                "unrealized_pl": round(mv - cost, 2),
                "unrealized_pct": round((mv / cost - 1.0) * 100, 2) if cost else None,
                "day_pl": round(day_pl, 2) if day_pl is not None else None,
            }
        )

    pl = total_mv - total_cost
    for r in rows:
        r["weight"] = round((r["market_value"] / total_mv) * 100, 2) if total_mv else None
        r["attribution"] = (
            round(r["unrealized_pl"] / total_cost * 100, 2) if total_cost else None
        )

    return {
        "rows": rows,
        "base_currency": base_currency,
        "totals": {
            "cost_basis": round(total_cost, 2),
            "market_value": round(total_mv, 2),
            "unrealized_pl": round(pl, 2),
            "unrealized_pct": round(pl / total_cost * 100, 2) if total_cost else None,
            "day_pl": round(day_cost, 2),
            "n_positions": sum(1 for r in rows if "error" not in r),
            "quoted_at": time.strftime("%H:%M:%S"),
        },
    }


@app.post("/api/portfolio/backtest")
def api_portfolio(req: PortfolioRequest):
    """Multi-symbol portfolio backtest with rebalancing."""
    if not req.symbols:
        raise HTTPException(status_code=400, detail="Provide at least one symbol.")
    dfs = load_universe_dfs(req.symbols, req.start, req.end, auto_fetch=True)
    if not dfs:
        raise HTTPException(status_code=404, detail="No downloadable data for the requested symbols.")
    cfg = PortfolioConfig(
        symbols=req.symbols,
        strategy=req.strategy,
        strategy_params=req.strategy_params,
        start=req.start,
        end=req.end,
        initial_capital=req.initial_capital,
        weights=req.weights,
        rebalance=req.rebalance,
        commission_pct=req.commission_pct,
        slippage_bps=req.slippage_bps,
        sizing_mode=req.sizing_mode,
        sizing_params=req.sizing_params,
        risk_params=req.risk_params,
    )
    try:
        result = run_portfolio(dfs, cfg)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _record_user_experiment(
        "portfolio_backtest",
        {"symbol": ",".join(req.symbols), "strategy": req.strategy, "strategy_params": req.strategy_params},
        result,
    )
    return result


@app.post("/api/basket/diversified")
def api_diversified(req: BasketRequest):
    """Construct a momentum-ranked, low-correlation basket from the cache."""
    syms = req.symbols or cache.cached_symbols()
    if not syms:
        raise HTTPException(status_code=404, detail="No symbols cached yet.")
    dfs = load_universe_dfs(syms, "2015-01-01", date.today().isoformat(), auto_fetch=False)
    try:
        return build_diversified_basket(
            dfs, n=req.count, lookback=req.lookback, momentum_window=req.momentum_window
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/quotes")
def api_quotes(payload: dict):
    """Live quote board (yfinance fast_info) for arbitrary symbols."""
    symbol = str(payload.get("symbol", "")).strip().upper()
    symbols = payload.get("symbols") or ([symbol] if symbol else [])
    symbols = [s.strip().upper() for s in symbols if s and s.strip()]
    if not symbols:
        raise HTTPException(status_code=400, detail="Provide 'symbol' or 'symbols'.")
    return {"quotes": get_quotes(symbols)}


@app.get("/api/macro/snapshot")
def api_macro_snapshot():
    """Macro + sentiment gauges: FRED series + CNN Fear & Greed (cached, never 500)."""
    # Lazy imports so the endpoint loads even if optional deps are missing;
    # per-series errors are inline, never 500.
    try:
        from .data.fred import macro_snapshot

        macro = macro_snapshot()
    except Exception as exc:  # noqa: BLE001
        macro = {"error": str(exc)}
    try:
        from .data.sentiment_gauge import fear_greed

        fg = fear_greed()
    except Exception as exc:  # noqa: BLE001
        fg = {"error": str(exc)}
    return {"macro": macro, "fear_greed": fg}


@app.post("/api/runs")
def save_run(req: RunSaveRequest):
    run_id = runstore.save(
        {
            "symbol": req.symbol,
            "benchmark_symbol": req.benchmark_symbol,
            "data_coverage": req.data_coverage,
            "strategy": req.strategy,
            "strategy_params": req.strategy_params,
            "start": req.start,
            "end": req.end,
            "metrics": req.metrics,
            "name": req.name,
            "equity": req.equity,
        }
    )
    return {"id": run_id}


@app.get("/api/runs")
def list_runs(limit: int = Query(200, ge=1, le=1000)):
    """Saved backtest runs (store order preserved; capped via ``limit``, hard
    ceiling 1000 — ops hardening sweep)."""
    return {"runs": runstore.list()[:limit]}


@app.get("/api/runs/{run_id}")
def get_run(run_id: str):
    record = runstore.load(run_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    return record


@app.delete("/api/runs/{run_id}")
def delete_run(run_id: str):
    if not runstore.delete(run_id):
        raise HTTPException(status_code=404, detail="Run not found.")
    return {"ok": True}


# ---------- Strategy library ----------


def _strategy_entry(req: StrategySaveRequest) -> dict:
    return {
        "name": req.name or (req.symbol or ",".join(req.symbols) or "untitled"),
        "kind": req.kind,
        "symbol": req.symbol,
        "symbols": req.symbols,
        "strategy": req.strategy,
        "strategy_params": req.strategy_params,
        "weights": req.weights,
        "rebalance": req.rebalance,
        "start": req.start,
        "end": req.end,
        "initial_capital": req.initial_capital,
        "commission_pct": req.commission_pct,
        "slippage_bps": req.slippage_bps,
    }


@app.post("/api/symbols/resolve")
def resolve_symbol(payload: dict):
    """Return cached-or-universe metadata for an arbitrary symbol."""
    symbol = str(payload.get("symbol", "")).strip().upper()
    if not symbol:
        raise HTTPException(status_code=400, detail="Symbol required.")
    from .engine.symbols import lookup, search

    hits = search(symbol)
    uni = universe.build_universe()
    return {
        "symbol": symbol,
        "cached": cache.exists(symbol),
        "selected": lookup(symbol, uni),
        "matches": hits,
    }


# ---------------------------------------------------------------------------
# Research Agent endpoints
# ---------------------------------------------------------------------------

agent_cfg = AgentConfig()
agent_store = SessionStore()
agent_scheduler = JobScheduler(agent_cfg)

# per-session run lock (#4): prevents double-starting the same session
_run_locks: dict[str, threading.Lock] = {}
_run_locks_guard = threading.Lock()
_session_pool: ThreadPoolExecutor | None = None


def _max_concurrent_sessions() -> int:
    raw = os.environ.get("AXIOM_MAX_CONCURRENT_SESSIONS", "").strip()
    if raw:
        try:
            return max(1, min(64, int(raw)))
        except ValueError:
            pass
    return 20


def _session_executor() -> ThreadPoolExecutor:
    """Return the lazy process-wide bounded pool for background agent sessions."""
    global _session_pool
    with _run_locks_guard:
        if _session_pool is None:
            _session_pool = ThreadPoolExecutor(
                max_workers=_max_concurrent_sessions(),
                thread_name_prefix="axiom-session",
            )
        return _session_pool


def _session_lock(sid: str) -> threading.Lock:
    with _run_locks_guard:
        lock = _run_locks.get(sid)
        if lock is None:
            lock = threading.Lock()
            _run_locks[sid] = lock
        return lock


def _start_session(sid: str) -> bool:
    """Try to start a session run. Returns False if it's already running."""
    lock = _session_lock(sid)
    if not lock.acquire(blocking=False):
        return False
    try:
        _session_executor().submit(_release_after_run, lock, sid)
        return True
    except Exception:  # noqa: BLE001
        lock.release()
        raise


def _release_after_run(lock: threading.Lock, sid: str) -> None:
    try:
        run_agent(agent_cfg, agent_store, sid)
    finally:
        lock.release()


def _start_panel(sid: str) -> bool:
    """Try to start a multi-model panel run (#4). False if already running."""
    from .agent.panel import run_panel

    lock = _session_lock(sid)
    if not lock.acquire(blocking=False):
        return False
    try:
        threading.Thread(
            target=_release_after_panel, args=(lock, sid, run_panel), daemon=True
        ).start()
        return True
    except Exception:  # noqa: BLE001
        lock.release()
        raise


def _release_after_panel(lock: threading.Lock, sid: str, fn) -> None:
    try:
        fn(agent_store, sid)
    finally:
        lock.release()


def _start_dag(plan_id: str, run_id: str) -> bool:
    """Try to start a DAG plan run (P1-1). False if this plan is already running."""
    lock = _session_lock(f"dag:{plan_id}")
    if not lock.acquire(blocking=False):
        return False
    try:
        threading.Thread(
            target=_release_after_dag, args=(lock, plan_id, run_id), daemon=True
        ).start()
        return True
    except Exception:  # noqa: BLE001
        lock.release()
        raise


def _release_after_dag(lock: threading.Lock, plan_id: str, run_id: str) -> None:
    try:
        from .agent.plan_executor import dag_store, execute_plan
        from .agent.plan_schema import PlanSpec

        doc = dag_store().get_plan(plan_id)
        if doc is None:
            return
        plan = PlanSpec.from_dict(doc.get("plan") or {})
        sid = agent_store.create(
            {
                "title": f"DAG run: {plan.title}",
                "objective": f"Plan-as-Contract execution of DAG plan {plan_id}.",
                "symbols": [],
                "strategies": [],
                "context": "",
                "kind": "dag",
                "schedule": {"enabled": False},
            }
        )
        agent_store.update(sid, status="running")
        try:
            execute_plan(
                plan,
                store=agent_store,
                session_id=sid,
                run_id=run_id,
                dagstore=dag_store(),
                plan_id=plan_id,
            )
            agent_store.update(sid, status="done")
        except Exception as exc:  # noqa: BLE001
            agent_store.update(sid, status="error")
            dag_store().save_run({"run_id": run_id, "plan_id": plan_id, "status": "error",
                                  "error": str(exc), "artifacts": {}, "hashes": {}})
    finally:
        lock.release()


@app.get("/api/shares/{share_id}")
def api_share_get(share_id: str):
    """Fetch a shared read-only research report by share id.
    Returns {id, ts, title, report, critique, provider}; 404 if not found."""
    from .agent.shares import share_store

    share = share_store().get(share_id)
    if share is None:
        raise HTTPException(status_code=404, detail="Share not found.")
    return share






@app.get("/api/experiments")
def api_experiments(request: Request, symbol: str = "", strategy: str = "", metric: str = "sharpe",
                    limit: int = Query(200, ge=1, le=1000),
                    source: str = "", start: str = "", end: str = ""):
    """Experiment store (#48): browse recorded results. `source` filters to
    'agent' (LLM runs) or 'user' (UI/API runs); `start`/`end` (YYYY-MM-DD)
    filter by when the experiment was recorded; ``limit`` is capped (hard
    ceiling 1000 — ops hardening sweep). Scoped to the caller's partition."""
    from .agent.experiments import experiment_store

    store = experiment_store()
    scope = _current_scope(request) or None
    src = source.strip() or None
    if src not in ("agent", "user"):
        src = None
    from_ts = _date_to_ts(start) if start else None
    to_ts = _date_to_ts(end, day_end=True) if end else None
    if metric:
        best = store.best(metric=metric, limit=limit, source=src, from_ts=from_ts, to_ts=to_ts, scope=scope)
        return {"experiments": best, "stats": store.stats(), "metric": metric, "source": src,
                "from": start or None, "to": end or None}
    return {
        "experiments": store.list(symbol=symbol or None, strategy=strategy or None, source=src,
                                  limit=limit, from_ts=from_ts, to_ts=to_ts, scope=scope),
        "stats": store.stats(),
        "source": src,
        "from": start or None,
        "to": end or None,
    }


@app.get("/api/experiments/stats")
def api_experiments_stats():
    """Experiment-store aggregates: totals by tool, symbol and source.
    Returns {n, by_tool, by_symbol, by_source, last_ts}."""
    from .agent.experiments import experiment_store

    return experiment_store().stats()


@app.delete("/api/experiments")
def api_experiments_clear(source: str = ""):
    """Bulk-clear the experiment store (optionally only one `source`). Useful
    to wipe scripted/test runs that land in the 'user' bucket."""
    from .agent.experiments import experiment_store

    src = source.strip() or None
    if src not in ("agent", "user"):
        src = None
    removed = experiment_store().clear(source=src)
    return {"removed": removed, "source": src}


@app.delete("/api/experiments/{eid}")
def api_experiments_delete(eid: str):
    """Delete one recorded experiment by id; 404 if not found."""
    from .agent.experiments import experiment_store

    if not experiment_store().delete(eid):
        raise HTTPException(status_code=404, detail="Experiment not found.")
    return {"ok": True}


def _redact_keys(obj):
    """Deep-redact any api_key-like values before they reach the UI (#4)."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("api_key", "key") and isinstance(v, str):
                out[k] = ""
            else:
                out[k] = _redact_keys(v)
        return out
    if isinstance(obj, list):
        return [_redact_keys(v) for v in obj]
    return obj


def _evidence_step(st: dict) -> dict:
    """One tool step in audit-trail form: stable id + truncated args/result
    summaries + source URLs. JSON-safe (native types only)."""
    from .agent.store import step_sources

    args = st.get("args") or {}
    try:
        args_text = json.dumps(_redact_keys(args), default=str, sort_keys=True)
    except (TypeError, ValueError):
        args_text = str(args)
    if len(args_text) > 300:
        args_text = args_text[:297] + "..."
    summary = str(st.get("summary") or "")
    if len(summary) > 800:
        summary = summary[:797] + "..."
    try:
        dur = round(float(st["duration_s"]), 2) if st.get("duration_s") is not None else None
    except (TypeError, ValueError):
        dur = None
    t = st.get("time", st.get("ts"))
    try:
        t = float(t) if t is not None else None
    except (TypeError, ValueError):
        t = None
    return {
        "step_id": str(st.get("step_id") or ""),
        "index": st.get("index"),
        "time": t,
        "tool": str(st.get("tool") or ""),
        "ok": bool(st.get("ok", True)),
        "duration_s": dur,
        "args_summary": args_text,
        "result_summary": summary,
        "sources": step_sources(st),
    }




@app.get("/api/activity")
def api_activity(limit: int = Query(500, ge=1, le=5000)):
    """Unified activity log — every persistent activity source aggregated into one
    chronological feed (newest first). Sources: research sessions (events + tool
    steps), connectivity probes, alert fired/created, experiments (agent+user),
    journal trades, research plans, saved runs, live blotter orders, plus a
    system generation marker. Each entry: {id, ts, category, type, level, title,
    detail, meta, link}. Returns {entries, stats}. All entries are JSON-safe and
    the call never 500s — each source is isolated."""
    from .activity import collect_activity

    return collect_activity(limit=limit)


def _freshness_summary() -> dict:
    """How many cached symbols are up-to-date vs stale, per the policy."""
    symbols = cache.cached_symbols()
    fresh = 0
    stale = 0
    for sym in symbols:
        if market_hours.should_refresh_daily(cache.last_fetch(sym), cache.last_bar_date(sym)):
            stale += 1
        else:
            fresh += 1
    return {"symbols_cached": len(symbols), "fresh": fresh, "stale": stale}


@app.get("/api/meta")
def api_meta():
    """App metadata: version, data source, cache dir, universe/strategy counts.
    Returns {app, version, data_source, cache_dir, universe_size, strategies,
    freshness}."""
    return {
        "app": "Axiom Trading Desk",
        "version": APP_VERSION,
        "data_source": (
            "Yahoo Finance + stooq fallback" if _stooq_available()
            else "Yahoo Finance (free, yfinance)"
        ),
        "cache_dir": str(cache.root),
        "universe_size": len(universe.build_universe()),
        "strategies": len(strategies.list_strategies()),
        "freshness": _freshness_summary(),
    }


_alert_checker = None  # set at startup (ops hardening: stopped on shutdown)
_verifier_daemon = None  # nightly verifier timer (P0-3; None when flag off)


def _verifier_enabled() -> bool:
    """Flag gate for the nightly verifier (P0-3). Testable seam: tests patch
    AXIOM_VERIFY_ENABLED and call this / _start_verifier_daemon."""
    try:
        from .agent.verifier import is_enabled

        return bool(is_enabled())
    except Exception:  # noqa: BLE001
        return False


def _start_verifier_daemon():
    """Spawn the daily verifier timer when enabled; None when flag off."""
    global _verifier_daemon
    try:
        if not _verifier_enabled():
            return None
        from .agent.verifier import start_verifier_daemon

        _verifier_daemon = start_verifier_daemon()
        return _verifier_daemon
    except Exception:  # noqa: BLE001
        log.exception("Failed to start verifier daemon")
        return None


async def _start_agent_scheduler() -> None:
    global _alert_checker
    # Startup config validation (secrets hygiene): log-only by default;
    # AXIOM_CONFIG_STRICT=1 turns error-level diagnostics into a boot failure.
    run_startup_validation(log, base_origins=_BASE_CORS_ORIGINS)
    # Application database (the transactional store): make sure the schema
    # exists before anything touches auth, settings or the experiment log. A
    # misconfigured AXIOM_DATABASE_URL fails here, not on the first request.
    from .core import db

    try:
        log.info("database ready at %s (schema v%d)", db.init_db(), db.CURRENT_SCHEMA_VERSION)
    except db.UnsupportedDatabaseError:
        raise  # cannot serve an unimplemented backend: fail loudly at boot
    except Exception:  # noqa: BLE001
        log.exception("database init failed; SQLite-backed features may be unavailable")
    recovered = agent_store.recover_stale()
    if recovered:
        log.warning("Marked %d stale sessions as interrupted (#4): %s", len(recovered), recovered)
    try:
        from .engine.plugins import load_strategy_plugins

        plugins = load_strategy_plugins()
        if plugins:
            log.info("Loaded strategy plugins: %s", plugins)
    except Exception:  # noqa: BLE001
        log.exception("Failed to load strategy plugins")
    # Jobs (P2): the ONLY owner of a schedule now. Import any legacy per-session
    # `every_hours` schedule exactly once, then start the loop. The old scheduler is gone,
    # because two owners of a schedule is how a brief runs twice.
    try:
        from .jobs.legacy import import_session_schedules
        from .jobs.store import job_store

        import_session_schedules(job_store(), agent_store)
    except Exception:  # noqa: BLE001 — a migration failure must not block boot
        log.exception("Could not import legacy session schedules")
    agent_scheduler.start()
    try:
        _start_verifier_daemon()
        if _verifier_daemon is not None:
            log.info("Nightly verifier daemon started (P0-3)")
    except Exception:  # noqa: BLE001
        log.exception("Failed to start verifier daemon")
    try:
        from .data.alerts import AlertChecker, alert_store

        _alert_checker = AlertChecker(alert_store())
        _alert_checker.start()
        log.info("Alert checker started (#46)")
    except Exception:  # noqa: BLE001
        log.exception("Failed to start alert checker")
    # Q4-2: long polling is the no-public-URL Telegram transport. Opt-in because it starts a
    # network thread; the endpoint's manual pass works without it.
    try:
        from . import notify_poll

        if notify_poll.start():
            log.info("Telegram long polling started")
    except Exception:  # noqa: BLE001
        log.exception("Failed to start Telegram long polling")


async def _stop_background_threads() -> None:
    """Graceful shutdown (ops hardening): signal the scheduler and alert-checker
    loops to stop. Both run daemon threads, so uvicorn exits even if a loop is
    mid-tick; stop() only shortens the wait."""
    for name, stoppable in (("alert-checker", _alert_checker), ("agent-scheduler", agent_scheduler)):
        try:
            if stoppable is not None:
                stoppable.stop()
                log.info("%s stopped", name)
        except Exception:  # noqa: BLE001 — shutdown must never hang on one component
            log.exception("Failed to stop %s", name)
    try:
        from .agent.verifier import stop_verifier_daemon

        stop_verifier_daemon()
        log.info("verifier-daemon stopped")
    except Exception:  # noqa: BLE001
        log.exception("Failed to stop verifier-daemon")
    try:
        from . import notify_poll

        notify_poll.stop()
    except Exception:  # noqa: BLE001
        log.exception("Failed to stop Telegram long polling")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    await _start_agent_scheduler()
    try:
        from .core.demo_seed import seed_demo_showcase

        seed_demo_showcase()
    except Exception:  # noqa: BLE001
        log.exception("Failed to seed demo showcase")
    try:
        yield
    finally:
        await _stop_background_threads()


app.router.lifespan_context = _lifespan


@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc):
    """Backstop for exceptions raised above the RequestIdMiddleware stack:
    stable, information-lean 500 body + X-Request-ID (ops hardening)."""
    log.exception("Unhandled error on %s %s", request.method, request.url.path)
    rid = current_request_id()
    return JSONResponse(
        status_code=500,
        content=error_payload(rid),
        headers={REQUEST_ID_HEADER: rid},
    )







