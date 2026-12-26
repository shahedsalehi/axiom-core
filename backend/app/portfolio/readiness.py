"""Trading readiness: the checks `/doctor` should show (review #2 Q5-5).

Separate from `/api/health`: that answers "is the process alive", this answers "could it trade".
Each row names what to fix, and a check that cannot be evaluated is `unknown` with a reason rather
than a pass.
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("axiom.portfolio.readiness")


def check(*, owner: str = "") -> dict:
    items: list[dict] = []

    def add(key: str, label: str, ok: bool | None, detail: str) -> None:
        items.append({"key": key, "label": label, "ok": ok, "detail": detail})

    try:
        from ..agent.config import AgentConfig

        cfg = AgentConfig()
        add("paper_keys", "paper Alpaca keys are set", bool(cfg.alpaca_key_for(True)), "Settings → Alpaca")
        add("live_keys", "live Alpaca keys are set", bool(cfg.alpaca_key_for(False)), "only needed for live")
        add(
            "notify",
            "a notification channel is configured",
            _notify_configured(),
            "Telegram is the default",
        )
    except Exception as exc:  # noqa: BLE001
        add("config", "agent config readable", False, str(exc))

    # Broker: options level plus account state.
    try:
        from .context import broker_context, resolve_mode
        from .policy import load as load_policy

        mode = resolve_mode(load_policy(owner))
        ctx = broker_context(mode)
        client = ctx.get("client")
        level = None
        if client is not None and ctx.get("configured"):
            try:
                level = (client.account() or {}).get("options_approved_level") or (
                    client.account() or {}
                ).get("options_trading_level")
            except Exception:  # noqa: BLE001
                level = None
        add(
            "broker",
            f"Alpaca ({mode}) is reachable",
            bool(ctx.get("configured") and ctx.get("equity")),
            ctx.get("error") or f"equity {ctx.get('equity')}",
        )
        add(
            "options_level",
            "options approval supports long calls/puts",
            (level is None or int(level) >= 2) if level is not None else None,
            f"level {level}" if level is not None else "not reported by the account",
        )
    except Exception as exc:  # noqa: BLE001
        add("broker", "Alpaca reachable", False, str(exc))

    # Data freshness: the newest cached bar against the last completed session.
    try:
        from ..data.market_hours import latest_completed_session_date
        from ..main import cache

        newest = ""
        for sym in cache.cached_symbols()[:50]:
            d = cache.last_bar_date(sym)
            if d and str(d) > newest:
                newest = str(d)[:10]
        expected = latest_completed_session_date().isoformat()
        add(
            "data",
            "the bar cache is current",
            bool(newest and newest >= expected),
            f"newest {newest or 'none'}, expected {expected}",
        )
    except Exception as exc:  # noqa: BLE001
        add("data", "the bar cache is current", None, str(exc))

    # Scheduler: the desk jobs exist and are enabled.
    try:
        from ..jobs.store import job_store

        jobs = job_store().list() or []
        enabled = [j for j in jobs if j.get("enabled")]
        names = {str(j.get("name")) for j in jobs}
        add(
            "jobs",
            "the default desk schedule is installed",
            bool({"Desk Run (07:30)", "Guard (every 30 min)"} & names) and bool(enabled),
            f"{len(enabled)} enabled of {len(jobs)}",
        )
    except Exception as exc:  # noqa: BLE001
        add("jobs", "the scheduler is readable", False, str(exc))

    # Reconciliation.
    try:
        from . import ledger as ledger_mod

        issues = ledger_mod.ledger_store().open_issues()
        add("reconcile", "no open reconciliation issue", not issues, f"{len(issues)} open")
    except Exception as exc:  # noqa: BLE001
        add("reconcile", "reconciliation readable", None, str(exc))

    blocking = [i for i in items if i["ok"] is False and i["key"] in ("paper_keys", "broker", "data", "jobs", "reconcile")]
    return {
        "ready": not blocking,
        "items": items,
        "blocking": [i["key"] for i in blocking],
        "checked_at": time.time(),
        "note": "readiness is about whether the desk can trade, not whether the process is alive",
    }


def _notify_configured() -> bool:
    try:
        from ..notify import configured

        return configured()
    except Exception:  # noqa: BLE001
        return False
