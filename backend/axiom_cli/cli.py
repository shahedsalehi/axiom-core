"""`axiom` -- a terminal client for Axiom.

Two things this is, and one it is not:

* It **is** a natural-language client: `axiom ask "..."` runs a real conversational turn over the
  backend's tool registry, with the reply, the tool calls behind it and the session id.
* It **is** a scriptable command set: `state`, `report`, `forks`, `sessions`, `doctor`, each with
  `--json` and documented exit codes.
* It is **not** an agent runtime. It has no agent loop of its own: it calls the backend, which owns
  the loop, the tools, the audit ledger and the provenance. That is why a question asked here is as
  auditable as one asked in the browser.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .client import AxiomClient, AxiomError, VersionSkew
from .render import bold, dim, error, heading, kv, ok, print_json, table, warn, wrap_text

__all__ = ["main"]

#: Exit codes are a contract. Scripts branch on these.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_REFUSED = 3


def _emit_json_or(value: Any, render) -> None:
    """Either print JSON (and nothing else) or hand off to the human renderer."""
    if _json_mode():
        print_json(value)
    else:
        render(value)


_JSON_FLAG = False


def _json_mode() -> bool:
    return _JSON_FLAG


# --------------------------------------------------------------------------- commands --


def cmd_login(client: AxiomClient, args: argparse.Namespace) -> int:
    """Obtain a session token and save it, so authenticated commands work."""
    import getpass

    from .client import save_token

    username = args.username or input("username: ").strip()
    password = args.password or getpass.getpass("password: ")
    try:
        token = client.login(username, password)
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    path = save_token(token)
    result = {"ok": True, "username": username, "token_saved_to": path}
    _emit_json_or(result, lambda v: print(ok(f"  logged in as {username}") + dim(f"\n  token saved to {path}")))
    return EXIT_OK


def cmd_doctor(client: AxiomClient, args: argparse.Namespace) -> int:
    """Connectivity, version skew, provider and ledger health."""
    report: dict[str, Any] = {"ok": False, "checks": []}

    def add(name: str, ok_flag: bool, detail: str = "") -> None:
        report["checks"].append({"check": name, "ok": ok_flag, "detail": detail})

    try:
        info = client.check_version(strict=bool(getattr(args, "strict", False)))
        add("server reachable", True, info["base_url"])
        add(
            "version match",
            not info["skew"],
            (f"server {info['server_git_sha'] or '?'} vs local {info['local_git_sha'] or '?'}")
            if info["skew"]
            else "in step",
        )
        report.update(info)
    except VersionSkew as exc:
        add("version match", False, str(exc))
        _emit_json_or(report, _render_doctor)
        return EXIT_REFUSED
    except AxiomError as exc:
        add("server reachable", False, str(exc))
        _emit_json_or(report, _render_doctor)
        return EXIT_FAILED

    try:
        cfg = client.config()
        provider = str(cfg.get("provider") or "")
        add(
            "model configured",
            bool(provider),
            f"{provider} / {cfg.get('model') or '?'}"
            + ("" if cfg.get("api_key_set") else "  (no key set)"),
        )
        report["provider"] = provider
        report["model"] = cfg.get("model") or ""
    except AxiomError as exc:
        add("model configured", False, str(exc))

    try:
        counts = client.econ_counts() or {}
        add("economy simulator", True, f"{counts.get('model_version') or '?'}")
        report["economy"] = counts
    except AxiomError as exc:
        add("economy simulator", False, str(exc))

    report["ok"] = all(c["ok"] for c in report["checks"])
    _emit_json_or(report, _render_doctor)
    return EXIT_OK if report["ok"] else EXIT_FAILED


def _render_doctor(report: dict) -> None:
    print(heading("Axiom doctor"))
    for c in report.get("checks") or []:
        mark = ok("ok  ") if c["ok"] else error("FAIL")
        print(f"  {mark} {c['check']:<20} {dim(c.get('detail') or '')}")
    print()
    print(dim(f"  endpoint: {report.get('base_url') or '?'}"))
    if report.get("client_version"):
        print(dim(f"  client:   {report['client_version']}"))


def cmd_ask(client: AxiomClient, args: argparse.Namespace) -> int:
    """One natural-language turn."""
    question = " ".join(args.question).strip()
    if not question:
        print(error("nothing to ask"), file=sys.stderr)
        return EXIT_USAGE
    try:
        out = client.chat(
            question,
            session_id=getattr(args, "session", "") or "",
            max_tool_calls=getattr(args, "max_tool_calls", None),
            skills=list(getattr(args, "skills", []) or []),
        )
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED

    _emit_json_or(out, lambda v: _render_turn(v, show_calls=not args.quiet))
    return EXIT_OK if out.get("ok") else EXIT_FAILED


def _render_turn(out: dict, *, show_calls: bool = True) -> None:
    calls = out.get("tool_calls") or []
    if show_calls and calls:
        for c in calls:
            mark = ok("ok ") if c.get("ok") else error("ERR")
            print(dim(f"  {mark} {c.get('tool')} ({c.get('duration_s')}s) {c.get('summary') or ''}"))
        print()
    body = str(out.get("reply") or out.get("error") or "").strip()
    print(wrap_text(body) if body else warn("(no reply)"))
    if out.get("session_id"):
        print()
        print(dim(f"  session {out['session_id']}  ·  {len(calls)} tool call(s)  ·  {out.get('elapsed_ms', 0)/1000:.1f}s"))


def cmd_state(client: AxiomClient, args: argparse.Namespace) -> int:
    """The economy simulator's current state."""
    try:
        state = client.econ_state(refresh=bool(getattr(args, "refresh", False)))
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED

    if _json_mode():
        print_json(state)
        return EXIT_OK

    meta = state.get("model_metadata") or {}
    blocs = state.get("macro") or state.get("blocs") or {}
    which = (getattr(args, "bloc", "") or "").upper()

    print(heading("Economy — simulated"))
    print(
        dim(
            "  model output, not observed data — "
            f"model {meta.get('model_version') or '?'}, "
            f"calibrated: {'yes' if meta.get('calibrated') else 'no'}"
        )
    )
    if not meta.get("calibrated"):
        print(warn("  levels are illustrative placeholders; only relative changes carry signal"))
    print()

    names = [which] if which in blocs else sorted(blocs)
    for name in names:
        bloc = blocs.get(name) or {}
        print(bold(f"  {name}"))
        print(
            kv(
                [
                    ("policy rate", _pct(bloc.get("policy_rate"))),
                    ("core cpi", _pct(bloc.get("cpi_core_yoy"))),
                    ("output gap", _pct(bloc.get("output_gap"))),
                    ("unemployment", _pct(bloc.get("unemployment_rate"))),
                    ("ig spread", _bp(bloc.get("ig_credit_spread_bps"))),
                    ("hy spread", _bp(bloc.get("hy_credit_spread_bps"))),
                    ("gdp growth", _pct(bloc.get("gdp_growth_yoy"))),
                ],
                indent=4,
            )
        )
        print()

    # `regime` is a plain label string, and `regime_confidence` a separate 0-1 fraction. Both were
    # checked against the live payload rather than assumed; a `regime.get(...)` call raises here,
    # which is exactly what it did.
    label = state.get("regime")
    if label:
        print(bold("  Regime"))
        print(kv([("label", label), ("confidence", _frac(state.get("regime_confidence")))], indent=4))
    return EXIT_OK


