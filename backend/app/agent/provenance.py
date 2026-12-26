"""Feature #24: claim provenance — "no number without a tool call".

After a report completes, pin every number in it to a real tool result. The
runner captures each data-bearing tool call as {tool_name, arguments,
result_summary, timestamp}; this module classifies the report's numbers as
SOURCED (found verbatim in a result summary, or within ±1% of a tool value)
vs UNSOURCED (likely invented, hallucinated, or mis-quoted). The result is a
provenance summary stored on the run record and a short PROVENANCE block
appended to the stored/published report — SEC Rule 204-2 flavored: the model
version and report timestamp are pinned alongside the counts.

Heuristic, not proof:
  - tool result summaries are truncated (~200 chars of the full JSON here), so
    a number cut off by truncation can false-flag as unsourced.
  - a number that merely resembles a tool value (e.g. "0.3" matching many
    metrics) counts as sourced.
  - percentages are normalized (report "31.78%" <-> tool "0.3178").
  - dates, years and small round counts are structural, not claims, and are
    skipped rather than reported as unsourced.
"""

from __future__ import annotations

import re
import time
from typing import Any

_NUM_RE = re.compile(r"(?:\$\s*)?-?\d+(?:\.\d+)?%?")
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
_DATE_RE = re.compile(r"\b\d{4}-\d{1,2}-\d{1,2}\b")


def _floats(text: str) -> list[float]:
    """Every numeric value in a string. Percentages are recorded as the value
    AND value/100 so both '31.78%' and '0.3178' compare to tool results."""
    out: list[float] = []
    for m in _NUM_RE.finditer(text):
        raw = m.group(0).replace("$", "").strip()
        try:
            if raw.endswith("%"):
                out.append(float(raw[:-1]) / 100.0)
                out.append(float(raw[:-1]))
            else:
                out.append(float(raw))
        except ValueError:
            continue
    return out


def extract_numbers(report: str) -> list[dict[str, Any]]:
    """All numeric tokens in a report: prices ($401.5), percentages (12.4%),
    decimals (401.5) and dates (2024-03-01).

    Each entry: {token, value, line, context, trivial}. `value` is the number
    as written (12.4 for "12.4%", 401.5 for "$401.5"); the percentage↔fraction
    cross-check is applied during classification. `trivial` marks structural
    numbers (years, date components, small round counts, numbers inside URLs)
    that are not claims and must be skipped.
    """
    out: list[dict[str, Any]] = []
    if not report:
        return out
    date_spans = [(m.start(), m.end()) for m in _DATE_RE.finditer(report)]
    for m in _NUM_RE.finditer(report):
        tok = m.group(0).strip()
        raw = tok.replace("$", "").strip()
        try:
            value = float(raw[:-1]) if raw.endswith("%") else float(raw)
        except ValueError:
            continue
        ctx = report[max(0, m.start() - 45) : m.end() + 45].replace("\n", " ")
        in_date = any(s <= m.start() < e for s, e in date_spans)
        trivial = (
            in_date
            or (_YEAR_RE.search(raw) and not raw.endswith("%"))
            or "http" in ctx
            or "://" in ctx
            or (not raw.endswith("%") and value == int(value) and abs(value) <= 10)
        )
        out.append(
            {
                "token": tok,
                "value": value,
                "line": report[: m.start()].count("\n") + 1,
                "context": ctx,
                "trivial": bool(trivial),
            }
        )
    return out


def _summaries(tool_calls: list[dict] | None) -> list[str]:
    out: list[str] = []
    for tc in tool_calls or []:
        s = tc.get("result_summary")
        if s is not None:
            out.append(str(s))
    return out


def _corpus(summaries: list[str]) -> set[float]:
    out: set[float] = set()
    for s in summaries:
        for v in _floats(s):
            out.add(v)
    return out


def _near(v: float, c: float) -> bool:
    """Within ±1% (or a small absolute floor) of a tool value."""
    return abs(c - v) <= max(0.005, abs(v) * 0.01)


