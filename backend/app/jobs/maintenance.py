"""Zero-token maintenance tasks the scheduler can run (plan P2-6/P2-7).

These are the jobs that must not cost a model call: reconcile the ledger with the broker, check
that every position still has a live stop, and precompute tomorrow's candidate funnel. They are
dispatched as a ``maintenance`` job so the scheduler owns the cadence (and the holiday skip)
without inventing a second scheduler.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from ..swing_universe import DEFAULT_DESK_LIMIT, desk_symbols

log = logging.getLogger("axiom.jobs.maintenance")

TASKS = ("guard_check", "guard", "funnel", "backup", "order_window", "expire_entries", "refresh_bars", "eod_snapshot", "setup_stats", "sync_assets")


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def backup(*, keep: int = 7, directory: str = "") -> dict[str, Any]:
    """Write a backup archive and keep the newest ``keep`` (plan P4-4).

    A backup that only exists until the next reboot is not a backup, so this job runs nightly and
    prunes older archives. The archive itself is the one `/settings/backup` downloads — same
    builder, so the drill and the job cannot disagree.
    """
    import shutil
    import time as _time
    from pathlib import Path as _Path

    summary: dict[str, Any] = {"task": "backup", "ok": True}
    try:
        from ..backup import build_archive_file

        src, manifest = build_archive_file()
        target_dir = _Path(directory) if directory else _Path(src).parent
        stamp = _time.strftime("%Y%m%d-%H%M%S")
        dest = target_dir / f"axiom-backup-{stamp}.tar.gz"
        shutil.move(str(src), str(dest))
        summary.update(
            {
                "path": str(dest),
                "bytes": dest.stat().st_size,
                "files": manifest.get("file_count") or manifest.get("files"),
            }
        )
        keep_n = max(1, int(keep or 7))
        archives = sorted(target_dir.glob("axiom-backup-*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in archives[keep_n:]:
            try:
                old.unlink()
                summary.setdefault("pruned", []).append(str(old))
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001 — a failed backup must be visible, not fatal
        summary.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return summary


def guard(*, owner: str = "", auto: bool = True, force: bool = False) -> dict[str, Any]:
    """The intraday risk pass (Q1-7/Q3-3): reconcile, restore stops, trail up, halt on a breach.

    Only **risk-reducing** actions are automatic: re-placing a missing stop and moving a stop up.
    Nothing here opens a position or loosens a stop. Every action is written as a ledger event.
    """
    from ..execution import oms
    from ..execution.window import halt_check
    from ..portfolio import ledger as ledger_mod
    from ..portfolio.policy import load as load_policy

    policy = load_policy(owner)
    ex = policy.get("execution") or {}
    ledger = ledger_mod.ledger_store()
    summary: dict[str, Any] = {"task": "guard", "ok": True, "restored": [], "trailed": [], "skipped": []}
    ctx: dict[str, Any] = {}
    try:
        from ..portfolio.context import broker_context, resolve_mode

        mode = resolve_mode(policy)
        ctx = broker_context(mode)
        client = ctx.get("client")
        if client is None or not ctx.get("configured"):
            summary.update({"ok": False, "note": "Alpaca is not configured"})
    except Exception as exc:  # noqa: BLE001
        summary.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return summary

    base = guard_check(owner=owner)
    summary["sync"] = base.get("report") or base.get("error")
    if not force:
        try:
            if not (client.clock() or {}).get("is_open"):
                summary.update(
                    {"ok": False, "note": "market closed; the guard only runs during the session"}
                )
                return summary
        except Exception:  # noqa: BLE001
            pass
    stop_symbols = ctx.get("stop_symbols")
    rows = [
        r
        for r in ledger.list(status="open", owner=owner or None, limit=1000)
        if r.get("tradable", True)
    ]

    auto_restore = bool(ex.get("auto_restore_stops", True))
    trail_mode = str(ex.get("auto_trail") or "breakeven").lower()
    if auto and stop_symbols is not None:
        for row in rows:
            sym = str(row.get("symbol") or "").upper()
            stop = row.get("stop_plan")
            if not stop or sym in stop_symbols:
                continue
            if not auto_restore:
                summary["skipped"].append({"symbol": sym, "reason": "auto_restore_stops is off"})
                continue
            result = oms.modify_stop(
                row["id"], float(stop), client=client, ledger=ledger, owner=owner, account_mode=mode
            )
            summary["restored"].append({"symbol": sym, "status": result.get("status")})

    if auto and trail_mode in ("breakeven", "atr"):
        for row in rows:
            sym = str(row.get("symbol") or "").upper()
            entry = _f(row.get("avg_entry"))
            try:
                price = _f((client.quote(sym) or {}).get("last"))
            except Exception:  # noqa: BLE001
                price = None
            stop = _f(row.get("stop_plan"))
            if not entry or not price or not stop:
                continue
            risk = abs(entry - stop)
            if risk <= 0:
                continue
            r_now = (price - entry) / risk
            target_stop = None
            if trail_mode == "breakeven" and r_now >= 1.0 and stop < entry:
                target_stop = entry
            elif trail_mode == "atr" and r_now >= 2.0:
                atr = _f((oms._facts(sym, entry, stop, want_earnings=False) or {}).get("atr"))
                if atr:
                    target_stop = max(stop, round(price - 2 * atr, 2))
            if target_stop and target_stop > stop:
                result = oms.modify_stop(
                    row["id"], target_stop, client=client, ledger=ledger, owner=owner, account_mode=mode
                )
                summary["trailed"].append({"symbol": sym, "to": target_stop, "status": result.get("status")})

    equity = _f(ctx.get("equity"))
    last_equity = None
    try:
        acct = client.account() or {}
        last_equity = _f(acct.get("last_equity"))
    except Exception:  # noqa: BLE001
        pass
    daily = None
    if equity and last_equity:
        daily = (equity / last_equity - 1.0) * 100.0
    drawdown = None
    try:
        from ..portfolio.navhistory import drawdown_pct

        drawdown = drawdown_pct(owner, equity)
    except Exception:  # noqa: BLE001
        pass
    summary["halt"] = halt_check(owner=owner, daily_loss_pct=daily, drawdown_pct=drawdown)
    summary["daily_loss_pct"] = round(daily, 3) if daily is not None else None
    summary["drawdown_pct"] = drawdown
    return summary


def guard_check(*, owner: str = "") -> dict[str, Any]:
    """Sync the broker, then escalate any position with a planned stop and no live stop leg."""
    from ..portfolio import ledger as ledger_mod
    from ..portfolio.monitor import unprotected_symbols
    from ..portfolio.sync import reconcile_report, sync_alpaca

    ledger = ledger_mod.ledger_store()
    summary: dict[str, Any] = {"task": "guard_check", "ok": True}
    try:
        from ..portfolio.context import broker_context, resolve_mode
        from ..portfolio.policy import load as load_policy

        mode = resolve_mode(load_policy(owner))
        ctx = broker_context(mode)
        client = ctx.get("client")
        if client is None or not ctx.get("configured"):
            summary.update({"ok": False, "note": "Alpaca is not configured; nothing to reconcile"})
            return summary
        sync = sync_alpaca(client, ledger, account_mode=mode, owner_user=owner)
        summary.update({"sync": sync, "report": reconcile_report(sync), "mode": mode})
        # `broker_context` already flattened bracket/OCO children. Do NOT re-read only
        # `status="open"` here: a filled bracket's stop leg is `held`, not open, so that
        # fallback would turn an unreadable book into a false "no stop" alarm.
        stop_symbols = ctx.get("stop_symbols")
    except Exception as exc:  # noqa: BLE001
        summary.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return summary

    open_rows = [
        r
        for r in ledger.list(status="open", owner=owner or None, limit=1000)
        if r.get("broker") == "alpaca" and r.get("account_mode") == mode
    ]
    unprotected = unprotected_symbols(open_rows, stop_symbols)
    summary["unprotected"] = unprotected
    if unprotected:
        summary["alert"] = "NO LIVE STOP: " + ", ".join(unprotected)
        try:
            from ..notify import send

            send(
                "Axiom: position without a stop",
                "These positions have a planned stop but no live stop order at the broker: "
                + ", ".join(unprotected),
                level="critical",
            )
        except Exception:  # noqa: BLE001 — a notification failure must not fail the check
            log.warning("could not send the unprotected-position alert")
        try:
            ledger.record_event(
                open_rows[0]["id"] if open_rows else "",
                "alert",
                {"issue": "unprotected_positions", "symbols": unprotected},
            )
        except Exception:  # noqa: BLE001
            pass
    return summary


def funnel(*, watchlist: list[str] | None = None, limit: int = DEFAULT_DESK_LIMIT) -> dict[str, Any]:
    """Precompute today's candidate funnel from the bar cache (no network fetch)."""
    from ..engine.funnel import build
    from ..portfolio.policy import load

    summary: dict[str, Any] = {"task": "funnel", "ok": True}
    try:
        from ..main import cache

        symbols = [str(s).upper() for s in (watchlist or [])] or desk_symbols(limit)
        series: dict[str, Any] = {}
        for sym in symbols + ["SPY"]:
            try:
                df = cache.load(sym)
            except Exception:  # noqa: BLE001
                df = None
            if df is not None and len(df):
                series[sym] = df
        result = build(series, policy=load(""), held=set())
        summary.update(
            {
                "count": result.get("count"),
                "by_setup": result.get("by_setup"),
                "regime": (result.get("regime") or {}).get("label"),
                "candidates": [
                    {"symbol": c.get("symbol"), "setup": c.get("setup_type"), "score": c.get("score")}
                    for c in (result.get("candidates") or [])
                ],
            }
        )
        if not series:
            summary["note"] = "the bar cache is empty; seed the core universe first"
    except Exception as exc:  # noqa: BLE001
        summary.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return summary