def _pct(value: Any) -> str:
    """Format a percent-valued field.

    The simulator's macro fields are ALREADY in percent (policy_rate = 4.0 means 4.00%), not
    fractions. Multiplying by 100 turned a 4% policy rate into 350% on screen -- the numbers were
    right and the display was wrong, which is the harder failure to notice.
    """
    try:
        return f"{float(value):.2f}%"
    except Exception:  # noqa: BLE001
        return "-"


def _frac(value: Any) -> str:
    """Format a 0-1 fraction as a percentage (regime confidence, and similar)."""
    try:
        return f"{float(value) * 100:.1f}%"
    except Exception:  # noqa: BLE001
        return "-"


def _bp(value: Any) -> str:
    try:
        return f"{float(value):.0f} bp"
    except Exception:  # noqa: BLE001
        return "—"


def cmd_forks(client: AxiomClient, args: argparse.Namespace) -> int:
    """Stored scenario forks."""
    try:
        forks = client.econ_forks(limit=int(getattr(args, "limit", 20)))
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    if _json_mode():
        print_json({"forks": forks, "count": len(forks)})
        return EXIT_OK
    print(heading(f"Scenario forks ({len(forks)})"))
    rows = [
        {
            "fork": str(f.get("fork_id") or "")[:20],
            "scenario": f.get("scenario_name") or "",
            "seed": f.get("seed"),
            "horizon": f.get("horizon_days"),
            "created": _when(f.get("created_at")),
        }
        for f in forks
    ]
    print(table(rows, [("fork", "fork"), ("scenario", "scenario"), ("seed", "seed"), ("horizon", "horizon"), ("created", "created")]))
    return EXIT_OK


def cmd_sessions(client: AxiomClient, args: argparse.Namespace) -> int:
    """Recent sessions, optionally filtered by kind."""
    try:
        rows = client.sessions(limit=int(getattr(args, "limit", 25)))
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    kind = (getattr(args, "kind", "") or "").strip()
    if kind:
        rows = [r for r in rows if str(r.get("kind")) == kind]
    if _json_mode():
        print_json({"sessions": rows, "count": len(rows)})
        return EXIT_OK
    print(heading(f"Sessions ({len(rows)})"))
    print(
        table(
            [
                {
                    "id": r.get("id"),
                    "kind": r.get("kind"),
                    "status": r.get("status"),
                    "runs": r.get("runs"),
                    "title": str(r.get("title") or "")[:52],
                }
                for r in rows
            ],
            [
                ("id", "id"),
                ("kind", "kind"),
                ("status", "status"),
                ("runs", "runs"),
                ("title", "title"),
            ],
        )
    )
    return EXIT_OK


REPORT_KINDS = ("economy", "morning", "weekly", "portfolio", "crypto", "briefing")


