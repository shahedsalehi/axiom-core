"""Nightly verifier daemon (P0-3): re-lint recent research sessions.

Re-checks every ``done`` session from the last N hours with the same
machinery the runner uses at write time:

- :func:`claimlinter.lint_report` — every numeric claim vs tool results
- :func:`provenance.analyze_provenance` — sourced vs unsourced numbers
- evidence coverage — every trade-plan idea needs an evidence trail
  (inline reimplementation of the ``flag_missing_evidence`` rule from
  ``agent/morning.py``; deliberately NOT importing P0-5 files so this
  module works on main alone).

A session FAILS when any of these hold:

- ``metric_ungrounded_count > 0`` (a metric claim traces to no tool result)
- ``grounded_share < AXIOM_VERIFY_GROUNDED_THRESHOLD`` (default 0.85)
- evidence is missing for at least one trade-plan idea

Each failing session records one knowledge learning
(``kind="verifier"``, ``origin="verifier"``) with 24h dedup on
``(source_session, metric_ungrounded_count)``.

Flag-gated: all knobs come from ``AXIOM_VERIFY_*`` env vars and work
without P0-1/P0-2. Pure + testable: every function takes explicit
``store``/``knowledge``/``root`` arguments so tests use tmp dirs.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any

from ..core.io_utils import atomic_write_json

log = logging.getLogger("axiom.agent.verifier")

ENV_ENABLED = "AXIOM_VERIFY_ENABLED"
ENV_HOUR = "AXIOM_VERIFY_HOUR"
ENV_WEBHOOK_URL = "AXIOM_VERIFY_WEBHOOK_URL"
ENV_GROUNDED_THRESHOLD = "AXIOM_VERIFY_GROUNDED_THRESHOLD"

DEFAULT_GROUNDED_THRESHOLD = 0.85
DEFAULT_HOUR = 3
DEFAULT_ROOT = (
    Path(__file__).resolve().parent.parent.parent / "data_cache" / "agent" / "verifier"
)
COUNTERS_NAME = "_counters.json"
DEDUP_WINDOW_S = 24 * 3600
FAIL_RATE_ALERT = 0.3


# ---------------------------------------------------------------------------
# Env / config helpers (independent of P0-1/P0-2; Settings in core/config is
# the canonical reader, these are the flag-gated fallbacks tests patch).
# ---------------------------------------------------------------------------


def _parse_boolish(raw: str | None) -> bool | None:
    v = (raw or "").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return None


def is_enabled() -> bool:
    """True only when AXIOM_VERIFY_ENABLED is an explicit truthy value."""
    try:
        from ..core.config import load_settings

        return bool(load_settings().verify_enabled)
    except Exception:  # noqa: BLE001 — config must never break the gate
        return _parse_boolish(os.getenv(ENV_ENABLED)) is True


def grounded_threshold() -> float:
    """AXIOM_VERIFY_GROUNDED_THRESHOLD, clamped to [0, 1] (default 0.85)."""
    try:
        from ..core.config import load_settings

        v = float(load_settings().verify_grounded_threshold)
    except Exception:  # noqa: BLE001
        try:
            v = float((os.getenv(ENV_GROUNDED_THRESHOLD) or "").strip())
        except (TypeError, ValueError):
            return DEFAULT_GROUNDED_THRESHOLD
    try:
        v = float(v)
    except (TypeError, ValueError):
        return DEFAULT_GROUNDED_THRESHOLD
    if v != v:  # NaN
        return DEFAULT_GROUNDED_THRESHOLD
    return max(0.0, min(1.0, v))


def verify_hour() -> int:
    """AXIOM_VERIFY_HOUR in 0-23 (default 3); out-of-range wraps safely."""
    try:
        from ..core.config import load_settings

        return int(load_settings().verify_hour) % 24
    except Exception:  # noqa: BLE001
        try:
            return int((os.getenv(ENV_HOUR) or "").strip()) % 24
        except (TypeError, ValueError):
            return DEFAULT_HOUR


def webhook_url() -> str:
    """AXIOM_VERIFY_WEBHOOK_URL ("" = no alert delivery)."""
    try:
        from ..core.config import load_settings

        return str(load_settings().verify_webhook_url or "").strip()
    except Exception:  # noqa: BLE001
        return (os.getenv(ENV_WEBHOOK_URL) or "").strip()


# ---------------------------------------------------------------------------
# Evidence coverage (inline flag_missing_evidence rule — no P0-5 dependency)
# ---------------------------------------------------------------------------

_INLINE_REF_RE = re.compile(
    r"\[(?:backtest|sweep|walk[-_ ]?forward|significance|regimes?|news|sentiment):[^\]]+\]",
    re.IGNORECASE,
)


def evidence_coverage(report: str, trade_plan: list[dict] | None) -> dict[str, Any]:
    """Which trade-plan ideas lack an evidence trail.

    An idea counts as covered when its symbol appears in an
    ``**Evidence Trail for SYM:**`` block (parsed via
    ``morning.extract_evidence_trails``) OR in an inline reference like
    ``[backtest:SPY@15y]``. Mirrors ``morning.flag_missing_evidence`` without
    importing P0-5 files. JSON-safe; never raises.
    """
    try:
        plan = list(trade_plan or [])
    except Exception:  # noqa: BLE001
        plan = []
    if not plan:
        return {
            "ideas": 0,
            "trails": 0,
            "missing": [],
            "missing_count": 0,
            "covered": True,
        }
    try:
        from .morning import extract_evidence_trails
    except Exception:  # noqa: BLE001
        extract_evidence_trails = None  # type: ignore
    try:
        trails = extract_evidence_trails(report or "") if extract_evidence_trails else []
    except Exception:  # noqa: BLE001
        trails = []
    trailed = set()
    for t in trails or []:
        try:
            sym = str((t or {}).get("ticker") or "").strip().upper()
            if sym:
                trailed.add(sym)
        except Exception:  # noqa: BLE001
            continue
    missing: list[str] = []
    text = report or ""
    for idea in plan:
        try:
            if not isinstance(idea, dict):
                continue
            sym = str(idea.get("symbol") or "").strip().upper()
            if not sym or sym in trailed:
                continue
            if re.search(
                r"\[(?:backtest|news|sentiment|walk[-_ ]?forward|regimes?):[^\]]*\b"
                + re.escape(sym)
                + r"\b",
                text,
                re.IGNORECASE,
            ):
                continue
            missing.append(sym)
        except Exception:  # noqa: BLE001
            continue
    missing = sorted(set(missing))
    return {
        "ideas": len(plan),
        "trails": len(trails or []),
        "missing": missing,
        "missing_count": len(missing),
        "covered": not missing,
    }


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


def _decide(
    lint: dict[str, Any] | None,
    evidence: dict[str, Any] | None,
    threshold: float,
) -> tuple[bool, list[str]]:
    """Failed when a metric claim is ungrounded, grounded_share is under the
    threshold (or unavailable), or evidence is missing. Returns
    ``(failed, failed_checks)`` where checks are drawn from
    ``{"lint", "grounded_share", "evidence"}``."""
    lint = lint or {}
    evidence = evidence or {}
    failed_checks: list[str] = []
    try:
        metric_ungrounded = int(lint.get("metric_ungrounded_count") or 0)
    except (TypeError, ValueError):
        metric_ungrounded = 0
    if metric_ungrounded > 0:
        failed_checks.append("lint")
    share = lint.get("grounded_share")
    try:
        share_f = None if share is None else float(share)
    except (TypeError, ValueError):
        share_f = None
    if share_f is None:
        # No tool results to verify against (or no numeric claims at all
        # with an error payload): lint-only sessions with zero numbers are
        # fine, but a report WITH numbers and nothing to check them against
        # cannot be called grounded.
        try:
            total = int(lint.get("ungrounded_count") or 0) + int(lint.get("grounded") or 0)
        except (TypeError, ValueError):
            total = 0
        if total > 0 or lint.get("error"):
            if "lint" not in failed_checks:
                failed_checks.append("grounded_share")
        elif lint.get("verdict", "").startswith("No tool results"):
            if "lint" not in failed_checks:
                failed_checks.append("grounded_share")
    elif share_f < float(threshold):
        if "grounded_share" not in failed_checks:
            failed_checks.append("grounded_share")
    try:
        if not evidence.get("covered", True):
            failed_checks.append("evidence")
    except Exception:  # noqa: BLE001
        failed_checks.append("evidence")
    return (bool(failed_checks), failed_checks)


def verify_session(
    session: dict[str, Any] | None,
    threshold: float | None = None,
) -> dict[str, Any]:
    """Re-verify one finished session. Pure; never raises.

    Returns ``{session_id, lint, provenance, evidence, failed,
    failed_checks, verdict}`` — all JSON-safe.
    """
    thr = float(threshold) if threshold is not None else grounded_threshold()
    session = session or {}
    sid = str(session.get("id") or "")
    report = str(session.get("report") or "")
    steps = session.get("steps") or []
    if not isinstance(steps, list):
        steps = []
    tool_calls = session.get("tool_calls") or []
    if not isinstance(tool_calls, list):
        tool_calls = []
    trade_plan = session.get("trade_plan") or []
    if not isinstance(trade_plan, list):
        trade_plan = []
    try:
        from .claimlinter import lint_report

        lint: dict[str, Any] = dict(lint_report(report, steps) or {})
    except Exception as exc:  # noqa: BLE001
        lint = {"error": f"lint failed: {exc}", "grounded_share": None,
                "grounded": 0, "ungrounded_count": 0,
                "metric_ungrounded_count": 0}
    try:
        from .provenance import analyze_provenance

        prov: dict[str, Any] = dict(
            analyze_provenance(
                report,
                tool_calls,
                model=str(session.get("provider") or ""),
                steps=steps,
            )
            or {}
        )
    except Exception as exc:  # noqa: BLE001
        prov = {"error": f"provenance failed: {exc}", "total_numbers": 0,
                "sourced": 0, "unsourced": 0}
    try:
        evidence = dict(evidence_coverage(report, trade_plan) or {})
    except Exception as exc:  # noqa: BLE001
        evidence = {"error": f"evidence failed: {exc}", "covered": False,
                    "missing": [], "missing_count": 0, "ideas": 0, "trails": 0}
    failed, failed_checks = _decide(lint, evidence, thr)
    if failed:
        bits: list[str] = []
        if "lint" in failed_checks:
            bits.append(
                "{} metric claim(s) ungrounded".format(
                    lint.get("metric_ungrounded_count", 0)
                )
            )
        if "grounded_share" in failed_checks:
            bits.append(
                "grounded_share {} < {}".format(lint.get("grounded_share"), thr)
            )
        if "evidence" in failed_checks:
            bits.append(
                "missing evidence for {}".format(
                    ", ".join(evidence.get("missing") or []) or "?"
                )
            )
        verdict = "FAIL: " + "; ".join(bits)
    else:
        verdict = "PASS: all numeric claims grounded and evidence present."
    return {
        "session_id": sid,
        "lint": json.loads(json.dumps(lint, default=str)),
        "provenance": json.loads(json.dumps(prov, default=str)),
        "evidence": json.loads(json.dumps(evidence, default=str)),
        "failed": failed,
        "failed_checks": failed_checks,
        "verdict": verdict,
    }


# ---------------------------------------------------------------------------
# Scan / report / counters
# ---------------------------------------------------------------------------


def scan_recent(
    hours: float = 24,
    store: Any | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Full ``done`` sessions updated within the last ``hours`` hours.

    ``store.list()`` returns summaries, so each candidate is re-loaded with
    ``store.get()`` for its report/steps. Corrupt docs read as missing and
    are skipped. Never raises.
    """
    try:
        hours_f = float(hours)
    except (TypeError, ValueError):
        hours_f = 24.0
    ts_now = float(now) if now is not None else time.time()
    try:
        if store is None:
            from .store import session_store

            store = session_store()
        summaries = store.list() or []
    except Exception:  # noqa: BLE001
        log.exception("verifier scan failed")
        return []
    out: list[dict[str, Any]] = []
    for s in summaries or []:
        try:
            if not isinstance(s, dict):
                continue
            if str(s.get("status") or "") != "done":
                continue
            ts = s.get("updated_at") or s.get("created_at") or 0
            try:
                ts_f = float(ts)
            except (TypeError, ValueError):
                continue
            if ts_f and (ts_now - ts_f) > hours_f * 3600:
                continue
            full = store.get(str(s.get("id") or ""))
            if isinstance(full, dict) and full.get("report"):
                out.append(full)
        except Exception:  # noqa: BLE001
            continue
    return out


