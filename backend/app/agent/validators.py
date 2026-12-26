"""Artifact validators for the Plan-as-Contract DAG executor (P1-1).

Each validator inspects a task's tool result and returns a list of error
strings (empty = pass). ``validate_all`` runs the checks a task contracted
in ``TaskSpec.checks``. Validators never raise on messy data — unparseable
input yields an error string, never an exception.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

DATE_KEYS = ("date", "Date", "timestamp", "time", "bar", "day")


def _rows_of(result: Any) -> list[dict] | None:
    """Best-effort tabular view of a tool result: a list of row dicts."""
    if isinstance(result, list) and all(isinstance(r, dict) for r in result):
        return result
    if isinstance(result, dict):
        for key in ("rows", "records", "data", "bars", "curve", "equity_curve"):
            v = result.get(key)
            if isinstance(v, list) and v and all(isinstance(r, dict) for r in v):
                return v
        # column-oriented frame: {col: [values]}
        cols = {k: v for k, v in result.items() if isinstance(v, list)}
        if cols and all(len(v) == len(next(iter(cols.values()))) for v in cols.values()):
            n = len(next(iter(cols.values())))
            keys = list(cols.keys())
            try:
                return [{k: cols[k][i] for k in keys} for i in range(n)]
            except (IndexError, TypeError):
                return None
    return None


def _numbers(rows: list[dict], col: str) -> tuple[list[float], int]:
    vals: list[float] = []
    bad = 0
    for r in rows:
        try:
            f = float(r.get(col))
        except (TypeError, ValueError):
            bad += 1
            continue
        if f != f or f in (float("inf"), float("-inf")):
            bad += 1
            continue
        vals.append(f)
    return vals, bad


def _parse_ts(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)) and v == v:
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def validate_columns(result: Any, expected: list[str]) -> list[str]:
    """Every contracted column must be present in the result."""
    if not expected:
        return []
    rows = _rows_of(result)
    if rows:
        have = set(rows[0].keys())
    elif isinstance(result, dict):
        have = set(result.keys())
    else:
        return [f"columns: result has no readable structure (expected {', '.join(expected)})."]
    missing = [c for c in expected if c not in have]
    if missing:
        return [f"columns: missing contracted column(s): {', '.join(missing)}."]
    return []


def validate_date_monotonic(result: Any, date_key: str = "") -> list[str]:
    """Date/time column must be non-decreasing (no shuffled or dup-mixed bars)."""
    rows = _rows_of(result)
    if not rows:
        return []
    keys = [date_key] if date_key else [k for k in DATE_KEYS if k in rows[0]]
    if not keys:
        return []
    key = keys[0]
    stamps = [_parse_ts(r.get(key)) for r in rows]
    stamps = [s for s in stamps if s is not None]
    if len(stamps) < 2:
        return []
    for prev, cur in zip(stamps, stamps[1:]):
        if cur < prev:
            return [f"date_monotonic: '{key}' goes backwards ({prev} -> {cur}); bars must be time-ordered."]
    return []


def validate_no_lookahead(result: Any) -> list[str]:
    """Execution must follow the next-open/shift convention.

    When a result carries both a same-bar ``signal`` and the ``position``
    actually held, the position must equal the signal shifted by one bar —
    trading on the bar that generated the signal is look-ahead. Results that
    declare ``execution`` metadata must use an approved convention
    (``next_open`` or ``shift``).
    """
    if isinstance(result, dict):
        meta = result.get("meta") if isinstance(result.get("meta"), dict) else result
        exec_mode = str(meta.get("execution") or meta.get("execution_mode") or "").strip().lower()
        if exec_mode and exec_mode not in ("next_open", "shift", "close_on_signal"):
            return [f"no_lookahead: unknown execution convention {exec_mode!r} (expected next_open or shift)."]
        rows = _rows_of(result)
    else:
        rows = _rows_of(result)
    if not rows:
        return []
    cols = set(rows[0].keys())
    sig_col = next((c for c in ("signal", "signals", "target_position") if c in cols), "")
    pos_col = next((c for c in ("position", "positions", "held") if c in cols), "")
    if not sig_col or not pos_col:
        return []
    sig, sig_bad = _numbers(rows, sig_col)
    pos, pos_bad = _numbers(rows, pos_col)
    if sig_bad or pos_bad or len(sig) != len(pos) or len(sig) < 3:
        return []
    shifted = [sig[0]] + sig[:-1]
    mism = sum(1 for a, b in zip(shifted, pos) if abs(a - b) > 1e-9)
    same_bar = sum(1 for a, b in zip(sig, pos) if abs(a - b) <= 1e-9)
    if mism and same_bar > len(sig) // 2:
        return [
            "no_lookahead: position tracks the same-bar signal "
            f"({same_bar}/{len(sig)} bars); shift execution by one bar (next open)."
        ]
    return []


def validate_value_bounds(result: Any, bounds: dict[str, list[float]] | None = None) -> list[str]:
    """Numeric columns must stay inside contracted [min, max] bounds.

    Default guardrails catch degenerate tool output (NaN/Inf already fail,
    plus absurd leverage and negative prices); pass explicit ``bounds`` for
    contracted per-column limits.
    """
    rows = _rows_of(result)
    if not rows:
        return []
    errors: list[str] = []
    checks: dict[str, tuple[float, float]] = {}
    if bounds:
        for col, lim in bounds.items():
            try:
                lo, hi = float(lim[0]), float(lim[1])
            except (TypeError, ValueError, IndexError):
                continue
            checks[str(col)] = (lo, hi)
    else:
        cols = set(rows[0].keys())
        for col, lim in (
            ("position", (-1.0, 1.0)),
            ("weight", (-1.0, 1.0)),
            ("close", (0.0, float("inf"))),
            ("price", (0.0, float("inf"))),
        ):
            if col in cols:
                checks[col] = lim
    for col, (lo, hi) in checks.items():
        vals, bad = _numbers(rows, col)
        if bad:
            errors.append(f"value_bounds: column '{col}' has {bad} non-finite value(s).")
        out = [v for v in vals if v < lo or v > hi]
        if out:
            errors.append(
                f"value_bounds: column '{col}' has {len(out)} value(s) outside [{lo}, {hi}] (e.g. {out[0]})."
            )
    return errors


def validate_all(result: Any, task: Any) -> list[str]:
    """Run every check in ``task.checks`` against the tool result.

    ``task`` is a TaskSpec (or any object with ``checks`` + ``produces``).
    Returns the combined error list (empty = all pass).
    """
    checks = list(getattr(task, "checks", None) or [])
    produces = getattr(task, "produces", None)
    columns = [c.name for c in (getattr(produces, "columns", None) or [])]
    errors: list[str] = []
    for name in checks:
        try:
            if name == "columns":
                errors.extend(validate_columns(result, columns))
            elif name == "date_monotonic":
                errors.extend(validate_date_monotonic(result))
            elif name == "no_lookahead":
                errors.extend(validate_no_lookahead(result))
            elif name == "value_bounds":
                errors.extend(validate_value_bounds(result))
            else:
                errors.append(f"unknown check '{name}'.")
        except Exception as exc:  # noqa: BLE001 — validators never raise
            errors.append(f"{name}: validator crashed ({exc}).")
    return errors