def cmd_skills(client: AxiomClient, args: argparse.Namespace) -> int:
    """List the skill library."""
    try:
        body = client.skills(source=getattr(args, "source", "") or "",
                             tag=getattr(args, "tag", "") or "")
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    rows = body.get("skills") or []
    if _json_mode():
        print_json({"skills": rows, "count": len(rows)})
        return EXIT_OK
    print(heading(f"Skills ({len(rows)})"))
    if not rows:
        print(warn("no skills installed"))
        return EXIT_OK
    print(
        table(
            [
                {
                    "slug": r.get("slug"),
                    "source": r.get("source"),
                    "on": "yes" if r.get("enabled") else "no",
                    "tags": ", ".join(r.get("tags") or [])[:24],
                    "description": str(r.get("description") or "")[:60],
                }
                for r in rows
            ],
            [
                ("slug", "slug"),
                ("source", "source"),
                ("on", "on"),
                ("tags", "tags"),
                ("description", "description"),
            ],
        )
    )
    return EXIT_OK


def cmd_skill(client: AxiomClient, args: argparse.Namespace) -> int:
    """Show one skill: procedure, requirements and preflight."""
    try:
        doc = client.skill(args.slug)
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    if _json_mode():
        print_json(doc)
        return EXIT_OK
    print(heading(str(doc.get("slug") or args.slug)))
    front = doc.get("frontmatter") or {}
    print(dim(f"{doc.get('source')}  v{doc.get('version')}  {doc.get('path')}"))
    print()
    print(wrap_text(str(front.get("description") or "")))
    if front.get("allowed_tools"):
        print()
        print(dim("narrows to: " + ", ".join(front["allowed_tools"])))
    pre = doc.get("preflight") or {}
    if pre and not pre.get("ok", True):
        print()
        print(warn(doc.get("preflight_reason") or "requirements are missing"))
    print()
    print(str(doc.get("body") or ""))
    return EXIT_OK


def cmd_jobs(client: AxiomClient, args: argparse.Namespace) -> int:
    """List scheduled jobs and their last status."""
    try:
        body = client.jobs()
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    rows = body.get("jobs") or []
    if _json_mode():
        print_json({"jobs": rows, "stats": body.get("stats") or {}})
        return EXIT_OK
    print(heading(f"Jobs ({len(rows)})"))
    if not rows:
        print(warn("no scheduled jobs"))
        return EXIT_OK
    print(
        table(
            [
                {
                    "name": str(j.get("name") or "")[:34],
                    "kind": j.get("job_kind"),
                    "schedule": j.get("schedule_label"),
                    "next": str(j.get("next_run_iso") or "—")[:19],
                    "last": j.get("last_status") or ("paused" if not j.get("enabled") else "—"),
                    "errors": j.get("error_streak") or 0,
                }
                for j in rows
            ],
            [
                ("name", "name"),
                ("kind", "kind"),
                ("schedule", "schedule"),
                ("next", "next"),
                ("last", "last"),
                ("errors", "errors"),
            ],
        )
    )
    return EXIT_OK


def cmd_diagnose(client: AxiomClient, args: argparse.Namespace) -> int:
    """Explain why a run failed (the CLI face of the diagnose_run tool)."""
    sid = (getattr(args, "session", "") or "").strip()
    kind = (getattr(args, "kind", "") or "").strip()
    try:
        if sid:
            rows = [r for r in client.sessions(limit=200) if r.get("id") == sid]
        else:
            rows = client.sessions(limit=50, kind=kind, status="error,failed,cancelled")
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    if not rows:
        payload = {"ok": False, "error": "no matching run", "session": None}
        if _json_mode():
            print_json(payload)
        else:
            print(warn("no matching run"))
        return EXIT_FAILED
    row = rows[0]
    out = {
        "ok": True,
        "session_id": row.get("id"),
        "kind": row.get("kind"),
        "status": row.get("status"),
        "title": row.get("title"),
        "last_error": row.get("last_error", ""),
        "last_error_at": row.get("last_error_at", 0),
        "hint": "ask the chat 'diagnose this run' for causes and next actions",
    }
    if _json_mode():
        print_json(out)
        return EXIT_OK if out["last_error"] else EXIT_FAILED
    print(heading(f"{row.get('kind')} run {row.get('id')}"))
    print(dim(f"status {row.get('status')}  ·  {row.get('title') or ''}"))
    print()
    if out["last_error"]:
        print(warn(out["last_error"]))
    else:
        print(dim("no error recorded on this run"))
    print()
    print(dim(out["hint"]))
    return EXIT_OK if out["last_error"] else EXIT_FAILED


