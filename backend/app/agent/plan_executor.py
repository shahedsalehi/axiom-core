"""Plan-as-Contract DAG executor (P1-1 Compiler Lite).

Compiles a :class:`PlanSpec` and runs it layer by layer: sibling tasks in one
layer run concurrently (ThreadPoolExecutor), downstream tasks wait for their
``consumes`` set. Dataframes flow tool -> tool via ``{{taskId.field}}`` refs —
no codegen, no exec. Validators gate every task output (max 2 retries with
advice); a failed task fails its dependents but never its siblings, so runs
finish ``done`` or ``partial`` — never half-lost.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..core import db
from .plan_schema import REF_RE, PlanSpec, TaskSpec, hash_plan, topo_layers
from .validators import _rows_of, validate_all

log = logging.getLogger("axiom.agent.dag")

#: Validation/tool retries per task (initial try + 2 retries with advice).
MAX_TASK_RETRIES = 2

DEFAULT_DAG_ROOT = Path(__file__).resolve().parent.parent.parent / "data_cache" / "agent" / "dag"
DEFAULT_ARTIFACTS_ROOT = Path(__file__).resolve().parent.parent.parent / "data_cache" / "agent" / "artifacts"

# Re-exported so call sites only need this module (spec §9 puts topo_layers
# on the executor; the canonical implementation lives in plan_schema).
__all__ = [
    "topo_layers",
    "DagStore",
    "expand_refs",
    "run_task",
    "execute_plan",
    "evidence_coverage",
    "synthesize_report",
    "dag_store",
]


# ---------------------------------------------------------------------------
# Ref expansion
# ---------------------------------------------------------------------------


def _lookup(result: Any, path: str) -> Any:
    node = result
    for part in path.split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list):
            try:
                node = node[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return node


def _expand_string(text: str, outputs: dict[str, Any]) -> Any:
    # A bare "{{task.field}}" ref resolves to the raw value (dicts/lists
    # survive); embedded refs stringify.
    m = re.fullmatch(r"\{\{\s*([A-Za-z0-9][A-Za-z0-9_-]*)\.([A-Za-z0-9_.]+)\s*\}\}", text)
    if m:
        return _lookup(outputs.get(m.group(1)), m.group(2))
    def _sub(match: re.Match) -> str:
        val = _lookup(outputs.get(match.group(1)), match.group(2))
        if val is None:
            return ""
        if isinstance(val, (dict, list)):
            return json.dumps(val, default=str)
        return str(val)

    return REF_RE.sub(_sub, text)


def expand_refs(node: Any, outputs: dict[str, Any]) -> Any:
    """Recursively resolve ``{{taskId.field}}`` refs against task outputs."""
    if isinstance(node, str):
        return _expand_string(node, outputs)
    if isinstance(node, dict):
        return {k: expand_refs(v, outputs) for k, v in node.items()}
    if isinstance(node, list):
        return [expand_refs(v, outputs) for v in node]
    if isinstance(node, tuple):
        return [expand_refs(v, outputs) for v in node]
    return node


# ---------------------------------------------------------------------------
# JSON safety + summaries
# ---------------------------------------------------------------------------


def _jsafe(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _jsafe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsafe(x) for x in v]
    if isinstance(v, float):
        if v != v or v in (math.inf, -math.inf):
            return None
        return v
    return v


def _summarize(result: Any, limit: int = 1800) -> str:
    try:
        text = json.dumps(_jsafe(result), default=str)
    except (TypeError, ValueError):
        text = str(result)
    return text if len(text) <= limit else text[:limit] + "...[truncated]"


# ---------------------------------------------------------------------------
# Single task
# ---------------------------------------------------------------------------


def run_task(
    spec: TaskSpec,
    outputs: dict[str, Any],
    task_hash: str = "",
    shared_cache: dict[str, Any] | None = None,
    artifacts_dir: Path | None = None,
    run_id: str = "",
) -> dict[str, Any]:
    """Run one contract task: expand refs, invoke the tool, validate, persist.

    Returns an artifact record {task_id, tool, status, retries, cached,
    errors, hash, path, kind, summary}. Never raises — tool crashes and
    validation failures are recorded, so siblings always survive.
    """
    from .tools import invoke_tool

    shared_cache = shared_cache if shared_cache is not None else {}
    args = expand_refs(spec.tool_args, outputs)
    if not isinstance(args, dict):
        args = {}
    sig = json.dumps({"name": spec.tool, "args": _jsafe(args)}, sort_keys=True, default=str)
    errors: list[str] = []
    retries = 0
    cached = False
    t0 = time.time()

    if sig in shared_cache:
        # Panel-style dedup (§9): an identical (tool, args) experiment in this
        # run is computed once. Unlike panel.py (which shares short summaries
        # between members) the DAG shares the FULL result, because downstream
        # tasks consume it through {{taskId.field}} refs.
        result = shared_cache[sig]
        cached = True
        ok = True
    else:
        result: Any = None
        ok = False
        attempt_args = dict(args)
        for attempt in range(MAX_TASK_RETRIES + 1):
            retries = attempt
            try:
                result = invoke_tool(spec.tool, attempt_args)
                ok = True
            except Exception as exc:  # noqa: BLE001 — recorded, not raised
                result = {"error": f"{spec.tool} failed: {exc}"}
                errors.append(str(result["error"]))
                ok = False
                break
            verrs = validate_all(result, spec)
            if not verrs:
                break
            ok = False
            advice = "; ".join(verrs)
            errors.append(f"attempt {attempt + 1}: {advice}")
            if attempt < MAX_TASK_RETRIES:
                # Retry with the validator advice attached (tool handlers
                # ignore unknown keys; the advice only changes the retry).
                attempt_args = dict(args)
                attempt_args["_dag_advice"] = advice
                result = {"error": advice}
            else:
                result = {"error": advice}
        if ok:
            shared_cache[sig] = result

    dt = round(time.time() - t0, 2)
    status = "ok" if ok else "fail"
    if cached:
        status = "cached"
    path_str = ""
    kind = spec.produces.kind
    if artifacts_dir is not None and run_id:
        path_str = _write_artifact(artifacts_dir, spec, result, cached)
        if path_str.endswith(".json"):
            kind = "json"
        elif path_str.endswith(".parquet"):
            kind = "dataframe"
    record = {
        "task_id": spec.id,
        "tool": spec.tool,
        "status": "cached" if cached else ("ok" if ok else "fail"),
        "retries": retries,
        "cached": cached,
        "errors": errors,
        "hash": task_hash,
        "path": path_str,
        "kind": kind,
        "duration_s": dt,
        "summary": _summarize(result),
    }
    _ = status
    return record


def _write_artifact(artifacts_dir: Path, spec: TaskSpec, result: Any, cached: bool) -> str:
    """Persist a task result; dataframes -> parquet, everything else -> json."""
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    rows = _rows_of(result) if not cached else None
    if spec.produces.kind == "dataframe" and rows:
        try:
            import pandas as pd

            df = pd.DataFrame(rows)
            path = artifacts_dir / f"{spec.id}.parquet"
            df.to_parquet(path, index=False)
            return str(path)
        except Exception:  # noqa: BLE001 — parquet is best-effort, json always works
            log.debug("Parquet write failed for task '%s', falling back to json.", spec.id)
    path = artifacts_dir / f"{spec.id}.json"
    try:
        path.write_text(json.dumps(_jsafe(result), default=str, indent=1)[:2_000_000], encoding="utf-8")
    except (OSError, TypeError, ValueError):
        path.write_text(json.dumps({"error": "unserializable result"}, default=str), encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------------------
# Plan execution
# ---------------------------------------------------------------------------


def execute_plan(
    plan: PlanSpec,
    store: Any | None = None,
    session_id: str = "",
    run_id: str = "",
    max_workers: int = 4,
    artifacts_root: Path | None = None,
    dagstore: DagStore | None = None,
    plan_id: str = "",
) -> dict[str, Any]:
    """Run a whole plan layer by layer. Returns {run_id, artifacts, hashes,
    status} where status is ``done`` (all ok/cached) or ``partial``."""
    run_id = run_id or str(uuid.uuid4())[:12]
    layers = topo_layers(plan)  # raises on cycles before anything runs
    hashes = hash_plan(plan)
    artifacts_root = Path(artifacts_root) if artifacts_root else DEFAULT_ARTIFACTS_ROOT
    artifacts_dir = artifacts_root / run_id

    outputs: dict[str, Any] = {}
    artifacts: dict[str, dict] = {}
    shared_cache: dict[str, Any] = {}
    lock = threading.Lock()
    failed: set[str] = set()

    dagstore = dagstore
    # The run belongs to the plan's bucket, not to whoever happened to start it.
    owner = ""
    if dagstore is not None:
        owner = str((dagstore.get_plan(plan_id) or {}).get("owner_user") or "")
    if dagstore is not None:
        dagstore.save_run(
            {
                "run_id": run_id,
                "plan_id": plan_id,
                "title": plan.title,
                "status": "running",
                "session_id": session_id,
                "started_at": time.time(),
                "layers": [[t.id for t in layer] for layer in layers],
                "hashes": hashes,
                "artifacts": {},
                "owner_user": owner,
            }
        )

    def _run_one(spec: TaskSpec) -> tuple[str, dict[str, Any], Any]:
        try:
            upstream_failed = [c for c in spec.consumes if c in failed]
            if upstream_failed:
                rec = {
                    "task_id": spec.id,
                    "tool": spec.tool,
                    "status": "fail",
                    "retries": 0,
                    "cached": False,
                    "errors": [f"upstream task(s) failed: {', '.join(upstream_failed)}; tool not invoked."],
                    "hash": hashes.get(spec.id, ""),
                    "path": "",
                    "kind": spec.produces.kind,
                    "duration_s": 0.0,
                    "summary": "skipped: upstream failed.",
                }
                return spec.id, rec, None
            with lock:
                snapshot = dict(outputs)
            rec = run_task(spec, snapshot, hashes.get(spec.id, ""), shared_cache, artifacts_dir, run_id)
            result: Any = None
            if rec["status"] in ("ok", "cached"):
                if not rec["summary"].endswith("...[truncated]"):
                    try:
                        result = json.loads(rec["summary"])
                    except (TypeError, ValueError):
                        result = None
                if result is None:
                    # Recover the full result from the shared cache for
                    # downstream refs (the summary may be truncated).
                    args = expand_refs(spec.tool_args, snapshot)
                    sig = json.dumps(
                        {"name": spec.tool, "args": _jsafe(args if isinstance(args, dict) else {})},
                        sort_keys=True,
                        default=str,
                    )
                    result = shared_cache.get(sig)
            return spec.id, rec, result
        except Exception as exc:  # noqa: BLE001 — siblings must survive
            log.exception("DAG task '%s' crashed.", spec.id)
            return spec.id, {
                "task_id": spec.id,
                "tool": spec.tool,
                "status": "fail",
                "retries": 0,
                "cached": False,
                "errors": [f"executor crash: {exc}"],
                "hash": hashes.get(spec.id, ""),
                "path": "",
                "kind": spec.produces.kind,
                "duration_s": 0.0,
                "summary": f"executor crash: {exc}",
            }, None

    for layer in layers:
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(layer)))) as ex:
            futures = [ex.submit(_run_one, spec) for spec in layer]
            for fut in futures:
                try:
                    tid, rec, result = fut.result()
                except Exception:  # noqa: BLE001
                    # A task that raised is skipped entirely. NOTE: unlike the
                    # outer crash handler (which records "executor crash: {exc}"),
                    # this path records nothing at all -- flagged rather than
                    # changed during the merge, because inventing a failure record
                    # here is a behaviour change, not a lint fix.
                    continue
                artifacts[tid] = rec
                if rec["status"] == "fail":
                    failed.add(tid)
                elif result is not None:
                    with lock:
                        outputs[tid] = result
                if store is not None and session_id:
                    # SessionStore.append_step parity with runner.py: every
                    # task lands in the session audit trail like a tool step.
                    try:
                        if store.get(session_id) is not None:
                            store.append_step(
                                session_id,
                                {
                                    "time": time.time(),
                                    "tool": rec["tool"],
                                    "args": {"dag_task": tid, "dag_run": run_id},
                                    "ok": rec["status"] in ("ok", "cached"),
                                    "duration_s": rec.get("duration_s", 0.0),
                                    "summary": f"[dag:{tid}] {rec['summary']}",
                                },
                            )
                    except Exception:  # noqa: BLE001 — audit must never break a run
                        pass

    status = "done" if not failed else "partial"
    report, trade_plan = synthesize_report(plan, artifacts)
    coverage = evidence_coverage(trade_plan, list(artifacts.values()), report)
    out = {"run_id": run_id, "artifacts": artifacts, "hashes": hashes, "status": status}
    if dagstore is not None:
        dagstore.save_run(
            {
                "run_id": run_id,
                "plan_id": plan_id,
                "title": plan.title,
                "status": status,
                "session_id": session_id,
                "started_at": time.time(),
                "finished_at": time.time(),
                "layers": [[t.id for t in layer] for layer in layers],
                "hashes": hashes,
                "artifacts": artifacts,
                "report": report,
                "trade_plan": trade_plan,
                "owner_user": owner,
                "coverage": coverage,
            }
        )
    out["report"] = report
    out["trade_plan"] = trade_plan
    out["coverage"] = coverage
    return out


# ---------------------------------------------------------------------------
# Evidence + synthesis (MINIMAL inline helper — no P0-5 imports; same
# approach P0-3 used for vendored helpers on branches that lack them)
# ---------------------------------------------------------------------------


def evidence_coverage(
    trade_plan: list[dict] | None,
    trails: list[dict] | None,
    report: str | None,
) -> dict[str, Any]:
    """What fraction of trade-plan ideas is backed by task evidence?

    An idea counts as covered when its symbol appears in a task trail
    (tool args/summary) or in the synthesis report. Pure string matching —
    deliberately minimal, no external evidence modules required.
    """
    ideas = trade_plan or []
    trails = trails or []
    text_blobs: list[tuple[str, str]] = []  # (task_id, haystack)
    for tr in trails:
        if not isinstance(tr, dict):
            continue
        hay = json.dumps({"args": tr.get("args"), "summary": tr.get("summary"), "tool": tr.get("tool")}, default=str)
        text_blobs.append((str(tr.get("task_id") or tr.get("tool") or ""), hay))
    report_text = str(report or "")
    per_idea: list[dict] = []
    for i, idea in enumerate(ideas):
        sym = str((idea or {}).get("symbol") or "").strip().upper()
        iid = str((idea or {}).get("idea_id") or f"idea-{i + 1}")
        by: list[str] = []
        if sym:
            for tid, hay in text_blobs:
                if sym in hay.upper():
                    by.append(tid)
            if sym in report_text.upper() and "report" not in by:
                by.append("report")
        # ideas without a symbol can never be covered — flag them openly
        per_idea.append({"idea_id": iid, "symbol": sym, "covered": bool(by), "covered_by": by})
    n = len(per_idea)
    covered = sum(1 for p in per_idea if p["covered"])
    return {
        "n_ideas": n,
        "n_covered": covered,
        "coverage_pct": round(100.0 * covered / n, 1) if n else 0.0,
        "uncovered": [p["idea_id"] for p in per_idea if not p["covered"]],
        "per_idea": per_idea,
    }


_METRIC_KEYS = (
    "return_pct", "sharpe", "max_drawdown_pct", "oos_return_pct", "oos_sharpe",
    "win_rate", "profit_factor", "best_param", "best_params", "symbol", "strategy",
)


def _metrics_of(record: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        payload = json.loads(record.get("summary") or "{}")
    except (TypeError, ValueError):
        return out
    if not isinstance(payload, dict):
        return out
    for key in _METRIC_KEYS:
        if key in payload and isinstance(payload[key], (int, float, str, dict)):
            out[key] = payload[key]
    nested = payload.get("metrics") or payload.get("summary")
    if isinstance(nested, dict):
        for key in _METRIC_KEYS:
            if key not in out and key in nested and isinstance(nested[key], (int, float, str, dict)):
                out[key] = nested[key]
    return out


def synthesize_report(plan: PlanSpec, artifacts: dict[str, dict]) -> tuple[str, list[dict]]:
    """Deterministic INVESTIGATION + TRADE PLAN synthesis citing taskIds.

    Only numbers actually computed by tasks are reported (no invented data);
    ideas are proposed only for tasks that produced a symbol + return metric.
    """
    lines = [f"# DAG Investigation — {plan.title}", ""]
    trade_plan: list[dict] = []
    for spec in plan.tasks:
        rec = artifacts.get(spec.id) or {}
        status = rec.get("status", "missing")
        badge = {"ok": "ok", "cached": "cached", "fail": "fail"}.get(status, status)
        metrics = _metrics_of(rec)
        metric_txt = ", ".join(f"{k}={v}" for k, v in metrics.items()) or "no numeric metrics"
        lines.append(f"- [{badge}] `{spec.id}` ({spec.tool}): {metric_txt}")
        for err in rec.get("errors") or []:
            lines.append(f"  - error: {err}")
        if status in ("ok", "cached") and isinstance(metrics.get("symbol"), str) and metrics["symbol"]:
            try:
                ret = float(metrics.get("return_pct", metrics.get("oos_return_pct", 0.0)) or 0.0)
            except (TypeError, ValueError):
                continue
            if ret == 0.0:
                continue
            idea = {
                "symbol": str(metrics["symbol"]).upper(),
                "instrument": "equity",
                "side": "long" if ret > 0 else "short",
                "entry": 0,
                "stop": 0,
                "target": 0,
                "size": "",
                "strategy": str(metrics.get("strategy") or spec.tool_args.get("strategy") or ""),
                "rationale": f"{spec.tool} [{spec.id}] computed return {ret}%"
                + (f", sharpe {metrics['sharpe']}" if "sharpe" in metrics else ""),
                "confidence": "high" if abs(ret) >= 10 else ("medium" if abs(ret) >= 3 else "low"),
                "evidence": [spec.id],
            }
            trade_plan.append(idea)
    lines.append("")
    lines.append("## TRADE PLAN")
    lines.append("```json")
    lines.append(json.dumps({"ideas": trade_plan}, indent=1, default=str))
    lines.append("```")
    return "\n".join(lines), trade_plan


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

# Frozen at import so an explicit ``root`` argument is never compared against a
# value this module could later reassign (the trap the memo migration hit).
_LEGACY_DAG_ROOT = DEFAULT_DAG_ROOT

# Promoted out of the plan document. ``updated_at``/``approved_at`` are nullable so a
# plan that was never touched rebuilds to exactly the shape the JSON store returned.
_DAG_PLAN_COLUMNS = (
    "plan_id", "status", "title", "created_at", "updated_at", "approved_at", "owner_user",
)
_DAG_PLAN_OPTIONAL = ("updated_at", "approved_at")

# ``list_runs`` projects exactly this. The artifact COUNTS are columns so a listing
# never parses the artifacts blob, which is the big one.
_DAG_RUN_COLUMNS = ("run_id", "plan_id", "title", "status", "updated_at", "owner_user")
_DAG_RUN_SUMMARY_COLUMNS = (
    "run_id, plan_id, title, status, updated_at, owner_user, n_tasks, n_ok, n_fail"
)

# ``seq`` is computed inside the INSERT, never by a preceding SELECT: a separate
# SELECT opens a read transaction, so two concurrent writers read the same MAX and
# collide. Mirrors the other stores.
_DAG_PLAN_SEQ_EXPR = "(SELECT COALESCE(MAX(seq), 0) FROM dag_plans)"
_DAG_RUN_SEQ_EXPR = "(SELECT COALESCE(MAX(seq), 0) FROM dag_runs)"

_DAG_PLAN_UPSERT_SQL = (
    "INSERT INTO dag_plans (seq, plan_id, status, title, created_at, updated_at, "
    f"approved_at, owner_user, doc) VALUES ({_DAG_PLAN_SEQ_EXPR} + 1, :plan_id, :status, "
    ":title, :created_at, :updated_at, :approved_at, :owner_user, :doc) "
    "ON CONFLICT(plan_id) DO UPDATE SET status = :status, title = :title, "
    "updated_at = :updated_at, approved_at = :approved_at, "
    "owner_user = :owner_user, doc = :doc"
)

# A re-saved run takes a fresh ``seq``, so "most recently written first" still holds
# after an update (the JSON version sorted by file mtime).
_DAG_RUN_UPSERT_SQL = (
    "INSERT INTO dag_runs (seq, run_id, plan_id, title, status, updated_at, "
    f"n_tasks, n_ok, n_fail, owner_user, doc) VALUES ({_DAG_RUN_SEQ_EXPR} + 1, :run_id, "
    ":plan_id, :title, :status, :updated_at, :n_tasks, :n_ok, :n_fail, "
    ":owner_user, :doc) "
    "ON CONFLICT(run_id) DO UPDATE SET plan_id = :plan_id, title = :title, "
    "status = :status, updated_at = :updated_at, n_tasks = :n_tasks, "
    f"n_ok = :n_ok, n_fail = :n_fail, owner_user = :owner_user, doc = :doc, "
    f"seq = {_DAG_RUN_SEQ_EXPR} + 1"
)

_DAG_PLAN_SELECT_SQL = f"SELECT {', '.join(_DAG_PLAN_COLUMNS)}, doc FROM dag_plans"
_DAG_RUN_SELECT_SQL = f"SELECT {', '.join(_DAG_RUN_COLUMNS)}, doc FROM dag_runs"


def _dag_counts(record: Mapping[str, Any]) -> tuple[int, int, int]:
    """``(n_tasks, n_ok, n_fail)`` from a run's artifacts.

    Kept as columns rather than derived at read time so ``list_runs`` never opens a
    document. A malformed artifact is simply not counted, matching the JSON version,
    which indexed ``(a or {}).get("status")``.
    """
    arts = record.get("artifacts")
    if not isinstance(arts, dict):
        arts = {}
    n_ok = sum(
        1 for a in arts.values() if isinstance(a, dict) and a.get("status") in ("ok", "cached")
    )
    n_fail = sum(1 for a in arts.values() if isinstance(a, dict) and a.get("status") == "fail")
    return len(arts), n_ok, n_fail


def _dag_plan_row(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Split a plan document into its columns + the remainder blob."""
    row: dict[str, Any] = {name: doc.get(name) for name in _DAG_PLAN_COLUMNS}
    row["owner_user"] = row.get("owner_user") or ""
    row["doc"] = json.dumps(
        {k: v for k, v in doc.items() if k not in _DAG_PLAN_COLUMNS}, default=str
    )
    return row