def _verifier_dir(root: Path | str | None = None) -> Path:
    d = Path(root) if root is not None else DEFAULT_ROOT
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_daily_report(
    day: str,
    results: list[dict[str, Any]],
    root: Path | str | None = None,
) -> Path:
    """Atomically write ``YYYY-MM-DD.json`` with per-session verdicts. Never
    returns a partial file (temp + fsync + os.replace via atomic_write_json)."""
    d = _verifier_dir(root)
    day_s = str(day or date.today().isoformat())
    payload = {
        "day": day_s,
        "generated_at": time.time(),
        "scanned": len(results or []),
        "failed": sum(1 for r in (results or []) if (r or {}).get("failed")),
        "threshold": grounded_threshold(),
        "results": json.loads(json.dumps(results or [], default=str)),
    }
    dest = d / f"{day_s}.json"
    atomic_write_json(dest, payload, indent=2)
    return dest


def _counters_path(root: Path | str | None = None) -> Path:
    return _verifier_dir(root) / COUNTERS_NAME


def load_counters(root: Path | str | None = None) -> dict[str, Any]:
    """Prometheus-style counters backing /api/metrics. Never raises."""
    try:
        p = _counters_path(root)
        if not p.exists():
            return {"runs_total": 0, "failed_total": {}, "sessions_scanned": 0}
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"runs_total": 0, "failed_total": {}, "sessions_scanned": 0}
        failed = data.get("failed_total")
        return {
            "runs_total": int(data.get("runs_total") or 0),
            "failed_total": dict(failed) if isinstance(failed, dict) else {},
            "sessions_scanned": int(data.get("sessions_scanned") or 0),
        }
    except Exception:  # noqa: BLE001
        return {"runs_total": 0, "failed_total": {}, "sessions_scanned": 0}