def cmd_report(client: AxiomClient, args: argparse.Namespace) -> int:
    """Run one of the desk's reports."""
    kind = (args.kind or "").lower()
    if kind not in REPORT_KINDS:
        print(error(f"unknown report '{kind}'; choose from {', '.join(REPORT_KINDS)}"), file=sys.stderr)
        return EXIT_USAGE

    try:
        if kind == "economy":
            out = client.econ_report(
                focus=getattr(args, "focus", "") or "",
                deterministic_only=bool(getattr(args, "briefing", False)),
                max_tool_calls=getattr(args, "max_tool_calls", None),
            )
        elif kind == "briefing":
            out = client.econ_report(focus=getattr(args, "focus", "") or "", deterministic_only=True)
        elif kind == "morning":
            out = client.morning_brief()
        elif kind == "weekly":
            out = client.weekly_brief()
        elif kind == "portfolio":
            out = client.portfolio_review()
        else:
            out = client.crypto_brief()
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED

    if _json_mode():
        print_json(out)
        return EXIT_OK if out.get("ok", True) else EXIT_FAILED

    print(heading(f"{kind} report"))
    if out.get("session_id"):
        print(dim(f"  session {out['session_id']}"))
    if out.get("tool_call_count") is not None:
        print(dim(f"  {out.get('tool_call_count')} tool calls of {out.get('tool_call_budget')}"))
    print()
    print(wrap_text(str(out.get("report_md") or out.get("report") or out.get("error") or "(empty)")))
    return EXIT_OK if out.get("ok", True) else EXIT_FAILED


def cmd_today(client: AxiomClient, args: argparse.Namespace) -> int:
    """The desk at a glance (plan P3-5): mode, NAV, allocation, flags and pace."""
    try:
        out = client.today(fx=float(getattr(args, "fx", 1.0) or 1.0))
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    if _json_mode():
        print_json(out)
        return EXIT_OK

    mode = out.get("mode") or {}
    pace = out.get("pace") or {}
    alloc = out.get("allocation") or {}
    flags = out.get("flags") or []
    state = "HALTED" if mode.get("halted") else ("LIVE ARMED" if mode.get("armed") else "PAPER")
    print(heading(f"Today — {state}"))
    if out.get("equity") is not None:
        print(f"  NAV ${out['equity']:,.2f}")
    print(
        "  trades this week {}/{} ({})".format(
            pace.get("trades_this_week", 0),
            pace.get("max_trades_per_week", 10),
            "guideline" if pace.get("soft") else "hard limit",
        )
    )
    print(f"  open risk {alloc.get('open_risk_pct', 0)}% of NAV")
    for name, bucket in (alloc.get("buckets") or {}).items():
        target = bucket.get("target")
        print(
            "  {:<12} {:>6.1f}%{}  {}".format(
                name,
                bucket.get("pct") or 0.0,
                f" / target {target:.0f}%" if target is not None else "",
                bucket.get("status") or "",
            )
        )
    for suggestion in alloc.get("suggestions") or []:
        print(dim(f"  manual: {suggestion.get('message')}"))
    if flags:
        print()
        print(heading(f"{len(flags)} position flag(s)"))
        for flag in flags:
            print(f"  [{flag.get('severity')}] {flag.get('symbol') or 'book'}: {flag.get('message')}")
    else:
        print(dim("  no position needs attention"))
    plan = out.get("latest_desk_plan")
    if plan:
        print(dim(f"  latest desk plan: {plan.get('title')} ({plan.get('n_ideas')} ideas, {plan.get('id')})"))
    for note in out.get("notes") or []:
        print(dim(f"  note: {note}"))
    return EXIT_OK


def cmd_positions(client: AxiomClient, args: argparse.Namespace) -> int:
    """Ledger positions, with the stop and the idea that opened each one."""
    try:
        out = client.positions(status=str(getattr(args, "status", "open") or "open"), limit=int(getattr(args, "limit", 50) or 50))
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    if _json_mode():
        print_json({"positions": out.get("positions") or [], "count": out.get("count") or 0})
        return EXIT_OK

    rows = out.get("positions") or []
    print(heading(f"Positions ({len(rows)})"))
    if not rows:
        print(dim("  none"))
        return EXIT_OK
    for row in rows:
        protect = "manual" if not row.get("tradable", True) else ("stop" if row.get("stop_plan") is not None else "NO STOP")
        r_mult = row.get("r_multiple")
        print(
            "  {:<8} {:<11} qty {:<8g} entry {:<9} stop {:<9} {}{}".format(
                str(row.get("symbol") or "?"),
                str(row.get("bucket") or "?"),
                float(row.get("qty") or 0),
                f"{row['avg_entry']:.2f}" if row.get("avg_entry") is not None else "—",
                f"{row['stop_plan']:.2f}" if row.get("stop_plan") is not None else "—",
                protect,
                f"  {r_mult:+.2f}R" if r_mult is not None else "",
            )
        )
        if row.get("thesis"):
            print(dim(f"      {str(row['thesis'])[:110]}"))
    return EXIT_OK


def cmd_review(client: AxiomClient, args: argparse.Namespace) -> int:
    """The weekly review: computed numbers first, then the rendered markdown."""
    try:
        out = client.weekly_review()
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    if _json_mode():
        print_json(out)
        return EXIT_OK

    week = (out.get("sections") or {}).get("week") or {}
    print(heading("Weekly review"))
    print(f"  trades {week.get('trades', 0)}/{week.get('budget', '?')}" + ("  OVER BUDGET" if week.get("over_budget") else ""))
    if week.get("n"):
        print(f"  {week.get('wins', 0)}/{week.get('n')} winners, average {week.get('avg_r'):+.2f}R")
    print()
    print(out.get("markdown") or "")
    return EXIT_OK