def _dag_plan_doc(row: Any) -> dict[str, Any]:
    """Rebuild a plan document: columns first, then ``plan``/``meta`` from the blob."""
    data = json.loads(row["doc"]) if row["doc"] else {}
    if not isinstance(data, dict):
        data = {}
    doc = {
        "plan_id": row["plan_id"],
        "title": row["title"],
        "status": row["status"],
        "created_at": row["created_at"],
        "owner_user": row["owner_user"],
    }
    doc.update(data)
    for name in _DAG_PLAN_OPTIONAL:
        if row[name] is not None:
            doc[name] = row[name]
    return doc


def _dag_run_row(record: Mapping[str, Any]) -> dict[str, Any]:
    """Split a run record into its columns (with the artifact counts) + the blob."""
    n_tasks, n_ok, n_fail = _dag_counts(record)
    row: dict[str, Any] = {name: record.get(name) for name in _DAG_RUN_COLUMNS}
    row["plan_id"] = row["plan_id"] or ""
    row["title"] = row["title"] or ""
    row["status"] = row["status"] or ""
    row["updated_at"] = row["updated_at"] or 0
    row["n_tasks"] = n_tasks
    row["n_ok"] = n_ok
    row["n_fail"] = n_fail
    row["owner_user"] = row.get("owner_user") or ""
    row["doc"] = json.dumps(
        {k: v for k, v in record.items() if k not in _DAG_RUN_COLUMNS}, default=str
    )
    return row