def record_counters(
    scanned: int,
    failed_checks: list[str],
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Bump + atomically persist counters. Never raises."""
    try:
        counters = load_counters(root)
        counters["runs_total"] = int(counters.get("runs_total") or 0) + 1
        counters["sessions_scanned"] = int(counters.get("sessions_scanned") or 0) + int(
            scanned or 0
        )
        ft = counters.get("failed_total")
        if not isinstance(ft, dict):
            ft = {}
            counters["failed_total"] = ft
        for check in failed_checks or []:
            try:
                ft[str(check)] = int(ft.get(str(check)) or 0) + 1
            except (TypeError, ValueError):
                continue
        atomic_write_json(_counters_path(root), counters, indent=2)
        return counters
    except Exception:  # noqa: BLE001
        log.exception("verifier counters write failed")
        return load_counters(root)


# ---------------------------------------------------------------------------
# Knowledge learnings (24h dedup) + webhook alert
# ---------------------------------------------------------------------------


def _already_recorded(
    knowledge: Any, source_session: str, metric_count: int, now: float
) -> bool:
    """True when a verifier learning for this session+count exists <24h old."""
    try:
        items = knowledge.list(limit=200, kind="verifier")
    except TypeError:
        try:
            items = knowledge.list(limit=200)
        except Exception:  # noqa: BLE001
            return False
    except Exception:  # noqa: BLE001
        return False
    for it in items or []:
        try:
            if not isinstance(it, dict):
                continue
            if str(it.get("source_session") or "") != str(source_session):
                continue
            if str(it.get("origin") or "") not in ("", "verifier"):
                continue
            mc = it.get("metric_ungrounded_count")
            try:
                mc_i = int(mc) if mc is not None else None
            except (TypeError, ValueError):
                mc_i = None
            if mc_i is not None and mc_i != int(metric_count):
                continue
            try:
                ts = float(it.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if ts and (now - ts) < DEDUP_WINDOW_S:
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def record_learnings(
    results: list[dict[str, Any]],
    knowledge: Any | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """One ``kind="verifier"`` learning per failing session (24h dedup).

    Tags: ``lint`` when the lint/grounded_share checks failed, ``evidence``
    when evidence is missing. Returns the newly added items. Never raises.
    """
    ts_now = float(now) if now is not None else time.time()
    try:
        if knowledge is None:
            from .knowledge import knowledge_store

            knowledge = knowledge_store()
    except Exception:  # noqa: BLE001
        log.exception("verifier knowledge store unavailable")
        return []
    added: list[dict[str, Any]] = []
    for r in results or []:
        try:
            if not isinstance(r, dict) or not r.get("failed"):
                continue
            sid = str(r.get("session_id") or "")
            if not sid:
                continue
            lint = r.get("lint") or {}
            try:
                metric_count = int(lint.get("metric_ungrounded_count") or 0)
            except (TypeError, ValueError):
                metric_count = 0
            if _already_recorded(knowledge, sid, metric_count, ts_now):
                continue
            checks = r.get("failed_checks") or []
            tags: list[str] = []
            if "lint" in checks or "grounded_share" in checks:
                tags.append("lint")
            if "evidence" in checks:
                tags.append("evidence")
            evidence = r.get("evidence") or {}
            missing = ", ".join(evidence.get("missing") or [])
            text = (
                "Verifier: session {} failed ({}) — metric_ungrounded={} "
                "grounded_share={} evidence_missing=[{}].".format(
                    sid,
                    ",".join(checks) or "check",
                    metric_count,
                    lint.get("grounded_share"),
                    missing,
                )
            )[:1000]
            item = knowledge.add(
                text,
                source_session=sid,
                kind="verifier",
                tags=tags or ["lint"],
                origin="verifier",
                metric_ungrounded_count=metric_count,
            )
            added.append(item)
        except Exception:  # noqa: BLE001
            log.exception("verifier learning failed")
            continue
    return added


def maybe_alert(
    scanned: int, failed: int, webhook: str | None = None
) -> bool:
    """POST a summary webhook when failed/scanned >= 0.3. Never raises.

    Returns True when a POST was attempted and accepted.
    """
    try:
        url = str(webhook) if webhook is not None else webhook_url()
        url = (url or "").strip()
        if not url or not scanned:
            return False
        if (float(failed) / float(scanned)) < FAIL_RATE_ALERT:
            return False
        from ..data import http_client

        title = "Axiom verifier: {}/{} sessions failed".format(failed, scanned)
        message = (
            "Nightly verification failed {}/{} recent sessions "
            "(fail rate >= 30%). See data_cache/agent/verifier/ for details.".format(
                failed, scanned
            )
        )
        headers = {"Content-Type": "application/json"}
        if "discord.com" in url or "discordapp.com" in url:
            payload = {"content": f"**{title}**\n{message}", "username": "Axiom Verifier"}
        else:
            payload = {"title": title, "message": message,
                       "text": f"{title}\n{message}"}
        r = http_client.post(url, json=payload, headers=headers, timeout=10)
        return r.status_code in (200, 201, 204)
    except Exception as exc:  # noqa: BLE001
        log.warning("verifier webhook failed: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Full run (CLI + daemon share this)
# ---------------------------------------------------------------------------


def run_once(
    hours: float = 24,
    dry_run: bool = False,
    verbose: bool = False,
    store: Any | None = None,
    knowledge: Any | None = None,
    root: Path | str | None = None,
    day: str | None = None,
    threshold: float | None = None,
    webhook: str | None = None,
) -> dict[str, Any]:
    """Scan → verify → report → learnings → counters → alert.

    ``dry_run`` computes verdicts without writing reports, learnings,
    counters, or webhooks. Returns a JSON-safe summary. Never raises.
    """
    thr = float(threshold) if threshold is not None else grounded_threshold()
    try:
        sessions = scan_recent(hours=hours, store=store)
    except Exception:  # noqa: BLE001
        sessions = []
    results: list[dict[str, Any]] = []
    for s in sessions:
        try:
            results.append(verify_session(s, threshold=thr))
        except Exception:  # noqa: BLE001
            log.exception("verifier session check failed")
            continue
    failed = sum(1 for r in results if r.get("failed"))
    all_checks: list[str] = []
    for r in results:
        for c in r.get("failed_checks") or []:
            all_checks.append(str(c))
    summary: dict[str, Any] = {
        "scanned": len(results),
        "failed": failed,
        "passed": len(results) - failed,
        "dry_run": bool(dry_run),
        "threshold": thr,
        "report": "",
        "learnings_added": 0,
        "alerted": False,
        "results": results if verbose else [],
    }
    if dry_run:
        summary["results"] = results
        return summary
    try:
        dest = write_daily_report(
            day or date.today().isoformat(), results, root=root
        )
        summary["report"] = str(dest)
    except Exception:  # noqa: BLE001
        log.exception("verifier daily report failed")
    try:
        added = record_learnings(results, knowledge=knowledge)
        summary["learnings_added"] = len(added)
    except Exception:  # noqa: BLE001
        log.exception("verifier learnings failed")
    try:
        record_counters(len(results), all_checks, root=root)
    except Exception:  # noqa: BLE001
        log.exception("verifier counters failed")
    try:
        summary["alerted"] = bool(
            maybe_alert(len(results), failed, webhook=webhook)
        )
    except Exception:  # noqa: BLE001
        summary["alerted"] = False
    if verbose:
        summary["results"] = results
    return json.loads(json.dumps(summary, default=str))


# ---------------------------------------------------------------------------
# Daily daemon (threading.Timer, single-flight lock)
# ---------------------------------------------------------------------------

_daemon_lock = threading.Lock()
_daemon_timer: Any = None


def seconds_until_hour(hour: int, now: float | None = None) -> float:
    """Seconds from ``now`` until the next local-time ``hour``:00."""
    import datetime as _dt

    base = _dt.datetime.fromtimestamp(float(now) if now is not None else time.time())
    target = base.replace(hour=int(hour) % 24, minute=0, second=0, microsecond=0)
    if target <= base:
        target = target + _dt.timedelta(days=1)
    return max(1.0, (target - base).total_seconds())


def _daemon_tick() -> None:
    """One daily run + reschedule. Single-flight; never raises."""
    global _daemon_timer
    try:
        if not is_enabled():
            return
        if not _daemon_lock.acquire(blocking=False):
            log.warning("verifier tick skipped: previous run still in flight")
        else:
            try:
                summary = run_once(hours=24)
                log.info(
                    "verifier tick: scanned=%d failed=%d learnings=%d",
                    summary.get("scanned"),
                    summary.get("failed"),
                    summary.get("learnings_added"),
                )
            except Exception:  # noqa: BLE001
                log.exception("verifier tick failed")
            finally:
                _daemon_lock.release()
    finally:
        try:
            if is_enabled():
                _daemon_timer = threading.Timer(24 * 3600, _daemon_tick)
                _daemon_timer.daemon = True
                _daemon_timer.name = "axiom-verifier"
                _daemon_timer.start()
        except Exception:  # noqa: BLE001
            log.exception("verifier reschedule failed")


def start_verifier_daemon() -> Any | None:
    """Spawn the daily verifier timer. Returns the Timer, or None when the
    ``AXIOM_VERIFY_ENABLED`` flag is off. Never raises."""
    global _daemon_timer
    try:
        if not is_enabled():
            return None
        if _daemon_timer is not None:
            try:
                if _daemon_timer.is_alive():
                    return _daemon_timer
            except Exception:  # noqa: BLE001
                pass
        delay = seconds_until_hour(verify_hour())
        _daemon_timer = threading.Timer(delay, _daemon_tick)
        _daemon_timer.daemon = True
        _daemon_timer.name = "axiom-verifier"
        _daemon_timer.start()
        log.info("verifier daemon scheduled in %.0fs (hour=%d)", delay, verify_hour())
        return _daemon_timer
    except Exception:  # noqa: BLE001
        log.exception("verifier daemon start failed")
        return None


def stop_verifier_daemon() -> None:
    """Cancel the daily timer (best-effort; never raises)."""
    global _daemon_timer
    try:
        t, _daemon_timer = _daemon_timer, None
        if t is not None:
            try:
                t.cancel()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
