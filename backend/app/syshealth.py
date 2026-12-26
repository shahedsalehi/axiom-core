"""System health endpoint (feature: one-call status of the whole desk).

GET /api/system/health assembles uptime, market-data freshness, connectivity,
paper/broker and scheduler status — never 500, always JSON-safe.
"""

from __future__ import annotations

import json
import math
import time
from datetime import date, datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Request

_START = time.time()

router = APIRouter(prefix="/api/system")

# Paths — exposed for tests to monkeypatch (like test_events.py does with tmp_path)
META_PATH = Path(__file__).resolve().parent.parent / "data_cache" / "raw" / "_meta.json"
PAPER_PATH = Path(__file__).resolve().parent.parent / "data_cache" / "paper.json"
# Connectivity and scheduler paths are resolved via imports, but keep dir constants
CONNECTIVITY_LOG_DIR = Path(__file__).resolve().parent.parent / "data_cache" / "connectivity"


def _f(v):
    try:
        if v is None:
            return None
        f = float(v)
        if f != f or f in (math.inf, -math.inf):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _parse_meta() -> dict:
    """Read _meta.json at request time, never 500."""
    try:
        if not META_PATH.exists():
            return {}
        raw = json.loads(META_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return raw
    except Exception:
        return {}


def _data_section(now: float) -> dict:
    meta = _parse_meta()
    per_symbol: dict[str, dict] = {}
    stale_symbols: list[str] = []
    # Also use naive date for comparison
    today = date.today()

    for sym, info in meta.items():
        if not isinstance(info, dict):
            continue
        last_bar = info.get("last_bar")
        last_fetch = info.get("last_fetch")
        # age_hours of last_fetch
        age_hours = None
        try:
            if last_fetch is not None:
                lf = float(last_fetch)
                age_hours = round((now - lf) / 3600.0, 2)
        except (TypeError, ValueError):
            age_hours = None
        # stale detection: >72h since last_bar date
        is_stale = False
        if last_bar:
            try:
                # last_bar is YYYY-MM-DD
                d = datetime.fromisoformat(str(last_bar)).date()
                # simple rule: >72h => diff >3 days
                delta_days = (today - d).days
                # Also consider using now_dt for UTC
                # Use the larger diff to be safe
                if delta_days > 3:
                    is_stale = True
                else:
                    # also check hours precisely: parse as midnight UTC
                    try:
                        dt = datetime.fromisoformat(str(last_bar)).replace(tzinfo=timezone.utc)
                        hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
                        if hours > 72:
                            is_stale = True
                    except Exception:
                        pass
            except Exception:
                pass
        if is_stale:
            stale_symbols.append(str(sym))
        per_symbol[str(sym)] = {
            "last_bar": str(last_bar) if last_bar is not None else None,
            "age_hours": _f(age_hours) if age_hours is not None else None,
        }
        # include source if present (optional, JSON-safe)
        # but spec says per_symbol {last_bar, age_hours}, keep minimal + source if available
        src = info.get("source")
        if src is not None:
            per_symbol[str(sym)]["source"] = str(src)

    return {
        "symbols_cached": len(per_symbol),
        "stale_symbols": sorted(stale_symbols),
        "per_symbol": per_symbol,
    }


def _connectivity_section() -> dict:
    try:
        from .data.connectivity import get_monitor

        mon = get_monitor()
        if mon is None:
            return {"reachable": None, "state": "unknown"}
        # Use status() to avoid forced network probe; throttle would probe
        try:
            st = mon.status()
        except Exception:
            st = {}
        out: dict = {}
        # include reachable, state, latency_ms if present
        if "reachable" in st:
            out["reachable"] = st.get("reachable")
        else:
            out["reachable"] = None
        if "state" in st:
            out["state"] = st.get("state")
        else:
            out["state"] = "unknown"
        # latency_ms may be at top-level or nested
        lat = st.get("latency_ms")
        if lat is not None:
            out["latency_ms"] = _f(lat)
        # also include latency.min/mean if present for completeness
        if "latency" in st and isinstance(st["latency"], dict):
            out["latency"] = st["latency"]
        # include last_check/last_success if present
        if st.get("last_check") is not None:
            out["last_check"] = _f(st.get("last_check"))
        if st.get("last_success") is not None:
            out["last_success"] = _f(st.get("last_success"))
        return out
    except Exception as exc:
        return {"reachable": None, "state": "unknown", "error": str(exc)[:200]}


def _paper_section(now: float) -> dict:
    out: dict = {}
    # mtime -> last_update age
    try:
        if PAPER_PATH.exists():
            mtime = PAPER_PATH.stat().st_mtime
            out["exists"] = True
            out["last_update"] = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
            out["age_hours"] = round((now - mtime) / 3600.0, 2)
            # count entries if parseable
            try:
                data = json.loads(PAPER_PATH.read_text(encoding="utf-8"))
                entries = data.get("entries") if isinstance(data, dict) else None
                if isinstance(entries, list):
                    out["entries"] = len(entries)
            except Exception:
                pass
        else:
            out["exists"] = False
            out["age_hours"] = None
    except Exception:
        out["exists"] = False
        out["age_hours"] = None

    # Alpaca paper client configured check — never print keys
    try:
        # primary source: brokers / data.alpaca
        configured = False
        try:
            from .data.alpaca import make_client

            client = make_client(paper=True)
            configured = bool(getattr(client, "configured", False))
        except Exception:
            # fallback via broker adapter
            try:
                from .brokers.alpaca import AlpacaBrokerAdapter

                adapter = AlpacaBrokerAdapter(paper=True)
                configured = bool(getattr(adapter, "configured", False))
            except Exception:
                configured = False
        out["configured"] = bool(configured)
    except Exception:
        out["configured"] = False
    return out


def _scheduler_section() -> dict:
    """Job scheduler status (P2): counts, the next fire, and the last finished run.

    Reads the job store, not sessions: since P2 the scheduler owns every schedule, and the
    legacy ``brief.schedule`` field is a migration artefact. ``enabled_schedules`` is kept
    as an alias of the enabled-job count so an existing dashboard key does not vanish.
    """
    try:
        from .jobs.store import job_store

        store = job_store()
        jobs = store.list(include_disabled=False)
        upcoming = [j["next_run_at"] for j in jobs if float(j.get("next_run_at") or 0) > 0]
        stats = store.stats()
        out: dict = {
            "jobs": stats["jobs"],
            "enabled_jobs": stats["enabled"],
            "enabled_schedules": stats["enabled"],  # legacy key, same number
            "runs": stats["runs"],
            "failed_runs": stats["failed_runs"],
        }
        if upcoming:
            nxt = min(upcoming)
            out["next_run"] = _f(nxt)
            try:
                out["next_run_iso"] = datetime.fromtimestamp(
                    float(nxt), tz=timezone.utc
                ).isoformat()
            except Exception:
                pass
        recent = store.recent_runs(1)
        if recent:
            run = recent[0]
            out["last_run"] = _f(run.get("started_at"))
            out["last_run_status"] = run.get("status", "")
            try:
                out["last_run_iso"] = datetime.fromtimestamp(
                    float(run.get("started_at") or 0), tz=timezone.utc
                ).isoformat()
            except Exception:
                pass
        return out
    except Exception as exc:
        return {"enabled_schedules": 0, "error": str(exc)[:200]}


@router.get("/health")
def api_system_health():
    """One-call status of the whole desk: uptime, data freshness, connectivity, paper/broker, scheduler."""
    now = time.time()
    uptime = now - _START
    # each section degrades gracefully, never 500
    try:
        data = _data_section(now)
    except Exception as exc:
        data = {"symbols_cached": 0, "stale_symbols": [], "per_symbol": {}, "error": str(exc)[:200]}
    try:
        connectivity = _connectivity_section()
    except Exception as exc:
        connectivity = {"reachable": None, "state": "unknown", "error": str(exc)[:200]}
    try:
        paper = _paper_section(now)
    except Exception as exc:
        paper = {"configured": False, "error": str(exc)[:200]}
    try:
        scheduler = _scheduler_section()
    except Exception as exc:
        scheduler = {"enabled_schedules": 0, "error": str(exc)[:200]}

    try:
        from .core import logbuffer

        logs = logbuffer.stats()
    except Exception as exc:  # noqa: BLE001 — a diagnostics section must never 500
        logs = {"enabled": False, "error": str(exc)[:200]}

    # keep enough precision so very fresh process still reports >0
    return {
        "uptime_seconds": round(float(uptime), 4) if uptime >= 0.001 else 0.001,
        "data": data,
        "connectivity": connectivity,
        "paper": paper,
        "scheduler": scheduler,
        "logs": logs,
    }


@router.get("/logs")
def api_system_logs(
    n: int = 200,
    level: str = "",
    logger: str = "",
    q: str = "",
    request: Request = None,  # type: ignore[assignment]
):
    """Read the in-process log ring: the traceback behind a failed background run.

    Newest last. `level` is a minimum (`warning` = warning and worse), `logger` is a
    prefix (`axiom.agent` catches its children), `q` is a case-insensitive substring
    over the message and the traceback. Lines are redacted before they are buffered, so
    this endpoint cannot publish a secret a provider echoed in an error body.

    Returns `{enabled, count, capacity, entries:[{ts, level, logger, message, exc}]}`.
    Empty `entries` is a normal answer when the ring is disabled (`AXIOM_LOG_RING=0`)
    or nothing has been logged since boot.
    """
    from .core import logbuffer
    from .main import require_admin

    require_admin(request, "Administrator access is required to read system logs.")
    buffered = logbuffer.entries(n, level=level, logger=logger, q=q)
    return {
        **logbuffer.stats(),
        "entries": buffered,
    }
