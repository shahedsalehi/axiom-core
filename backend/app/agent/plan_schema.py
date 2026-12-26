"""Plan-as-Contract schema (P1-1 Compiler Lite).

A DAG plan is a JSON contract: an ordered set of tool tasks with explicit
column contracts (``produces``), dependency edges (``consumes``) and
``{{taskId.field}}`` argument references. The executor compiles and runs the
contract — no codegen, dataframes flow from tool to tool only.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
REF_RE = re.compile(r"\{\{\s*([A-Za-z0-9][A-Za-z0-9_-]*)\.([A-Za-z0-9_.]+)\s*\}\}")

#: Artifact kinds a task may produce (dataframes flow tool -> tool; no exec).
PRODUCE_KINDS = ("dataframe", "json")

#: Validator names recognized in ``TaskSpec.checks`` (see validators.py).
KNOWN_CHECKS = ("columns", "date_monotonic", "no_lookahead", "value_bounds")


class PlanSchemaError(ValueError):
    """Raised when a plan/task dict violates the Plan-as-Contract schema."""


@dataclass
class ColumnSchema:
    """One contracted output column: name + logical dtype."""

    name: str
    dtype: str = "float"
    description: str = ""

    @classmethod
    def from_dict(cls, d: Any) -> ColumnSchema:
        if not isinstance(d, dict):
            raise PlanSchemaError(f"Column must be an object, got {type(d).__name__}.")
        name = str(d.get("name") or "").strip()
        if not name:
            raise PlanSchemaError("Column 'name' is required.")
        return cls(
            name=name,
            dtype=str(d.get("dtype") or "float").strip() or "float",
            description=str(d.get("description") or "")[:500],
        )


@dataclass
class ProducesSpec:
    """Declared output contract of a task."""

    kind: str = "dataframe"
    columns: list[ColumnSchema] = field(default_factory=list)
    grain: str = ""

    @classmethod
    def from_dict(cls, d: Any) -> ProducesSpec:
        if d is None:
            return cls()
        if not isinstance(d, dict):
            raise PlanSchemaError(f"'produces' must be an object, got {type(d).__name__}.")
        kind = str(d.get("kind") or "dataframe").strip()
        if kind not in PRODUCE_KINDS:
            raise PlanSchemaError(f"Unknown produces kind {kind!r} (expected one of {', '.join(PRODUCE_KINDS)}).")
        raw_cols = d.get("columns") or []
        if not isinstance(raw_cols, list):
            raise PlanSchemaError("'produces.columns' must be a list.")
        cols = [ColumnSchema.from_dict(c) for c in raw_cols]
        names = [c.name for c in cols]
        if len(set(names)) != len(names):
            raise PlanSchemaError(f"Duplicate column names in produces: {names}.")
        return cls(kind=kind, columns=cols, grain=str(d.get("grain") or "")[:120])


@dataclass
class TaskSpec:
    """One contract node: a tool call with explicit inputs/outputs."""

    id: str
    tool: str
    name: str = ""
    description: str = ""
    produces: ProducesSpec = field(default_factory=ProducesSpec)
    consumes: list[str] = field(default_factory=list)
    tool_args: dict[str, Any] = field(default_factory=dict)
    checks: list[str] = field(default_factory=list)
    cache_key: str = ""

    @classmethod
    def from_dict(cls, d: Any) -> TaskSpec:
        if not isinstance(d, dict):
            raise PlanSchemaError(f"Task must be an object, got {type(d).__name__}.")
        tid = str(d.get("id") or "").strip()
        if not TASK_ID_RE.match(tid):
            raise PlanSchemaError(f"Task 'id' {tid!r} is invalid (alphanumeric, dash/underscore, max 64 chars).")
        tool = str(d.get("tool") or "").strip()
        if not tool:
            raise PlanSchemaError(f"Task '{tid}' needs a 'tool' name.")
        consumes = d.get("consumes") or []
        if isinstance(consumes, str):
            consumes = [consumes]
        if not isinstance(consumes, list) or any(not isinstance(c, str) for c in consumes):
            raise PlanSchemaError(f"Task '{tid}': 'consumes' must be a list of task ids.")
        tool_args = d.get("tool_args") or {}
        if not isinstance(tool_args, dict):
            raise PlanSchemaError(f"Task '{tid}': 'tool_args' must be an object.")
        try:
            json.dumps(tool_args, default=str)
        except (TypeError, ValueError) as exc:
            raise PlanSchemaError(f"Task '{tid}': 'tool_args' is not JSON-serializable ({exc}).") from exc
        checks = d.get("checks") or []
        if isinstance(checks, str):
            checks = [checks]
        if not isinstance(checks, list) or any(not isinstance(c, str) for c in checks):
            raise PlanSchemaError(f"Task '{tid}': 'checks' must be a list of validator names.")
        unknown = [c for c in checks if c not in KNOWN_CHECKS]
        if unknown:
            raise PlanSchemaError(
                f"Task '{tid}': unknown check(s) {', '.join(unknown)} (expected subset of {', '.join(KNOWN_CHECKS)})."
            )
        return cls(
            id=tid,
            tool=tool,
            name=str(d.get("name") or "")[:200],
            description=str(d.get("description") or "")[:2000],
            produces=ProducesSpec.from_dict(d.get("produces")),
            consumes=[str(c).strip() for c in consumes if str(c).strip()],
            tool_args=dict(tool_args),
            checks=list(checks),
            cache_key=str(d.get("cache_key") or "")[:200],
        )

    def refs(self) -> list[tuple[str, str]]:
        """``{{taskId.field}}`` references used anywhere in tool_args."""
        out: list[tuple[str, str]] = []
        for chunk in _walk_strings(self.tool_args):
            for m in REF_RE.finditer(chunk):
                out.append((m.group(1), m.group(2)))
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "produces": {
                "kind": self.produces.kind,
                "columns": [asdict(c) for c in self.produces.columns],
                "grain": self.produces.grain,
            },
            "consumes": list(self.consumes),
            "tool": self.tool,
            "tool_args": self.tool_args,
            "checks": list(self.checks),
            "cache_key": self.cache_key,
        }


@dataclass
class PlanSpec:
    """A full DAG contract: title + task nodes with dependency edges."""

    title: str = ""
    brief: dict[str, Any] = field(default_factory=dict)
    tasks: list[TaskSpec] = field(default_factory=list)

    @classmethod
    def from_dict(cls, d: Any) -> PlanSpec:
        if not isinstance(d, dict):
            raise PlanSchemaError(f"Plan must be an object, got {type(d).__name__}.")
        raw_tasks = d.get("tasks")
        if not isinstance(raw_tasks, list) or not raw_tasks:
            raise PlanSchemaError("Plan needs a non-empty 'tasks' list.")
        if len(raw_tasks) > 64:
            raise PlanSchemaError("Plan has too many tasks (max 64).")
        tasks = [TaskSpec.from_dict(t) for t in raw_tasks]
        ids = [t.id for t in tasks]
        if len(set(ids)) != len(ids):
            dupes = sorted({i for i in ids if ids.count(i) > 1})
            raise PlanSchemaError(f"Duplicate task ids: {', '.join(dupes)}.")
        known = set(ids)
        for t in tasks:
            if t.id in t.consumes:
                raise PlanSchemaError(f"Task '{t.id}' cannot consume itself.")
            missing = [c for c in t.consumes if c not in known]
            if missing:
                raise PlanSchemaError(f"Task '{t.id}' consumes unknown task(s): {', '.join(missing)}.")
            for ref_id, _path in t.refs():
                if ref_id not in known:
                    raise PlanSchemaError(f"Task '{t.id}' references unknown task '{{{{{ref_id}.field}}}}'.")
                if ref_id == t.id:
                    raise PlanSchemaError(f"Task '{t.id}' cannot reference its own output.")
            for ref_id, _path in t.refs():
                if ref_id not in t.consumes:
                    raise PlanSchemaError(
                        f"Task '{t.id}' references '{{{{{ref_id}.field}}}}' but does not list '{ref_id}' in consumes."
                    )
        brief = d.get("brief") or {}
        if not isinstance(brief, dict):
            raise PlanSchemaError("'brief' must be an object.")
        return cls(title=str(d.get("title") or "")[:200], brief=dict(brief), tasks=tasks)

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "brief": self.brief, "tasks": [t.to_dict() for t in self.tasks]}

    def task(self, tid: str) -> TaskSpec:
        for t in self.tasks:
            if t.id == tid:
                return t
        raise KeyError(f"No such task '{tid}'.")


def _walk_strings(node: Any) -> Any:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for v in node.values():
            yield from _walk_strings(v)
    elif isinstance(node, (list, tuple)):
        for v in node:
            yield from _walk_strings(v)


def _canonical(value: Any) -> Any:
    """JSON-safe canonical form for hashing (sorted keys, str fallback)."""
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, float):
        if value != value:
            return "NaN"
        if value in (float("inf"), float("-inf")):
            return "Inf" if value > 0 else "-Inf"
        return value
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def hash_task(spec: TaskSpec, upstream_hashes: dict[str, str] | None = None) -> str:
    """Content-addressed hash of a task: its tool + canonical args + column
    contract + checks + the hashes of the tasks it consumes.

    Same plan + same upstream results -> same hash, so reruns hit the
    artifact cache deterministically.
    """
    upstream = upstream_hashes or {}
    payload = {
        "tool": spec.tool,
        "tool_args": _canonical(spec.tool_args),
        "produces": {
            "kind": spec.produces.kind,
            "columns": [(c.name, c.dtype) for c in spec.produces.columns],
            "grain": spec.produces.grain,
        },
        "checks": sorted(spec.checks),
        "cache_key": spec.cache_key,
        "upstream": {tid: upstream.get(tid, "") for tid in sorted(spec.consumes)},
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def hash_plan(plan: PlanSpec, upstream_hashes: dict[str, str] | None = None) -> dict[str, str]:
    """Hash every task in dependency order (consumes-first)."""
    hashes: dict[str, str] = {}
    for layer in topo_layers(plan):
        for t in layer:
            upstream = {cid: hashes.get(cid, "") for cid in t.consumes}
            if upstream_hashes:
                for cid in t.consumes:
                    upstream[cid] = upstream_hashes.get(cid, upstream.get(cid, ""))
            hashes[t.id] = hash_task(t, upstream)
    return hashes


def topo_layers(plan: PlanSpec) -> list[list[TaskSpec]]:
    """Group tasks into parallel layers (Kahn's algorithm). Raises
    PlanSchemaError on dependency cycles."""
    by_id = {t.id: t for t in plan.tasks}
    indegree = {t.id: len(t.consumes) for t in plan.tasks}
    dependents: dict[str, list[str]] = {t.id: [] for t in plan.tasks}
    for t in plan.tasks:
        for c in t.consumes:
            dependents[c].append(t.id)
    ready = sorted([tid for tid, deg in indegree.items() if deg == 0])
    layers: list[list[TaskSpec]] = []
    seen = 0
    while ready:
        layers.append([by_id[tid] for tid in ready])
        seen += len(ready)
        nxt: list[str] = []
        for tid in ready:
            for dep in dependents[tid]:
                indegree[dep] -= 1
                if indegree[dep] == 0:
                    nxt.append(dep)
        ready = sorted(nxt)
    if seen != len(plan.tasks):
        stuck = sorted([tid for tid, deg in indegree.items() if deg > 0])
        raise PlanSchemaError(f"Dependency cycle detected among tasks: {', '.join(stuck)}.")
    return layers
