#!/usr/bin/env python3
"""axiom_remote.py — CLI for triggering and monitoring Axiom agent briefs over HTTP.

Stdlib-only so it runs with any Python 3 installation.  Talks to the FastAPI
backend on http://127.0.0.1:8000.

Subcommands:
    trigger  morning|weekly       POST a new brief session
    status   <session_id>         One-line summary of a session
    wait     <session_id>         Poll until done/failed/timeout
    report   <session_id>         Print the full report markdown
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# Ensure stdout can handle Unicode on Windows (CP1252 consoles).
if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

BASE = "http://127.0.0.1:8000"

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _get(path: str) -> dict:
    """GET *path* and return parsed JSON.  Exits non-zero on HTTP errors."""
    url = BASE + path
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = json.loads(exc.read().decode()).get("detail", str(exc))
        except Exception:
            body = str(exc)
        print(f"ERROR {exc.code}: {body}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as exc:
        print(f"ERROR: cannot reach {url} — {exc.reason}", file=sys.stderr)
        sys.exit(1)


def _post(path: str, body: dict) -> dict:
    """POST JSON *body* to *path* and return parsed JSON response."""
    url = BASE + path
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body_err = ""
        try:
            body_err = json.loads(exc.read().decode()).get("detail", str(exc))
        except Exception:
            body_err = str(exc)
        print(f"ERROR {exc.code}: {body_err}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as exc:
        print(f"ERROR: cannot reach {url} — {exc.reason}", file=sys.stderr)
        sys.exit(1)


def _delete(path: str) -> dict:
    """DELETE *path* and return parsed JSON response."""
    url = BASE + path
    req = urllib.request.Request(url, method="DELETE", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body_err = ""
        try:
            body_err = json.loads(exc.read().decode()).get("detail", str(exc))
        except Exception:
            body_err = str(exc)
        print(f"ERROR {exc.code}: {body_err}", file=sys.stderr)
        sys.exit(1)
    except urllib.error.URLError as exc:
        print(f"ERROR: cannot reach {url} — {exc.reason}", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Timestamp formatting
# ---------------------------------------------------------------------------

def _ts(epoch: float | None) -> str:
    """Format an epoch timestamp to ISO-8601 UTC (or 'N/A')."""
    if epoch is None:
        return "N/A"
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Trade-plan idea count (defensive: trade_plan can be a list or a dict)
# ---------------------------------------------------------------------------

def _idea_count(session: dict) -> int:
    tp = session.get("trade_plan")
    if tp is None:
        return 0
    if isinstance(tp, list):
        return len(tp)
    if isinstance(tp, dict):
        ideas = tp.get("ideas")
        return len(ideas) if isinstance(ideas, list) else 0
    return 0


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def cmd_trigger(args: argparse.Namespace) -> None:
    kind = args.kind
    if kind not in ("morning", "weekly"):
        print(f"ERROR: unknown kind '{kind}' — use 'morning' or 'weekly'", file=sys.stderr)
        sys.exit(1)
    result = _post(f"/api/agent/{kind}-brief", {"run": True})
    sid = result.get("id", "unknown")
    status = result.get("status", "?")
    title = result.get("title", "(no title)")
    print(f"Session {sid}  status={status}  title={title}")


def cmd_status(args: argparse.Namespace) -> None:
    session = _get(f"/api/agent/sessions/{args.session_id}")
    status = session.get("status", "?")
    runs = session.get("runs", 0)
    report = session.get("report") or ""
    report_len = len(report)
    ideas = _idea_count(session)
    updated = _ts(session.get("updated_at"))
    ideas_str = f" ideas={ideas}" if ideas else ""
    print(f"[{status}] runs={runs} report={report_len}ch{ideas_str}  updated={updated}")


def cmd_wait(args: argparse.Namespace) -> None:
    sid = args.session_id
    interval = args.interval
    timeout_min = args.timeout_min
    deadline = time.monotonic() + timeout_min * 60
    last_status = ""
    while True:
        session = _get(f"/api/agent/sessions/{sid}")
        status = session.get("status", "?")
        now = datetime.now().strftime("%H:%M:%S")
        if status != last_status:
            print(f"[{now}] status -> {status}")
            last_status = status
        if status == "done":
            preview = session.get("report_preview") or session.get("report") or "(empty)"
            print(f"\n{preview}")
            sys.exit(0)
        if status in ("error", "failed"):
            print(f"\nSession ended with status '{status}'.", file=sys.stderr)
            sys.exit(1)
        if time.monotonic() >= deadline:
            print(f"\nTimeout after {timeout_min} min (status was '{status}').", file=sys.stderr)
            sys.exit(2)
        time.sleep(interval)


def cmd_report(args: argparse.Namespace) -> None:
    session = _get(f"/api/agent/sessions/{args.session_id}")
    report = session.get("report") or ""
    if not report.strip():
        report = session.get("report_preview") or "(no report yet)"
    print(report)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        prog="axiom_remote",
        description="Trigger and monitor Axiom Trading Desk research briefs over HTTP.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # trigger
    p_trigger = sub.add_parser("trigger", help="Start a new brief session")
    p_trigger.add_argument("kind", choices=["morning", "weekly"], help="Brief kind")
    p_trigger.set_defaults(func=cmd_trigger)

    # status
    p_status = sub.add_parser("status", help="One-line session summary")
    p_status.add_argument("session_id", help="Session ID (first 12 chars)")
    p_status.set_defaults(func=cmd_status)

    # wait
    p_wait = sub.add_parser("wait", help="Poll session until terminal status")
    p_wait.add_argument("session_id", help="Session ID")
    p_wait.add_argument("--timeout-min", type=float, default=30, help="Max wait in minutes (default 30)")
    p_wait.add_argument("--interval", type=float, default=20, help="Poll interval in seconds (default 20)")
    p_wait.set_defaults(func=cmd_wait)

    # report
    p_report = sub.add_parser("report", help="Print full report markdown")
    p_report.add_argument("session_id", help="Session ID")
    p_report.set_defaults(func=cmd_report)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