def _sourced(num: dict[str, Any], summaries: list[str], corpus: set[float]) -> bool:
    """Does this report number trace to any captured tool result summary?
    Verbatim substring, or a value within ±1% (with %↔fraction cross-check)."""
    tok = num["token"].replace("$", "").strip().rstrip("%")
    if tok and any(tok in s for s in summaries):
        return True
    v = num["value"]
    for c in corpus:
        if _near(v, c):
            return True
        # percentage ↔ fraction cross-check (31.78 <-> 0.3178)
        if abs(v) > 1 and _near(v / 100.0, c):
            return True
        if _near(v * 100.0, c):
            return True
    return False


def _packet_matches_num(num: dict[str, Any], packets: list[dict[str, Any]]) -> bool:
    """Return True when a report number is backed by a digest-valid EvidencePacket."""
    v = num["value"]
    for pkt in packets:
        if not pkt.get("digest_valid", False):
            continue
        pv = pkt.get("value")
        if isinstance(pv, (int, float)) and not isinstance(pv, bool):
            fv = float(pv)
            if _near(v, fv) or (abs(v) > 1 and _near(v / 100.0, fv)) or _near(v * 100.0, fv):
                return True
    return False


def analyze_provenance(
    report: str,
    tool_calls: list[dict] | None,
    model: str = "",
    report_ts: float | None = None,
    steps: list[dict] | None = None,
    evidence_packets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Provenance summary for a finished report against captured tool calls.

    When ``evidence_packets`` are provided, numbers backed by a digest-valid
    :class:`app.ext.evidence.EvidencePacket` are classified as
    ``VERIFIED_RECEIPT`` (counted separately in ``verified_receipt_count``)
    instead of relying on the 200-char summary truncation heuristic.
    """
    numbers = extract_numbers(report)
    if not numbers:
        return {
            "total_numbers": 0,
            "sourced": 0,
            "verified_receipt_count": 0,
            "unsourced": 0,
            "unsourced_examples": [],
            "classifications": [],
            "model": model,
            "report_ts": report_ts or time.time(),
            "note": "Report contains no numeric claims.",
        }
    summaries = _summaries(tool_calls)
    for st in steps or []:
        s = st.get("summary")
        if s is not None:
            summaries.append(str(s))
    corpus = _corpus(summaries)
    packets = list(evidence_packets or [])
    sourced = 0
    verified_receipt_count = 0
    unsourced: list[dict[str, Any]] = []
    classifications: list[dict[str, Any]] = []
    for num in numbers:
        if num["trivial"]:
            continue
        if packets and _packet_matches_num(num, packets):
            sourced += 1
            verified_receipt_count += 1
            classifications.append({"token": num["token"], "line": num["line"], "status": "VERIFIED_RECEIPT"})
        elif _sourced(num, summaries, corpus):
            sourced += 1
            classifications.append({"token": num["token"], "line": num["line"], "status": "HEURISTIC_MATCH"})
        else:
            unsourced.append(num)
            classifications.append({"token": num["token"], "line": num["line"], "status": "UNSOURCED"})
    total = sourced + len(unsourced)
    return {
        "total_numbers": total,
        "sourced": sourced,
        "verified_receipt_count": verified_receipt_count,
        "unsourced": len(unsourced),
        "unsourced_examples": [
            "'{}' (line {})".format(n["token"], n["line"]) for n in unsourced[:5]
        ],
        "classifications": classifications,
        "model": model,
        "report_ts": report_ts or time.time(),
    }


def provenance_block(prov: dict[str, Any]) -> str:
    """One-line PROVENANCE block appended to the stored/published report.
    Empty string when the report carried no numeric claims (skip gracefully)."""
    if not prov or not prov.get("total_numbers"):
        return ""
    n = prov["total_numbers"]
    s = prov["sourced"]
    u = prov["unsourced"]
    m = prov.get("model") or "?"
    if u == 0:
        return "Provenance: {n} numbers, all sourced. Model: {m}.".format(n=n, m=m)
    ex = "; ".join(prov.get("unsourced_examples") or [])[:140]
    return "Provenance: {n} numbers, {s} sourced, {u} unsourced (e.g. {ex}). Model: {m}.".format(
        n=n, s=s, u=u, ex=ex, m=m
    )