def run(task: str, *, owner: str = "", payload: dict | None = None) -> dict[str, Any]:
    """Dispatch one maintenance task by name (never raises for an unknown name)."""
    name = str(task or "").strip().lower()
    payload = payload or {}
    if name == "guard":
        return guard(owner=owner, force=bool(payload.get("force", False)))
    if name == "guard_check":
        return guard_check(owner=owner)
    if name == "funnel":
        return funnel(watchlist=payload.get("watchlist"))
    if name == "backup":
        return backup(keep=int(payload.get("keep") or 7), directory=str(payload.get("directory") or ""))
    if name == "order_window":
        from ..execution.window import run_order_window

        return run_order_window(owner=owner, mode=payload.get("mode") or None)
    if name == "expire_entries":
        from ..execution.window import expire_entries

        return expire_entries(owner=owner)
    if name == "refresh_bars":
        return refresh_bars(limit=int(payload.get("limit") or DEFAULT_DESK_LIMIT), watchlist=payload.get("watchlist"))
    if name == "eod_snapshot":
        return eod_snapshot(owner=owner)
    if name == "setup_stats":
        from ..engine.setup_stats import refresh as refresh_stats

        return refresh_stats(limit=int(payload.get("limit") or 40))
    if name == "sync_assets":
        return sync_assets(owner=owner)
    return {"ok": False, "error": f"unknown maintenance task {task!r}; choose one of {', '.join(TASKS)}"}