def cmd_approve(client: AxiomClient, args: argparse.Namespace) -> int:
    """Redeem an approval link. Refusals exit 3 so a script can tell them apart."""
    try:
        out = client.approve(str(args.token), dry_run=bool(getattr(args, "dry_run", False)))
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    if _json_mode():
        print_json(out)
        return EXIT_OK if out.get("status") not in ("refused",) else EXIT_REFUSED
    status = str(out.get("status") or "")
    if status == "refused":
        print(error(f"refused: {out.get('reason')}"), file=sys.stderr)
        return EXIT_REFUSED
    print(heading(f"{status} {out.get('action') or ''}".strip()))
    for key in ("symbol", "qty", "contracts", "risk_dollars", "risk_pct_nav", "ledger_id", "order_id", "remaining"):
        if out.get(key) is not None:
            print(f"  {key}: {out[key]}")
    if out.get("reason"):
        print(dim(f"  {out['reason']}"))
    return EXIT_OK


def cmd_queue(client: AxiomClient, args: argparse.Namespace) -> int:
    """Order intents waiting for the 09:35 window (or sent today)."""
    try:
        out = client.queue()
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    if _json_mode():
        print_json(out)
        return EXIT_OK
    rows = out.get("intents") or []
    print(heading(f"Queued intents ({len(rows)})"))
    if not rows:
        print(dim("  none"))
        return EXIT_OK
    for row in rows:
        print(
            "  {id}  {action:<6} {mode:<5} {status:<8} expires {when}".format(
                id=row.get("id"),
                action=row.get("action"),
                mode=row.get("mode"),
                status=row.get("status"),
                when=_when(row.get("expires_at")),
            )
        )
    return EXIT_OK


def cmd_stance(client: AxiomClient, args: argparse.Namespace) -> int:
    """The allocation stance and its bucket targets."""
    try:
        out = client.stance()
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    if _json_mode():
        print_json(out)
        return EXIT_OK
    cur = out.get("current") or {}
    targets = cur.get("targets") or {}
    print(heading(f"Stance: {cur.get('stance', 'neutral')}"))
    print(
        "  core {c:.0%} · satellite <= {s:.0%} · speculative <= {p:.0%} · risk x{m:g}".format(
            c=targets.get("core", 0.0),
            s=targets.get("satellite", 0.0),
            p=targets.get("speculative", 0.0),
            m=cur.get("risk_multiplier", 1.0),
        )
    )
    if out.get("description"):
        print(dim(f"  {out['description']}"))
    return EXIT_OK


