"""The interactive `axiom` REPL.

Deliberately small. A terminal client for Axiom needs conversation, a few slash commands, and a
`!` passthrough that runs a local shell command without spending a model turn. A full TUI is weeks
of work and Hermes already has one -- the point here is a good *client*, reachable over MCP too.

The `!` escape is worth its few lines: it makes the prompt a real terminal, so `!git status` or
`!ls reports/` costs no tokens and does not enter the conversation.
"""

from __future__ import annotations

import sys

from .client import AxiomClient, AxiomError
from .render import bold, dim, error, heading, kv, ok, warn, wrap_text

__all__ = ["run_repl"]

HELP = """
Commands
  /help              this text
  /new               start a new conversation
  /session           show the current session id
  /sessions [kind]   recent sessions (kind: research, chat, economy, ...)
  /state [US|CA|GLOBAL]   the economy simulator's state
  /report <kind>     economy | morning | weekly | portfolio | crypto | briefing
  /doctor            connectivity and version check
  /quit              leave

  !<command>         run a shell command locally (no model call, not in the conversation)
  anything else      a question: sent to Axiom as a conversational turn
"""


def run_repl(client: AxiomClient, *, json_mode: bool = False) -> int:
    """Interactive loop. Returns the process exit code."""
    try:
        info = client.check_version(strict=False)
    except AxiomError as exc:
        print(error(str(exc)), file=sys.stderr)
        return 1

    session_id = ""
    print(heading("Axiom"))
    print(dim(f"  {info['base_url']}  ·  server {info['server_version'] or '?'}  ·  {info['server_git_sha'] or '?'}"))
    if info["skew"]:
        print(warn(f"  warning: this CLI is at {info['local_git_sha']}, the server at {info['server_git_sha']}"))
    print(dim("  /help for commands, !<cmd> for a local shell command, /quit to leave"))
    print()

    while True:
        try:
            line = input(bold("axiom> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not line:
            continue

        # ---- shell passthrough: no model call, nothing added to the conversation
        if line.startswith("!"):
            _shell(line[1:].strip())
            continue

        if line.startswith("/"):
            handled, session_id, code = _slash(client, line, session_id)
            if handled == "quit":
                return 0
            if code:
                return code
            continue

        # ---- a question
        try:
            out = client.chat(line, session_id=session_id)
        except AxiomError as exc:
            print(error(f"  {exc}"))
            continue
        session_id = out.get("session_id") or session_id
        for c in out.get("tool_calls") or []:
            mark = ok("ok ") if c.get("ok") else error("ERR")
            print(dim(f"  {mark} {c.get('tool')} ({c.get('duration_s')}s) {c.get('summary') or ''}"))
        body = str(out.get("reply") or out.get("error") or "").strip()
        print(wrap_text(body) if body else warn("  (no reply)"))
        print()


def _shell(command: str) -> None:
    """Run a local command, streamed through. Never enters the conversation."""
    import subprocess

    if not command:
        print(dim("  usage: !<shell command>"))
        return
    try:
        subprocess.run(command, shell=True, check=False)
    except Exception as exc:  # noqa: BLE001
        print(error(f"  ! failed: {exc}"))


def _slash(client: AxiomClient, line: str, session_id: str):
    """Handle a /command. Returns (action, session_id, exit_code)."""
    parts = line.split()
    cmd = parts[0].lower()
    args = parts[1:]

    if cmd in ("/quit", "/exit"):
        return "quit", session_id, 0
    if cmd in ("/help", "/?"):
        print(HELP)
        return "", session_id, 0
    if cmd == "/new":
        session_id = ""
        print(dim("  new conversation"))
        return "", session_id, 0
    if cmd == "/session":
        print(dim(f"  session: {session_id or '(none yet — ask something)'}"))
        return "", session_id, 0
    if cmd == "/sessions":
        kind = args[0] if args else ""
        try:
            rows = client.sessions(limit=15)
        except AxiomError as exc:
            print(error(f"  {exc}"))
            return "", session_id, 0
        if kind:
            rows = [r for r in rows if str(r.get("kind")) == kind]
        from .render import table

        print(table([{"id": r.get("id"), "kind": r.get("kind"), "title": str(r.get("title") or "")[:48]} for r in rows], [("id", "id"), ("kind", "kind"), ("title", "title")]))
        return "", session_id, 0
    if cmd == "/state":
        bloc = args[0].upper() if args else ""
        try:
            state = client.econ_state()
        except AxiomError as exc:
            print(error(f"  {exc}"))
            return "", session_id, 0
        meta = state.get("model_metadata") or {}
        print(dim(f"  simulated — calibrated: {'yes' if meta.get('calibrated') else 'no'}"))
        for name, bloc_state in ((state.get("macro") or state.get("blocs") or {})).items():
            if bloc and name.upper() != bloc:
                continue
            print(bold(f"  {name}"))
            print(kv([(k, v) for k, v in (bloc_state or {}).items() if "rate" in k or "spread" in k][:6], indent=4))
        return "", session_id, 0
    if cmd == "/report":
        kind = args[0].lower() if args else "briefing"
        try:
            if kind in ("briefing", "economy"):
                out = client.econ_report(deterministic_only=(kind == "briefing"))
            elif kind == "morning":
                out = client.morning_brief()
            elif kind == "weekly":
                out = client.weekly_brief()
            elif kind == "portfolio":
                out = client.portfolio_review()
            else:
                out = client.crypto_brief()
        except AxiomError as exc:
            print(error(f"  {exc}"))
            return "", session_id, 0
        print(wrap_text(str(out.get("report_md") or out.get("report") or out.get("error") or "")))
        return "", session_id, 0
    if cmd == "/doctor":
        from .cli import cmd_doctor

        class _A:
            strict = False

        cmd_doctor(client, _A())
        return "", session_id, 0

    print(warn(f"  unknown command {cmd}; /help for the list"))
    return "", session_id, 0