def sync_assets(*, owner: str = "") -> dict[str, Any]:
    """Refresh `tradable_assets` from Alpaca's `/v2/assets` (Q2-1)."""
    summary: dict[str, Any] = {"task": "sync_assets", "ok": True}
    try:
        from ..portfolio.context import broker_context, resolve_mode
        from ..portfolio.policy import load as load_policy

        mode = resolve_mode(load_policy(owner))
        ctx = broker_context(mode)
        client = ctx.get("client")
        if client is None or not ctx.get("configured"):
            summary.update({"ok": False, "note": "Alpaca is not configured"})
            return summary
        rows = client.assets() or []
        from ..core import db

        with db.connect_ready() as conn:
            for row in rows:
                conn.execute(
                    "INSERT INTO tradable_assets (symbol, tradable, fractionable, shortable, asset_class, "
                    "exchange, updated_at) VALUES (:sym, :t, :f, :s, :cls, :ex, :at) "
                    "ON CONFLICT(symbol) DO UPDATE SET tradable = :t, fractionable = :f, "
                    "shortable = :s, asset_class = :cls, exchange = :ex, updated_at = :at",
                    {
                        "sym": row["symbol"],
                        "t": 1 if row.get("tradable") else 0,
                        "f": 1 if row.get("fractionable") else 0,
                        "s": 1 if row.get("shortable") else 0,
                        "cls": str(row.get("class") or ""),
                        "ex": str(row.get("exchange") or ""),
                        "at": time.time(),
                    },
                )
        summary["assets"] = len(rows)
    except Exception as exc:  # noqa: BLE001
        summary.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return summary