def _when(ts: Any) -> str:
    try:
        import datetime as _dt

        return _dt.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------- parser --


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="axiom",
        description="Axiom from a terminal: ask questions, run reports, inspect the simulator.",
        epilog=(
            "Exit codes: 0 ok, 1 failed, 2 usage, 3 refused (e.g. version skew or writes disabled)."
        ),
    )
    p.add_argument("--url", default=None, help="backend base URL (default: $AXIOM_API_URL or :8000)")
    p.add_argument("--token", default=None, help="session token (default: $AXIOM_TOKEN)")
    p.add_argument("--json", action="store_true", help="machine-readable output and nothing else")
    p.add_argument("--strict", action="store_true", help="refuse to run against a different commit")
    p.add_argument("--version", action="version", version="axiom-cli")
    p.set_defaults(func=None)

    sub = p.add_subparsers(dest="command")

    lg = sub.add_parser("login", help="save a session token so authenticated commands work")
    lg.add_argument("--username", default="")
    lg.add_argument("--password", default="")
    lg.set_defaults(func=cmd_login)

    d = sub.add_parser("doctor", help="connectivity, version, provider and simulator health")
    d.set_defaults(func=cmd_doctor)

    a = sub.add_parser("ask", help="one natural-language question")
    # `nargs="*"` rather than `"+"`: argparse calls sys.exit(2) on a missing positional, and the
    # exit-code contract belongs to the command, not the parser.
    a.add_argument("question", nargs="*")
    a.add_argument("--session", default="", help="continue an existing conversation")
    a.add_argument("--max-tool-calls", type=int, default=None, dest="max_tool_calls")
    a.add_argument(
        "--skill",
        action="append",
        default=[],
        dest="skills",
        help="activate a skill for this turn (repeatable)",
    )
    a.add_argument("--quiet", action="store_true", help="hide the tool-call trace")
    a.set_defaults(func=cmd_ask)

    s = sub.add_parser("state", help="the economy simulator's current state")
    s.add_argument("--bloc", default="", help="US, CA or GLOBAL")
    s.add_argument("--refresh", action="store_true", help="re-derive anchors (slow, network)")
    s.set_defaults(func=cmd_state)

    f = sub.add_parser("forks", help="stored scenario forks")
    f.add_argument("--limit", type=int, default=20)
    f.set_defaults(func=cmd_forks)


    ar = sub.add_parser("archive", help="news archive: backfill from Finnhub, check progress, search")
    ar.add_argument("--symbols", default="", help="comma-separated tickers to backfill")
    ar.add_argument("--start", default="", help="YYYY-MM-DD (free tier: last year only)")
    ar.add_argument("--end", default="", help="YYYY-MM-DD")
    ar.add_argument("--status", action="store_true", help="show the last backfill's progress")
    ar.add_argument("--search", default="", help="as_of date: read archived headlines for that day")
    ar.add_argument("--symbol", default="", help="symbol filter for --search")
    ar.add_argument("--limit", type=int, default=20, help="rows for --search")
    ar.add_argument(
        "--no-yahoo-fallback",
        action="store_true",
        help="do not archive Yahoo headlines for symbols Finnhub refuses (TSX on the free tier)",
    )
    ar.set_defaults(func=cmd_archive)
    se = sub.add_parser("sessions", help="recent sessions")
    se.add_argument("--limit", type=int, default=25)
    se.add_argument("--kind", default="", help="filter: research, chat, economy, morning, weekly...")
    se.set_defaults(func=cmd_sessions)

    r = sub.add_parser("report", help="run a report")
    r.add_argument("kind", help=f"one of: {', '.join(REPORT_KINDS)}")
    r.add_argument("--focus", default="")
    r.add_argument("--briefing", action="store_true", help="economy only: instant, no model")
    r.add_argument("--max-tool-calls", type=int, default=None, dest="max_tool_calls")
    r.set_defaults(func=cmd_report)

    sk = sub.add_parser("skills", help="list the skill library")
    sk.add_argument("--source", default="", help="builtin, local or marketplace")
    sk.add_argument("--tag", default="")
    sk.set_defaults(func=cmd_skills)

    sk1 = sub.add_parser("skill", help="show one skill's procedure and requirements")
    sk1.add_argument("slug")
    sk1.set_defaults(func=cmd_skill)

    dg = sub.add_parser("diagnose", help="why did a run fail?")
    dg.add_argument("--session", default="", help="a specific session id")
    dg.add_argument("--kind", default="", help="e.g. morning (newest failed run of that kind)")
    dg.set_defaults(func=cmd_diagnose)

    jb = sub.add_parser("jobs", help="scheduled jobs and their last status")
    jb.set_defaults(func=cmd_jobs)

    td = sub.add_parser("today", help="the desk: mode, NAV, allocation, flags, pace")
    td.add_argument("--fx", type=float, default=1.0, help="CAD→USD rate for the core sleeve")
    td.set_defaults(func=cmd_today)

    ps = sub.add_parser("positions", help="ledger positions with their planned stop")
    ps.add_argument("--status", default="open", help="open (default), closed or all")
    ps.add_argument("--limit", type=int, default=50)
    ps.set_defaults(func=cmd_positions)

    ap = sub.add_parser("approve", help="redeem an approval link (paper by default)")
    ap.add_argument("token")
    ap.add_argument("--dry-run", action="store_true", dest="dry_run")
    ap.set_defaults(func=cmd_approve)

    q = sub.add_parser("queue", help="order intents waiting for the 09:35 window")
    q.set_defaults(func=cmd_queue)

    st = sub.add_parser("stance", help="the allocation stance (core dial) and targets")
    st.set_defaults(func=cmd_stance)

    rv = sub.add_parser("review", help="the weekly review: numbers, shadows, markdown")
    rv.set_defaults(func=cmd_review)

    pl = sub.add_parser("plugin", help="manage, scaffold, verify, and install extension plugins")
    pl_sub = pl.add_subparsers(dest="plugin_cmd")
    pl_list = pl_sub.add_parser("list", help="list installed plugins")
    pl_list.set_defaults(func=cmd_plugin_list)
    pl_new = pl_sub.add_parser("new", help="scaffold a staged Manifest v2 plugin draft")
    pl_new.add_argument("slug")
    pl_new.add_argument("--template", default="tool", choices=["tool", "strategy", "provider", "ui"])
    pl_new.add_argument("--description", default="")
    pl_new.set_defaults(func=cmd_plugin_new)
    pl_ver = pl_sub.add_parser("verify", help="verify a plugin directory in an isolated subprocess")
    pl_ver.add_argument("path")
    pl_ver.add_argument("--strict", action="store_true")
    pl_ver.add_argument("--write-receipt", action="store_true", dest="write_receipt")
    pl_ver.set_defaults(func=cmd_plugin_verify)
    pl_inst = pl_sub.add_parser("install", help="verify and install a local plugin dir or zip (lands disabled)")
    pl_inst.add_argument("source")
    pl_inst.add_argument("--overwrite", action="store_true")
    pl_inst.set_defaults(func=cmd_plugin_install)
    pl_en = pl_sub.add_parser("enable", help="enable a plugin live")
    pl_en.add_argument("slug")
    pl_en.set_defaults(func=cmd_plugin_enable)
    pl_dis = pl_sub.add_parser("disable", help="disable and unload a plugin live")
    pl_dis.add_argument("slug")
    pl_dis.set_defaults(func=cmd_plugin_disable)
    pl_rel = pl_sub.add_parser("reload", help="hot-reload all enabled plugins")
    pl_rel.set_defaults(func=cmd_plugin_reload)
    pl_cfg = pl_sub.add_parser("config", help="inspect or update plugin settings")
    pl_cfg.add_argument("slug")
    pl_cfg.add_argument("action", nargs="?", default="get", choices=["get", "set"])
    pl_cfg.add_argument("kv", nargs="?", default="", help="key=value when action is 'set'")
    pl_cfg.set_defaults(func=cmd_plugin_config)
    pl_rm = pl_sub.add_parser("remove", help="disable and remove an optional/experimental plugin directory")
    pl_rm.add_argument("slug")
    pl_rm.set_defaults(func=cmd_plugin_remove)
    pl.set_defaults(func=cmd_plugin_list)

    sub.add_parser("chat", help="interactive conversation (same as no command)")
    return p


