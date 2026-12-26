"""Publication audit bundles (feature #95): one zip a reviewer can verify.

The plan's requirement was "research that gets published needs a record that
survives review". A database and a UI do not satisfy that — a reviewer in two years
needs a *file*, self-describing, hash-verified, and readable without Axiom.

A bundle contains:

``manifest.json``
    schema version, when it was built, the app version and git commit, the prompt
    bundle hash, the filters used, per-file counts and a **sha256 of every member**
    — so a reader can prove nothing was altered after the fact.
``README.md``
    the human-facing provenance: what this is, which model and prompt versions
    produced it, what was redacted, and the caveats. Written for someone who has
    never seen Axiom.
``report.md``
    the published report itself.
``session.json`` / ``plans.json``
    the full records, so the bundle stands alone.
``calls.jsonl``
    every LLM call with its exact redacted request and response — one JSON object
    per line, so a 500-call bundle is still greppable and streamable.
``http.jsonl``
    every outbound API call the run made.
``prompts.json``
    the versions of the prompts that were *actually used*, with their bodies. This
    is the part that makes a result reproducible after someone edits a prompt.
``config_snapshot.json``
    the model and generation settings, with keys reduced to fingerprints.
``decisions.csv`` / ``decisions.json``
    the decision ledger rows, including any realized outcomes.
``steps.csv``
    the tool steps: which experiments ran, with what arguments, and how long.

Everything is redacted through :mod:`app.core.redact` before it is written, and the
bundle is written atomically under ``data_cache/exports/`` and recorded in
``audit_exports`` with its size and hash.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import time
import zipfile
from pathlib import Path
from typing import Any

from app.audit import build_stamp, raw_dir
from app.audit.provenance import APP_VERSION, git_sha
from app.audit.store import sha256_file
from app.core.redact import key_id, redact

log = logging.getLogger("axiom.audit.exporter")


def _store():
    """The ledger singleton, resolved at **call** time.

    Deliberately a function rather than a module-level ``from app.audit import
    audit_store`` binding: the package facade copies the function object, so a
    module-level import freezes a pointer to the *original* singleton and silently
    ignores any later patch (and, in tests, writes to the real database). Reading
    it late is the same discipline the routers use.
    """
    from app.audit.store import current_store

    return current_store()

#: Bumped when the layout changes, so a reader can tell bundles apart.
BUNDLE_SCHEMA = 1

#: Where bundles are written. ``AXIOM_EXPORT_DIR`` exists so tests (and a
#: deployment with a scratch volume) can redirect it.
#:
#: Repo-root ``data_cache/`` for the same reason as the JSONL mirror: that is the
#: app's store of record (it holds the SQLite database), and a bundle is durable
#: output, not a rebuildable cache. ``parents[3]`` is the repo root — see the note
#: on ``DEFAULT_RAW_DIR`` in :mod:`app.audit.store`.
DEFAULT_EXPORT_DIR = Path(__file__).resolve().parents[3] / "data_cache" / "exports"
EXPORT_DIR_ENV = "AXIOM_EXPORT_DIR"


def export_dir() -> Path:
    """Resolve the bundle directory (env override wins, read per call)."""
    override = os.environ.get(EXPORT_DIR_ENV, "").strip()
    return Path(override) if override else DEFAULT_EXPORT_DIR


def _jsonl(rows: list[dict]) -> str:
    """One JSON object per line — streamable, greppable, diff-friendly."""
    out = io.StringIO()
    for row in rows:
        out.write(json.dumps(row, default=str, ensure_ascii=False) + "\n")
    return out.getvalue()


def _csv(rows: list[dict], columns: list[str]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({c: _csv_cell(row.get(c)) for c in columns})
    return out.getvalue()


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _sha256_bytes(payload: bytes) -> str:
    import hashlib

    return hashlib.sha256(payload).hexdigest()


# ------------------------------------------------------------- bundle inputs --


def _bundle_sessions(scope: str, scope_id: str, since: float | None, until: float | None) -> list[dict]:
    """The session documents in scope."""
    try:
        from app.agent.store import session_store

        store = session_store()
        if scope == "session" and scope_id:
            doc = store.get(scope_id)
            return [doc] if doc else []
        out = []
        for summary in store.list():
            ts = summary.get("updated_at") or summary.get("created_at") or 0
            if since is not None and ts < since:
                continue
            if until is not None and ts > until:
                continue
            doc = store.get(summary["id"])
            if doc:
                out.append(doc)
        return out
    except Exception as exc:  # noqa: BLE001 — a bundle with no sessions is still useful
        log.warning("could not read sessions for export: %s", exc)
        return []


def _bundle_plans(scope: str, scope_id: str, sessions: list[dict]) -> list[dict]:
    """The published plans in scope (all, or the one a session produced)."""
    try:
        from app.agent.plan import plan_store

        store = plan_store()
        if scope == "plan" and scope_id:
            doc = store.get(scope_id)
            return [doc] if doc else []
        if scope == "session":
            ids = {str(s.get("plan_id") or "") for s in sessions}
            return [p for p in (store.get(i) for i in ids if i) if p]
        return [p for p in (store.get(s.get("id")) for s in store.list(limit=500)) if p]
    except Exception as exc:  # noqa: BLE001
        log.warning("could not read plans for export: %s", exc)
        return []


def _bundle_econ(scope: str, session_ids: list[str]) -> tuple[list[dict], list[dict]]:
    """The economic simulator's forks and briefings in scope.

    Scoped like everything else in the bundle: a session-scoped export carries the
    scenarios that session ran, an unscoped one carries the desk's whole simulator
    history. Both are capped, because the simulator is cheap to run and a research loop
    can generate hundreds of forks — an unbounded bundle would be unusable, and the cap is
    reported in the manifest counts rather than left implicit.

    Deliberately fail-soft: a bundle missing its simulator appendix is still a usable
    bundle, and this sits on the export path where an exception would cost the reviewer
    everything.
    """
    forks: list[dict] = []
    briefings: list[dict] = []
    try:
        from app.econ.store import current_store

        store = current_store()
        if scope == "session" and session_ids:
            for sid in session_ids:
                forks.extend(store.list_forks(session_id=sid, limit=500))
        else:
            forks = store.list_forks(limit=500)
        briefings = store.list_briefings(limit=200)

        # The listing projections omit the result/narrative blobs, so hydrate the rows we
        # are actually shipping. Guards the general rule that a list query never reads a
        # body: the bundle needs the body, so it asks for it explicitly, per row.
        hydrated: list[dict] = []
        for row in forks:
            full = store.get_fork(str(row.get("fork_id") or ""))
            hydrated.append(redact(full) if full else redact(row))
        forks = hydrated

        full_briefs: list[dict] = []
        for row in briefings:
            full = store.get_briefing(str(row.get("briefing_id") or ""))
            full_briefs.append(redact(full) if full else redact(row))
        briefings = full_briefs
    except Exception as exc:  # noqa: BLE001
        log.warning("could not read econ records for export: %s", exc)
    return forks, briefings


def _used_prompt_versions(calls: list[dict]) -> dict[str, dict]:
    """The prompt versions the calls in this bundle actually used.

    Read from the *ledger rows*, not from the registry's current state: the point
    is to reconstruct what was sent, even if the active version has since changed.
    """
    out: dict[str, dict] = {}
    try:
        from app.agent.prompts import prompt_registry

        registry = prompt_registry()
        for call in calls:
            tid = str(call.get("prompt_id") or "")
            if not tid or tid in out:
                continue
            version = int(call.get("prompt_version") or 0)
            body = registry.version_body(tid, version)
            out[tid] = {
                "version": version,
                "sha": call.get("system_sha") or "",
                "body": body if body is not None else "(body no longer available)",
                "body_available": body is not None,
            }
    except Exception as exc:  # noqa: BLE001 — provenance is best-effort by design
        log.warning("could not resolve used prompt versions: %s", exc)
    return out


def _config_snapshot() -> dict:
    """The provider/model/generation settings, with keys reduced to fingerprints."""
    try:
        from app.agent.config import AgentConfig

        cfg = AgentConfig()
        public = cfg.public(include_key=True)
        # Never ship a key. public(include_key=True) is a local convenience for the
        # Settings form; a bundle is a document that leaves the building.
        public["api_key"] = ""
        snapshot = {k: v for k, v in public.items() if not k.endswith("_api_key")}
        snapshot["finnhub_api_key"] = ""
        snapshot["alphavantage_api_key"] = ""
        snapshot["marketaux_api_key"] = ""
        return {
            "provider": snapshot.get("provider"),
            "model": snapshot.get("model"),
            "base_url": snapshot.get("base_url"),
            "temperature": snapshot.get("temperature"),
            "max_rounds": snapshot.get("max_rounds"),
            "max_tokens": snapshot.get("max_tokens"),
            "hitl": snapshot.get("hitl"),
            # A fingerprint, so a reader can tell whether the key changed between two
            # bundles without either bundle carrying the key.
            "api_key_id": key_id(cfg.api_key()),
            "api_key_set": bool(cfg.api_key()),
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("could not snapshot the agent config: %s", exc)
        return {}


# ------------------------------------------------------------------ the build --


def build_bundle(
    *,
    scope: str = "all",
    scope_id: str = "",
    since: float | None = None,
    until: float | None = None,
    include_bodies: bool = True,
    actor: str = "",
) -> dict:
    """Build one bundle. Returns its metadata (id, path, sha256, files, counts).

    ``scope`` is ``session``, ``plan``, ``range`` or ``all``. With
    ``include_bodies=False`` the call and HTTP ledgers are written as metadata only
    (model, tokens, cost, timing) — much smaller, and enough for a cost or latency
    appendix, but not enough to read back what the model was asked.
    """
    store = _store()
    # A session document carries raw tool args/results and provider errors, and a
    # plan carries the report/evidence. They are the two largest members and were
    # the only ones written without a redaction pass.
    sessions = redact(_bundle_sessions(scope, scope_id, since, until))
    plans = redact(_bundle_plans(scope, scope_id, sessions))
    session_ids = [str(s.get("id") or "") for s in sessions if s.get("id")]

    calls: list[dict] = []
    requests: list[dict] = []
    decisions: list[dict] = []
    for sid in session_ids:
        calls.extend(store.list_calls(session_id=sid, limit=1000))
        requests.extend(store.list_http(session_id=sid, limit=1000))
        decisions.extend(store.list_decisions(session_id=sid, limit=1000))
    if scope == "all":
        # An unscoped bundle describes the whole desk, including calls made outside
        # a session (a prompt test run, a one-off analysis).
        for call in store.list_calls(limit=1000):
            if call["id"] not in {c["id"] for c in calls}:
                calls.append(call)
        for row in store.list_http(limit=1000):
            if row["id"] not in {r["id"] for r in requests}:
                requests.append(row)
        for row in store.list_decisions(limit=1000):
            if row["id"] not in {d["id"] for d in decisions}:
                decisions.append(row)

    # Bodies come from the single-row getter, so the list queries above never read
    # a blob. Newest first for readability.
    calls.sort(key=lambda c: c.get("ts") or 0, reverse=True)
    requests.sort(key=lambda r: r.get("ts") or 0, reverse=True)
    decisions.sort(key=lambda d: d.get("ts") or 0, reverse=True)

    full_calls: list[dict] = []
    for call in calls:
        full = store.get_call(call["id"]) if include_bodies else call
        if full is None:
            continue
        # Belt and braces: every member is redacted again on the way out, so a row
        # written by an older build (before a redaction rule existed) cannot leak.
        full_calls.append(redact(full))
    redacted_requests = [redact(r) for r in requests]
    redacted_decisions = [redact(d) for d in decisions]

    report = _primary_report(sessions, plans)
    steps = _steps_for(sessions)
    prompts_used = _used_prompt_versions(full_calls)
    prompts_snapshot = _prompt_snapshot()
    config_snapshot = _config_snapshot()
    forks, briefings = _bundle_econ(scope, session_ids)

    stamp = build_stamp()
    generated_at = time.time()
    files: dict[str, str] = {}

    def add(name: str, payload: bytes) -> None:
        files[name] = _sha256_bytes(payload)

    manifest_core = {
        "bundle_schema": BUNDLE_SCHEMA,
        "generated_at": generated_at,
        "generated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(generated_at)),
        "app": "Axiom Trading Desk",
        "app_version": stamp["app_version"],
        "git_sha": stamp["git_sha"],
        "scope": scope,
        "scope_id": scope_id,
        "filters": {"since": since, "until": until, "include_bodies": include_bodies},
        "actor": actor,
        "counts": {
            "sessions": len(sessions),
            "plans": len(plans),
            "calls": len(full_calls),
            "http_requests": len(redacted_requests),
            "decisions": len(redacted_decisions),
            "steps": len(steps),
            "prompts_used": len(prompts_used),
            "econ_forks": len(forks),
            "econ_briefings": len(briefings),
        },
        "tokens": {
            "prompt": sum(int(c.get("tokens_prompt") or 0) for c in full_calls),
            "completion": sum(int(c.get("tokens_completion") or 0) for c in full_calls),
            "total": sum(int(c.get("tokens_total") or 0) for c in full_calls),
        },
        "cost_usd": round(sum(float(c.get("cost_usd") or 0.0) for c in full_calls), 6),
        "models": sorted({str(c.get("model") or "") for c in full_calls if c.get("model")}),
        "prompt_bundle": prompts_snapshot.get("bundle_hash", ""),
        "raw_mirror_dir": str(raw_dir()),
    }

    payloads: dict[str, bytes] = {
        "report.md": redact(report or "(no report was produced)").encode("utf-8"),
        "sessions.json": json.dumps(sessions, default=str, indent=2, ensure_ascii=False).encode("utf-8"),
        "plans.json": json.dumps(plans, default=str, indent=2, ensure_ascii=False).encode("utf-8"),
        "calls.jsonl": _jsonl(full_calls).encode("utf-8"),
        "http.jsonl": _jsonl(redacted_requests).encode("utf-8"),
        "prompts.json": json.dumps(
            {"active_bundle": prompts_snapshot, "used": prompts_used},
            indent=2, ensure_ascii=False, default=str,
        ).encode("utf-8"),
        "config_snapshot.json": json.dumps(config_snapshot, indent=2, ensure_ascii=False, default=str).encode("utf-8"),
        "decisions.json": json.dumps(redacted_decisions, indent=2, ensure_ascii=False, default=str).encode("utf-8"),
        "decisions.csv": _csv(
            redacted_decisions,
            ["id", "ts", "session_id", "plan_id", "kind", "subject", "side", "instrument",
             "confidence", "sizing", "risk_score", "reason", "outcome", "outcome_pct",
             "prompt_id", "prompt_version", "actor"],
        ).encode("utf-8"),
        "steps.csv": _csv(
            steps,
            ["step_id", "session_id", "time", "tool", "ok", "duration_s", "args", "summary"],
        ).encode("utf-8"),
        # Economic simulator provenance. A fork is a counterfactual the desk ran and a
        # briefing is prose that can move a position, so both have to be reconstructible
        # by a reviewer: the fork's shocks, seed, parent snapshot and full result, and the
        # briefing's exact prompt version. Without these the bundle would show what the
        # model *said* without showing what it was reasoning from.
        "econ_forks.json": json.dumps(
            redact(forks), indent=2, ensure_ascii=False, default=str
        ).encode("utf-8"),
        "econ_briefings.json": json.dumps(
            redact(briefings), indent=2, ensure_ascii=False, default=str
        ).encode("utf-8"),
    }
    for name, payload in payloads.items():
        add(name, payload)

    manifest = {**manifest_core, "files": files}
    # The README is a real member and must be verifiable too. It is built from the
    # manifest that predates its own hash (manifest.json itself is the root of trust
    # and deliberately does not self-hash), then its hash is added before the final
    # manifest is serialized.
    readme_text = _readme(manifest, prompts_used, config_snapshot)
    files["README.md"] = _sha256_bytes(readme_text.encode("utf-8"))
    manifest = {**manifest_core, "files": files}
    payloads["manifest.json"] = json.dumps(manifest, indent=2, ensure_ascii=False, default=str).encode("utf-8")
    payloads["README.md"] = readme_text.encode("utf-8")

    target_dir = export_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    export_id = _new_export_id(scope, scope_id)
    path = target_dir / f"{export_id}.zip"
    # Write to a temp name then rename, so a crash cannot leave a half-written
    # bundle that looks complete.
    tmp = path.with_suffix(".zip.part")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in sorted(payloads.items()):
            zf.writestr(name, payload)
    tmp.replace(path)

    digest = sha256_file(path)
    bytes_written = path.stat().st_size
    store.record_export(
        id=export_id,
        ts=generated_at,
        scope=scope,
        scope_id=scope_id,
        kind="bundle",
        format="zip",
        path=str(path),
        bytes=bytes_written,
        sha256=digest,
        files=sorted(payloads),
        filters={"since": since, "until": until, "include_bodies": include_bodies},
        actor=actor,
    )
    log.info("built audit bundle %s (%d files, %d bytes)", export_id, len(payloads), bytes_written)
    return {
        "export_id": export_id,
        "path": str(path),
        "bytes": bytes_written,
        "sha256": digest,
        "files": sorted(payloads),
        "manifest": manifest,
    }


def _new_export_id(scope: str, scope_id: str) -> str:
    import uuid
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    # scope_id comes from the request body and was used verbatim in the filename,
    # so ``../../x`` could write the bundle outside export_dir().
    suffix = "".join(ch for ch in str(scope_id or scope or "all") if ch.isalnum() or ch in "-_")[:12] or "all"
    return f"{stamp}-{scope}-{suffix}-{uuid.uuid4().hex[:6]}"


def _primary_report(sessions: list[dict], plans: list[dict]) -> str:
    """The report a reader should see first: the newest session's, else a plan's."""
    for session in sorted(sessions, key=lambda s: s.get("created_at") or 0, reverse=True):
        if (session.get("report") or "").strip():
            return str(session["report"])
    for plan in sorted(plans, key=lambda p: p.get("ts") or 0, reverse=True):
        if (plan.get("report") or "").strip():
            return str(plan["report"])
    return ""


def _steps_for(sessions: list[dict]) -> list[dict]:
    """Every tool step across the scoped sessions, flattened for CSV."""
    rows: list[dict] = []
    for session in sessions:
        sid = str(session.get("id") or "")
        for step in session.get("steps") or []:
            if not isinstance(step, dict):
                continue
            rows.append(
                {
                    "step_id": step.get("step_id") or "",
                    "session_id": sid,
                    "time": step.get("time") or step.get("ts") or "",
                    "tool": step.get("tool") or "",
                    "ok": step.get("ok", True),
                    "duration_s": step.get("duration_s"),
                    "args": step.get("args") or {},
                    "summary": step.get("summary") or "",
                }
            )
    rows.sort(key=lambda r: r.get("time") or 0)
    return rows


def _prompt_snapshot() -> dict:
    try:
        from app.agent.prompts import prompt_registry

        return prompt_registry().resolve_bundle()
    except Exception as exc:  # noqa: BLE001
        log.warning("could not resolve the prompt bundle for export: %s", exc)
        return {"bundle_hash": "", "entries": {}}


# ------------------------------------------------------------------- readme --


def _readme(manifest: dict, prompts_used: dict, config: dict) -> str:
    """The human-facing provenance document.

    Written for someone who has never seen Axiom: what this is, how to check it,
    which model and prompt versions produced it, and what it does *not* prove.
    """
    counts = manifest.get("counts", {})
    models = ", ".join(manifest.get("models") or []) or "(none recorded)"
    lines = [
        "# Axiom research audit bundle",
        "",
        f"Generated **{manifest.get('generated_at_iso')}** by Axiom Trading Desk "
        f"v{manifest.get('app_version')} (`{manifest.get('git_sha') or 'unknown commit'}`).",
        "",
        "This bundle is the complete record of what the research agent did: which model it "
        "called, what it asked, what came back, which tools it ran, what it decided, and "
        "which prompts it used. It is meant to make the result checkable rather than trusted.",
        "",
        "## What is in here",
        "",
        "| File | What it holds |",
        "|---|---|",
        "| `report.md` | the published report |",
        "| `manifest.json` | counts, the model, and a SHA-256 for every file in the bundle |",
        "| `econ_forks.json` | every economic scenario run: its shocks, seed, parent snapshot and full result |",
        "| `econ_briefings.json` | generated economic briefings, each with the exact prompt version that produced it |",
        "| `calls.jsonl` | every LLM call, with its exact request and response (one JSON object per line) |",
        "| `http.jsonl` | every outbound API call the run made (news, quotes, sentiment, …) |",
        "| `prompts.json` | the prompt versions actually used, with their bodies |",
        "| `config_snapshot.json` | the model and generation settings |",
        "| `decisions.csv` / `decisions.json` | one row per trade decision, with its reasoning and outcome |",
        "| `steps.csv` | every tool call: what ran, with what arguments, how long it took |",
        "| `sessions.json` / `plans.json` | the full stored records |",
        "",
        "## How to check it",
        "",
        "1. **Verify the files are unaltered.** Every member's SHA-256 is in `manifest.json`:",
        "",
        "   ```bash",
        "   python - <<'PY'",
        "   import hashlib, json, zipfile",
        "   z = zipfile.ZipFile('THIS_FILE.zip')",
        "   man = json.loads(z.read('manifest.json'))",
        "   for name, want in man['files'].items():",
        "       got = hashlib.sha256(z.read(name)).hexdigest()",
        "       print('OK ' if got == want else 'MISMATCH ', name)",
        "   PY",
        "   ```",
        "",
        "2. **Read one call end to end** — the request the model received and what it answered:",
        "",
        "   ```bash",
        "   head -1 calls.jsonl | python -m json.tool",
        "   ```",
        "",
        "3. **Confirm which prompt produced the report.** `prompts.json` holds the body of each",
        "   prompt version the calls used, so the text can be read years later even if the",
        "   prompt has since been edited.",
        "",
        "## Provenance",
        "",
        f"- **Model(s) used:** {models}",
        f"- **Prompt bundle hash:** `{manifest.get('prompt_bundle') or '(unavailable)'}`",
        f"- **App version:** {manifest.get('app_version')} · **commit:** {manifest.get('git_sha') or 'unknown'}",
        f"- **Provider settings:** temperature {config.get('temperature')}, "
        f"max_rounds {config.get('max_rounds')}, max_tokens {config.get('max_tokens')}",
        f"- **API key:** {'present (fingerprint ' + str(config.get('api_key_id')) + ')' if config.get('api_key_set') else 'not recorded'}",
        "",
        "## Contents",
        "",
        f"- sessions: {counts.get('sessions', 0)}",
        f"- plans: {counts.get('plans', 0)}",
        f"- LLM calls: {counts.get('calls', 0)}",
        f"- outbound API calls: {counts.get('http_requests', 0)}",
        f"- decisions: {counts.get('decisions', 0)}",
        f"- tool steps: {counts.get('steps', 0)}",
        f"- prompt versions used: {counts.get('prompts_used', 0)}",
        f"- tokens: {manifest.get('tokens', {}).get('total', 0):,} "
        f"(prompt {manifest.get('tokens', {}).get('prompt', 0):,} / "
        f"completion {manifest.get('tokens', {}).get('completion', 0):,})",
        f"- estimated cost: ${manifest.get('cost_usd', 0)}",
        "",
    ]
    if prompts_used:
        lines += ["## Prompt versions used", "", "| Prompt | Version |", "|---|---|"]
        for tid, info in sorted(prompts_used.items()):
            lines.append(f"| `{tid}` | v{info.get('version')} |")
        lines.append("")

    lines += [
        "## Caveats — read these before citing",
        "",
        "- **Token counts and cost may be estimates.** Local model servers often report no",
        "  usage at all; those rows are flagged (`tokens_estimated`) and are derived from",
        "  character counts. Cloud providers report real numbers.",
        "- **No credential is in this bundle.** Every secret is **redacted** at capture time —",
        "  in headers, URL query strings, request bodies and provider error text alike — and each",
        "  row records how many values were removed. Only a non-reversible fingerprint of the",
        "  active API key is kept, so key rotation stays visible without the key itself.",
        "- **Tool results are stored as captured.** A tool's own caveats (a modelled options",
        "  surface, a stale cache) are the tool's, not this bundle's.",
        "- **A prompt edit does not invalidate a bundle.** Prompts are versioned, and",
        "  `prompts.json` holds the exact body used — but a bundle built later will cite a",
        "  different version if the prompt changed in between.",
        "- **This is a record of what the machinery did**, not a statement that the research",
        "  is correct. The decisions carry their realized outcomes where they were scored;",
        "  where they were not, `outcome` is empty.",
        "",
        f"_Bundle schema {manifest.get('bundle_schema')} · "
        f"{len(manifest.get('files', {}))} files · "
        f"sha256 {manifest.get('files', {}).get('manifest.json', '')[:16] if manifest.get('files') else ''}_",
        "",
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ delivery --


def bundle_path(export_id: str) -> Path | None:
    """The zip for a recorded export, or None when it is gone.

    Checks the recorded path first, then the export directory — a bundle moved
    between directories should still be findable by id.
    """
    try:
        row = _store().get_export(export_id)
    except Exception:  # noqa: BLE001
        row = None
    if not row:
        return None
    recorded = Path(str(row.get("path") or ""))
    if recorded.is_file():
        return recorded
    candidate = export_dir() / f"{export_id}.zip"
    return candidate if candidate.is_file() else None


def prune_bundles(keep: int = 50) -> int:
    """Delete the oldest bundle files beyond ``keep`` (best-effort).

    Only the *files*: the ``audit_exports`` rows stay, because "a bundle was built
    and handed over" is part of the audit record even after the file is gone.
    """
    try:
        rows = _store().list_exports(limit=1000)
    except Exception:  # noqa: BLE001
        return 0
    removed = 0
    for row in rows[max(0, keep):]:
        path = Path(str(row.get("path") or ""))
        try:
            if path.is_file():
                path.unlink()
                removed += 1
        except OSError as exc:
            log.warning("could not remove old bundle %s: %s", path, exc)
    return removed


__all__ = [
    "BUNDLE_SCHEMA",
    "APP_VERSION",
    "build_bundle",
    "bundle_path",
    "export_dir",
    "git_sha",
    "prune_bundles",
]