def refresh_bars(*, limit: int = DEFAULT_DESK_LIMIT, watchlist: list[str] | None = None) -> dict[str, Any]:
    """Refresh daily bars for the swing universe (Q1-5).

    Two reasons this is a job and not an implicit fetch: a brief on week-old bars produces levels
    that are simply wrong, and a fetch inside the funnel would make the "no candidates" answer
    depend on the network. The funnel then *refuses* a stale symbol and says so.
    """
    summary: dict[str, Any] = {"task": "refresh_bars", "ok": True}
    try:
        from ..main import fetcher

        symbols = [str(s).upper() for s in (watchlist or [])] or desk_symbols(limit)
        for extra in ("SPY", "^VIX", "CADUSD=X"):
            if extra not in symbols:
                symbols.append(extra)
        result = fetcher.update_all(symbols, force=False)
        per_symbol = result if isinstance(result, dict) else {}
        failed = [sym for sym, row in per_symbol.items() if not (row or {}).get("ok")]
        summary["requested"] = len(symbols)
        summary["updated"] = len(per_symbol) - len(failed)
        summary["failed"] = failed
        # A partial refresh is still useful: the funnel refuses stale symbols and the fetch log
        # names them. Do not mark the whole job failed for a rate-limited name; only an all-failed
        # (or empty) refresh is an error.
        if not per_symbol:
            summary.update({"ok": False, "error": "the fetcher returned no per-symbol results"})
        elif len(failed) >= len(per_symbol):
            summary.update(
                {
                    "ok": False,
                    "error": f"all {len(failed)} symbol(s) failed: "
                    + ", ".join(failed[:10]),
                }
            )
        elif failed:
            summary["note"] = (
                f"{len(failed)} symbol(s) failed: " + ", ".join(failed[:10])
                + ("…" if len(failed) > 10 else "")
            )
            summary["ok"] = True
        else:
            summary["ok"] = True
    except Exception as exc:  # noqa: BLE001 — a failed refresh is reported, not fatal
        summary.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return summary


def eod_snapshot(*, owner: str = "") -> dict[str, Any]:
    """Record household NAV at the close, compute drawdown, and halt on a breach (Q1-6)."""
    summary: dict[str, Any] = {"task": "eod_snapshot", "ok": True}
    try:
        from ..execution import state as exec_state
        from ..portfolio import ledger as ledger_mod
        from ..portfolio.context import broker_context, resolve_mode
        from ..portfolio.nav import nav_for_sizing
        from ..portfolio.navhistory import drawdown_pct, record
        from ..portfolio.policy import load as load_policy

        policy = load_policy(owner)
        mode = resolve_mode(policy)
        ctx = broker_context(mode)
        ledger = ledger_mod.ledger_store()
        rows = ledger.list(status="open", owner=owner or None, limit=1000)
        nav = nav_for_sizing(rows, account_equity=ctx.get("equity"), policy=policy)
        snap = nav.get("snapshot") or {}
        # `nav_for_sizing` returns risk_nav/account_equity/snapshot; the old code read
        # nav["household_nav"], which is one level down, so every EOD snapshot raised KeyError.
        household = _f(snap.get("household_nav")) or _f(nav.get("risk_nav")) or 0.0
        if household <= 0:
            summary.update(
                {"ok": False, "note": "broker equity unavailable; NAV snapshot skipped"}
            )
            return summary
        dd = drawdown_pct(owner, household)
        record(
            household,
            tradable_equity=nav.get("tradable_equity"),
            by_bucket=(snap.get("by_bucket") or {}),
            fx=snap.get("fx_cad_usd") if isinstance(snap, dict) else None,
            owner=owner,
        )
        summary.update({"nav": household, "drawdown_pct": dd})
        risk = policy.get("risk") or {}
        limit = float(risk.get("drawdown_halt_pct", 8.0))
        if dd is not None and dd >= limit and not exec_state.halted(owner):
            exec_state.halt(f"drawdown {dd:.1f}% reached the {limit:g}% limit", owner)
            try:
                from ..notify import send

                send("Axiom: trading halted", f"Drawdown {dd:.1f}% reached the {limit:g}% limit.", level="critical")
            except Exception:  # noqa: BLE001
                pass
            summary["halted"] = True
    except Exception as exc:  # noqa: BLE001
        summary.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return summary