def cmd_plugin_list(client: AxiomClient, _args) -> int:
    data = client.plugins()
    if _JSON_FLAG:
        print(json.dumps(data, indent=2, sort_keys=True))
        return 0
    for p in data.get("plugins") or []:
        state = "ON " if p.get("enabled") else "off"
        print(f"[{state}] {p.get('slug'):22s} v{p.get('version','?'):8s} ({p.get('tier','optional'):12s}) {p.get('description','')}")
    return 0


def cmd_plugin_new(_client: AxiomClient, args) -> int:
    from app.agent.tools.plugins import t_plugin_draft_init

    res = t_plugin_draft_init(
        {
            "slug": args.slug,
            "template": args.template,
            "description": args.description or f"Draft plugin {args.slug}",
        }
    )
    if _JSON_FLAG:
        print(json.dumps(res, indent=2, sort_keys=True))
    elif res.get("ok"):
        print(f"Created staging draft at {res['staging_dir']}")
    else:
        print(f"Error: {res.get('error')}")
    return 0 if res.get("ok") else 1


def cmd_plugin_verify(_client: AxiomClient, args) -> int:
    from pathlib import Path

    from app.core import plugin_registry
    from app.ext import verifier

    candidate = Path(args.path)
    if not candidate.exists():
        alt = plugin_registry.plugins_root() / args.path
        if alt.exists():
            candidate = alt
    receipt = verifier.verify_plugin(candidate, strict=bool(args.strict), write_receipt=bool(args.write_receipt))
    if _JSON_FLAG:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    else:
        print(f"Plugin: {receipt['slug']} v{receipt['version'] or '?'}  sha256:{receipt['sha256_tree'][:12]}")
        for name, res in receipt["checks"].items():
            print(f"  [{res['status'].upper():4s}] {name}")
            for e in res.get("errors") or []:
                print(f"         ERROR: {e}")
            for w in res.get("warnings") or []:
                print(f"         WARN : {w}")
        print(f"Result: {'PASS' if receipt['ok'] else 'FAIL'}")
    return 0 if receipt["ok"] else 1