def _dag_run_doc(row: Any) -> dict[str, Any]:
    """Rebuild a run record. The counts are not re-added: the JSON record had none."""
    data = json.loads(row["doc"]) if row["doc"] else {}
    if not isinstance(data, dict):
        data = {}
    doc = {name: row[name] for name in _DAG_RUN_COLUMNS}
    doc.update(data)
    return doc


class DagStore:
    """SQLite-backed DAG plans + run records (draft -> approved -> run).

    Was one JSON file per plan and per run. The public methods and the shapes they
    return are unchanged; the schema is owned by :mod:`app.core.db` (v11).
    """

    def __init__(self, root: Path | None = None, *, db_path: str | Path | None = None) -> None:
        """``root`` is kept for compatibility with the JSON version.

        An explicit root isolates the store: the database sits beside it, exactly
        like the other stores, so a test that passes a tmp root gets an isolated
        database and -- unlike the JSON version -- adds no directory to tmp_path.
        With no argument it uses the application database.
        """
        if db_path is not None:
            self.db_path: Path | None = Path(db_path)
        elif root is not None and Path(root) != _LEGACY_DAG_ROOT:
            self.db_path = Path(root).parent / "axiom.db"
        else:
            self.db_path = None  # the application database
        is_default = root is None or Path(root) == _LEGACY_DAG_ROOT
        self.legacy_root: Path | None = _LEGACY_DAG_ROOT if is_default else None
        # Kept for callers that read it; the store no longer uses a directory.
        self.root = Path(root) if root is not None else _LEGACY_DAG_ROOT
        self._lock = threading.RLock()
        self._ready = False

    # ------------------------------------------------------------ lifecycle --

    @contextmanager
    def _open(self) -> Iterator[Any]:
        """Yield a connection, running the one-time schema + legacy setup first."""
        if not self._ready:
            with self._lock:
                if not self._ready:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                        self._import_legacy(conn)
                    self._ready = True
        with db.connect(self.db_path) as conn:
            yield conn

    def _import_legacy(self, conn: Any) -> int:
        """Import the legacy one-file-per-record directories once (ledger-keyed).

        A file that will not parse is logged and skipped rather than quarantined:
        the value in an unparsable file is unrecoverable either way, and renaming
        files during a migration is how the same data gets lost twice.
        """
        root = self.legacy_root
        if root is None or not root.exists():
            return 0
        key = f"dag:{root}"
        if db.legacy_import_done(conn, key):
            return 0
        plan_rows: list[dict[str, Any]] = []
        for path in sorted((root / "plans").glob("*.json")):
            record = self._read_json(path)
            if record is None or not record.get("plan_id"):
                continue
            row = _dag_plan_row(record)
            row["seq"] = len(plan_rows) + 1
            plan_rows.append(row)
        # Runs in the order the JSON listing used -- most recently written first --
        # so ``seq`` reproduces the ordering callers already saw.
        run_rows: list[dict[str, Any]] = []
        run_paths = sorted(
            (root / "runs").glob("*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for path in run_paths:
            record = self._read_json(path)
            if record is None or not record.get("run_id"):
                continue
            row = _dag_run_row(record)
            row["seq"] = len(run_rows) + 1
            run_rows.append(row)
        written = 0
        if plan_rows:
            written += db.insert_many(conn, "dag_plans", plan_rows)
        if run_rows:
            written += db.insert_many(conn, "dag_runs", run_rows)
        db.record_legacy_import(conn, key, written)
        if written:
            log.info("imported %d dag record(s) from %s into SQLite", written, root)
        return written

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        """A legacy record, or ``None`` for an unreadable/non-object file."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - one bad file must not block boot
            log.warning("legacy dag record %s is unreadable; skipping", path)
            return None
        return data if isinstance(data, dict) else None

    # --------------------------------------------------------------- plans --

    def save_plan(self, plan: PlanSpec, meta: dict[str, Any] | None = None, owner: str = "") -> dict:
        pid = str(uuid.uuid4())[:12]
        doc = {
            "plan_id": pid,
            "title": plan.title,
            "status": "draft",  # draft | approved
            "created_at": time.time(),
            "plan": plan.to_dict(),
            "meta": meta or {},
            "owner_user": str(owner or ""),
        }
        self._write_plan(doc)
        return doc

    def get_plan(self, pid: str) -> dict | None:
        with self._open() as conn:
            row = conn.execute(
                f"{_DAG_PLAN_SELECT_SQL} WHERE plan_id = :id", {"id": pid}
            ).fetchone()
        return _dag_plan_doc(row) if row is not None else None

    def update_plan(self, pid: str, plan: PlanSpec) -> dict | None:
        doc = self.get_plan(pid)
        if doc is None or doc.get("status") != "draft":
            return None
        doc["plan"] = plan.to_dict()
        doc["updated_at"] = time.time()
        self._write_plan(doc)
        return doc

    def approve_plan(self, pid: str) -> dict | None:
        doc = self.get_plan(pid)
        if doc is None:
            return None
        doc["status"] = "approved"
        doc["approved_at"] = time.time()
        self._write_plan(doc)
        return doc

    def _write_plan(self, doc: Mapping[str, Any]) -> None:
        with self._open() as conn:
            conn.execute(_DAG_PLAN_UPSERT_SQL, _dag_plan_row(doc))

    # ---------------------------------------------------------------- runs --

    def save_run(self, record: dict[str, Any]) -> dict[str, Any]:
        rid = str(record.get("run_id") or str(uuid.uuid4())[:12])
        record = dict(record)
        record["run_id"] = rid
        record.setdefault("owner_user", "")
        record["updated_at"] = time.time()
        record = _jsafe(record)
        with self._open() as conn:
            conn.execute(_DAG_RUN_UPSERT_SQL, _dag_run_row(record))
        return record

    def get_run(self, rid: str) -> dict | None:
        with self._open() as conn:
            row = conn.execute(
                f"{_DAG_RUN_SELECT_SQL} WHERE run_id = :id", {"id": rid}
            ).fetchone()
        return _dag_run_doc(row) if row is not None else None

    def list_runs(self, limit: int = 50, scope: str | None = None) -> list[dict]:
        """The run summaries, most recently written first, scoped to ``scope``.

        Projects scalar columns only -- the artifacts blob is never read, so a
        listing costs the same however large the runs grow. A non-positive ``limit``
        returns nothing (the JSON version's ``files[:limit]`` also returned nothing
        for 0; a negative limit used to mean "all but the last few", which was never
        a meaningful request).
        """
        where = ""
        params: dict[str, Any] = {"limit": max(0, int(limit))}
        if scope is not None:
            from ..core.accounts import owner_where

            clause, extra = owner_where(scope, "owner_user")
            if clause:
                where = f" WHERE {clause}"
                params.update(extra)
        sql = (
            f"SELECT {_DAG_RUN_SUMMARY_COLUMNS} FROM dag_runs{where} "
            "ORDER BY updated_at DESC, seq DESC LIMIT :limit"
        )
        with self._open() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]


_dags: DagStore | None = None


def dag_store() -> DagStore:
    global _dags
    if _dags is None:
        _dags = DagStore()
    return _dags
