"""Brief / plan diffing (feature #69).

Compares two dated research plans (or sessions) and answers "what changed?":
trade ideas added / dropped / modified, plus a compact line-diff of the report
so a user can skim consecutive overnight briefs instead of re-reading both.
"""

from __future__ import annotations

import difflib
from typing import Any


def _idea_key(idea: dict) -> str:
    return "|".join(
        str(idea.get(k, ""))
        for k in ("symbol", "instrument", "side")
    ).strip("|") or str(idea)


def _num(v) -> float | None:
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _idea_shape(idea: dict) -> dict:
    return {
        "symbol": idea.get("symbol", ""),
        "instrument": idea.get("instrument", ""),
        "side": idea.get("side", ""),
        "entry": _num(idea.get("entry")),
        "stop": _num(idea.get("stop")),
        "target": _num(idea.get("target")),
        "confidence": _num(idea.get("confidence")),
        "size": _num(idea.get("size")),
        "rationale": (idea.get("rationale") or "")[:160],
    }


def diff_plans(a: dict | None, b: dict | None) -> dict[str, Any]:
    if not a or not b:
        return {"error": "Both plans are required to diff."}

    a_ideas = {(i.get("symbol", ""), i.get("instrument", ""), i.get("side", "")): i
               for i in (a.get("trade_plan") or [])}
    b_ideas = {(i.get("symbol", ""), i.get("instrument", ""), i.get("side", "")): i
               for i in (b.get("trade_plan") or [])}

    a_keys = set(a_ideas)
    b_keys = set(b_ideas)

    new_ideas = [b_ideas[k] for k in b_keys - a_keys]
    dropped_ideas = [a_ideas[k] for k in a_keys - b_keys]

    changed_ideas = []
    for k in a_keys & b_keys:
        ia, ib = a_ideas[k], b_ideas[k]
        diffs = {}
        for field in ("entry", "stop", "target", "confidence", "size"):
            va, vb = _num(ia.get(field)), _num(ib.get(field))
            if va != vb:
                diffs[field] = {"from": va, "to": vb}
        if diffs:
            changed_ideas.append({"idea": _idea_shape(ib), "diffs": diffs})

    # report line diff (compact)
    lines_a = (a.get("market_report") or a.get("report") or "").splitlines()
    lines_b = (b.get("market_report") or b.get("report") or "").splitlines()
    unified = list(difflib.unified_diff(lines_a, lines_b, lineterm="", n=1))
    changed_lines = [ln for ln in unified if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---"))]

    return {
        "a": {"id": a.get("id"), "date": a.get("date"), "title": a.get("title")},
        "b": {"id": b.get("id"), "date": b.get("date"), "title": b.get("title")},
        "new_ideas": [_idea_shape(i) for i in new_ideas],
        "dropped_ideas": [_idea_shape(i) for i in dropped_ideas],
        "changed_ideas": changed_ideas,
        "report_line_changes": changed_lines[:120],
        "summary": {
            "ideas_added": len(new_ideas),
            "ideas_dropped": len(dropped_ideas),
            "ideas_changed": len(changed_ideas),
            "report_lines_changed": len(changed_lines),
        },
    }