def cmd_plugin_install(_client: AxiomClient, args) -> int:
    import shutil
    import tempfile
    import zipfile
    from pathlib import Path

    from app.core import plugin_registry
    from app.ext import verifier

    src = Path(args.source)
    if not src.exists():
        print(f"Error: source not found: {src}")
        return 1
    with tempfile.TemporaryDirectory(prefix="axiom_pinst_") as td:
        pkg_dir = src
        if src.is_file() and src.suffix.lower() == ".zip":
            with zipfile.ZipFile(src, "r") as zf:
                zf.extractall(td)
            found = list(Path(td).glob("*/plugin.json"))
            pkg_dir = found[0].parent if found else Path(td)
        receipt = verifier.verify_plugin(pkg_dir, strict=False, write_receipt=False)
        if not receipt["ok"]:
            print(json.dumps(receipt, indent=2) if _JSON_FLAG else f"Verification failed: {receipt['errors']}")
            return 1
        slug = str(receipt["slug"])
        root = plugin_registry.plugins_root()
        dest = root / slug
        if dest.exists():
            if not args.overwrite:
                print(f"Error: plugins/{slug} already exists (use --overwrite)")
                return 1
            shutil.rmtree(dest)
        shutil.copytree(pkg_dir, dest, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
        plugin_registry.add_disabled(root, slug)
        out = {"ok": True, "slug": slug, "path": str(dest), "enabled": False, "sha256_tree": receipt["sha256_tree"]}
        print(json.dumps(out, indent=2) if _JSON_FLAG else f"Installed {slug} disabled at {dest}")
        return 0


def cmd_plugin_enable(client: AxiomClient, args) -> int:
    res = client.plugin_enable(args.slug)
    print(json.dumps(res, indent=2) if _JSON_FLAG else (f"Enabled {args.slug}" if res.get("ok") else res.get("error")))
    return 0 if res.get("ok") else 1


def cmd_plugin_disable(client: AxiomClient, args) -> int:
    res = client.plugin_disable(args.slug)
    print(json.dumps(res, indent=2) if _JSON_FLAG else (f"Disabled {args.slug}" if res.get("ok") else res.get("error")))
    return 0 if res.get("ok") else 1


def cmd_plugin_reload(client: AxiomClient, _args) -> int:
    res = client.plugin_reload()
    print(json.dumps(res, indent=2) if _JSON_FLAG else f"Reloaded: {', '.join(res.get('reloaded') or [])}")
    return 0 if res.get("ok") else 1


def cmd_plugin_config(client: AxiomClient, args) -> int:
    if args.action == "set":
        if "=" not in (args.kv or ""):
            print("Error: pass key=value")
            return 1
        k, v = args.kv.split("=", 1)
        res = client.plugin_save_settings(args.slug, {k.strip(): v})
    else:
        res = client.plugin_settings(args.slug)
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0 if res.get("ok") else 1


def cmd_plugin_remove(client: AxiomClient, args) -> int:
    import shutil

    from app.core import plugin_registry

    try:
        client.plugin_disable(args.slug)
    except Exception:  # noqa: BLE001
        pass
    dest = plugin_registry.plugins_root() / args.slug
    if not dest.is_dir():
        print(f"Error: plugins/{args.slug} not found")
        return 1
    shutil.rmtree(dest)
    print(json.dumps({"ok": True, "removed": args.slug}) if _JSON_FLAG else f"Removed {args.slug}")
    return 0


def _configure_output_encoding() -> None:
    """Make stdout/stderr UTF-8 so a report cannot crash the terminal writer.

    On Windows the console default is cp1252. A report containing an em dash, a curly quote or a
    non-Latin script raised UnicodeEncodeError from `print()` and the command exited 1 - so the CLI
    could not display the very text it exists to show. `reconfigure` is skipped on a stream that
    lacks it (a captured pipe in tests).
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001 - a wrapped stream may refuse; not fatal
                pass


def main(argv: list[str] | None = None, *, client: AxiomClient | None = None) -> int:
    """Run the CLI. `client` is injectable so commands can be tested without a server or a patch."""
    global _JSON_FLAG

    _configure_output_encoding()

    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    _JSON_FLAG = bool(getattr(args, "json", False))

    if client is None:
        client = AxiomClient(args.url, token=args.token)

    # No subcommand, or `chat`: interactive.
    if args.command in (None, "chat"):
        from .repl import run_repl

        try:
            return run_repl(client, json_mode=_JSON_FLAG)
        except KeyboardInterrupt:
            print()
            return EXIT_OK

    try:
        return int(args.func(client, args) or 0)
    except VersionSkew as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_REFUSED
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    except KeyboardInterrupt:
        print()
        return EXIT_OK

def cmd_archive(client: AxiomClient, args: argparse.Namespace) -> int:
    """Backfill, inspect or search the point-in-time news archive."""
    if getattr(args, "status", False):
        try:
            state = client.archive_status()
        except AxiomError as exc:
            print(error(str(exc)), file=sys.stderr)
            return EXIT_FAILED
        _emit_json_or(state, _render_archive_status)
        return EXIT_OK

    if getattr(args, "search", ""):
        try:
            found = client.archive_search(
                as_of=args.search, symbol=getattr(args, "symbol", ""), limit=int(args.limit)
            )
        except AxiomError as exc:
            print(error(str(exc)), file=sys.stderr)
            return EXIT_FAILED
        if _json_mode():
            print_json(found)
            return EXIT_OK
        docs = found.get("documents") or []
        print(heading(f"Archive as of {args.search} ({len(docs)})"))
        if not docs:
            print(warn("nothing archived for that date; treat the news as unknown"))
            return EXIT_OK
        for d in docs[: int(args.limit)]:
            print(f"  {d.get('published_at', '')}  {d.get('source', ''):<10} {str(d.get('title', ''))[:90]}")
        return EXIT_OK

    raw = str(getattr(args, "symbols", "") or "").strip()
    if not raw:
        print(error("give --symbols to start a backfill, --status to inspect, or --search <date>"), file=sys.stderr)
        return EXIT_USAGE
    symbols = [s.strip().upper() for s in raw.split(",") if s.strip()]
    try:
        state = client.archive_backfill(
            symbols,
            start=args.start,
            end=args.end,
            chunk_days=int(getattr(args, "chunk_days", 90) or 90),
            yahoo_fallback=not getattr(args, "no_yahoo_fallback", False),
        )
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return EXIT_FAILED
    _emit_json_or(state, _render_archive_status)
    return EXIT_OK


def _render_archive_status(state: dict) -> None:
    print(heading("News archive backfill"))
    print(f"  running:      {'yes' if state.get('running') else 'no'}")
    print(f"  symbols:      {state.get('symbols_done', 0)}/{state.get('symbols_total', 0)}")
    print(f"  calls:        {state.get('calls', 0)}")
    print(f"  saved:        {state.get('saved', 0)}")
    if state.get("current"):
        print(f"  current:      {state['current']}")
    if state.get("fallback"):
        print(dim(f"  fallback:     {len(state['fallback'])} symbol(s) via Yahoo, "
                 f"{state.get('fallback_saved', 0)} document(s) - forward-only"))
    errors = state.get("errors") or []
    if errors:
        print(dim(f"  errors:       {len(errors)} (first: {errors[0][:100]})"))
    elif state.get("finished_at"):
        print(dim("  finished"))

